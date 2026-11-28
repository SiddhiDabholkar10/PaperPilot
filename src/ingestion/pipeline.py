"""
The ingestion pipeline (plan item 1.5).

1. The target list: the metadata records in order (all of them for a full run, the first
   N for a development run), chosen before anything is downloaded. Every step works from it.
2. Each target paper: PDF (cached or downloaded) -> GROBID (cache and retry policy, 1.4)
   -> chunks, or the PyMuPDF fallback when GROBID fails on it -> one recorded outcome.
3. Everything is written to data/staging/<run_id>/: the chunk files, in target order, the
   source-section record (source_sections.json: every section each paper's extraction
   found, retained or skipped with a reason, plan 1.6) and ingestion_report.json with one
   outcome per target.
4. The run is validated (src/ingestion/validator.py, plan 1.8), then offered for
   publication (src/ingestion/corpus.py). Only a full run with complete inputs that passes
   validation and keeps all existing coverage (or has approved exclusions) is published.
   Anything else stays in staging.

Both extraction paths use the shared chunker (src/ingestion/chunker.py).

Run from the repo root:
    python -m src.ingestion.pipeline --preview          # read-only: what a run would do
    python -m src.ingestion.pipeline --max-papers 20    # development run (stays staged)
    python -m src.ingestion.pipeline                    # full run
"""
import argparse
import hashlib
import json
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tqdm import tqdm

from src.config import (
    CHUNKS_DIR, CORPUS_DIR, CORPUS_EXCLUSIONS_FILE, GROBID_DIR, METADATA_FILE, PDF_DIR, STAGING_DIR,
)
from src.ingestion import corpus
from src.ingestion.chunker import chunk_paper, empty_record
from src.ingestion.grobid_extractor import GrobidOutcome, check_grobid_alive, extract_with_grobid, load_cached
from src.ingestion.metadata import normalize_records
from src.ingestion.pdf_downloader import DELAY_SECONDS as DOWNLOAD_DELAY, download_pdf, pdf_path_for
from src.ingestion.pymupdf_fallback import extract_and_chunk
from src.ingestion.validator import validate_candidate

GROBID_DELAY = 1.0  # seconds after each fresh GROBID request, to be gentle with the server
CHUNK_KEYS = {"abstract": "abstract_chunks", "parent": "parent_chunks", "child": "child_chunks"}


@dataclass
class IngestPaths:
    metadata_file: Path = METADATA_FILE
    pdf_dir: Path = PDF_DIR
    grobid_dir: Path = GROBID_DIR
    staging_dir: Path = STAGING_DIR
    corpus_dir: Path = CORPUS_DIR
    v1_chunks_dir: Path = CHUNKS_DIR
    exclusions_file: Path = CORPUS_EXCLUSIONS_FILE


def check_max_papers(max_papers: int | None) -> None:
    """None means a full run; otherwise it must be a positive count (0 or -1 would mean "all")."""
    if max_papers is not None and (isinstance(max_papers, bool) or not isinstance(max_papers, int)
                                   or max_papers < 1):
        raise ValueError(f"max_papers must be a positive integer or None, not {max_papers!r}")


def select_targets(papers: list[dict], max_papers: int | None = None) -> list[dict]:
    """The ordered target list: every record, or the first `max_papers` for a development run."""
    check_max_papers(max_papers)
    return list(papers) if max_papers is None else list(papers[:max_papers])


def new_run_id(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"


# Why a PDF isn't available -> the recorded reason, and whether that's a confirmed answer
# about the paper (True) or just a gap in this run's inputs (False).
PDF_PROBLEMS = {
    "not_found": ("pdf_not_found", True),          # arXiv: no PDF for this revision (404/410)
    "unavailable": ("pdf_unavailable", False),     # outage, other HTTP error, not a PDF
    "not_fetched": ("pdf_not_fetched", False),     # not on disk and downloads were off
}


def process_paper(paper: dict, paths: IngestPaths, grobid_available: bool, skip_download: bool,
                  sleep) -> tuple[dict, dict]:
    """One target paper -> (its outcome, its chunks and source-section record)."""
    pid = paper["arxiv_id"]
    outcome = {"arxiv_id": pid, "pdf": None, "pdf_error": None, "grobid": None, "extraction": None,
               "fallback_error": None, "inputs_complete": True, "body_chunks": 0, "parent_chunks": 0,
               "abstract_source": None, "sections": None, "missing": {"body": None, "abstract": None}}
    nothing = {**{key: [] for key in CHUNK_KEYS.values()}, "source": empty_record(pid)}

    pdf_path = pdf_path_for(paths.pdf_dir, pid)
    if skip_download:
        on_disk = pdf_path.exists() and pdf_path.stat().st_size > 0
        status, error = ("cached", None) if on_disk else ("not_fetched", "not on disk, and downloads are off")
    else:
        status, error = download_pdf(paper, paths.pdf_dir)
        if status == "downloaded":
            sleep(DOWNLOAD_DELAY)
    outcome["pdf"], outcome["pdf_error"] = status, error

    if status in PDF_PROBLEMS:
        # No PDF this run. A successful GROBID extraction cached earlier is still a complete
        # input for this paper, so use it rather than dropping the paper.
        cached = load_cached(paths.grobid_dir, pid)
        if cached is None or cached.get("extraction_status") != "success":
            reason, confirmed = PDF_PROBLEMS[status]
            outcome["inputs_complete"] = confirmed
            outcome["missing"] = {"body": reason, "abstract": reason}
            return outcome, nothing
        g = GrobidOutcome(pid, "grobid_cache", "success", result=cached)
    else:
        g = extract_with_grobid(pdf_path, pid, paths.grobid_dir, grobid_available, sleep=sleep)
        if g.attempts:
            sleep(GROBID_DELAY)
    outcome["grobid"] = g.to_report()
    outcome["inputs_complete"] = g.inputs_complete
    if g.result is not None:
        chunks, outcome["extraction"] = chunk_paper(g.result, paper), g.source
    else:
        chunks = extract_and_chunk(pdf_path, paper, pid)
        outcome["extraction"] = "pymupdf_fallback"
        if chunks["status"] != "success":
            outcome["fallback_error"] = chunks["status"]
            outcome["missing"] = {"body": "fallback_failed", "abstract": "fallback_failed"}
            return outcome, {**nothing, "source": chunks["source"]}

    record = chunks["source"]
    outcome["body_chunks"] = len(chunks["child_chunks"])
    outcome["parent_chunks"] = len(chunks["parent_chunks"])
    has_abstract = bool(chunks["abstract_chunks"])
    # GROBID's abstract, or the metadata abstract when GROBID's is empty (plan 1.6)
    outcome["abstract_source"] = record["abstract"]["source"] if has_abstract and record["abstract"] else None
    outcome["sections"] = dict(Counter(s["status"] for s in record["sections"]))
    outcome["missing"] = {"body": None if outcome["body_chunks"] else "no_body_chunks",
                          "abstract": None if has_abstract else "no_abstract"}
    return outcome, {**{key: chunks[key] for key in CHUNK_KEYS.values()}, "source": record}


def _write_json(path: Path, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def run_ingestion(max_papers: int | None = None, skip_download: bool = False, publish: bool = True,
                  validator=None, paths: IngestPaths | None = None, grobid_available: bool | None = None,
                  sleep=None, run_id: str | None = None) -> dict:
    """Run the pipeline into staging, validate, and offer the run for publication."""
    check_max_papers(max_papers)  # before any service check or download
    paths = paths or IngestPaths()
    sleep = sleep or time.sleep
    validator = validator or validate_candidate
    # The generation this run is built on. It may publish only if that is still the
    # current one when it publishes, so an older run can never replace newer content.
    base_generation, base_error = corpus.current_generation_name(paths.corpus_dir, paths.v1_chunks_dir)

    raw = paths.metadata_file.read_bytes()
    papers = normalize_records(json.loads(raw.decode("utf-8")))  # paper IDs cleaned once, here
    targets = select_targets(papers, max_papers)
    if grobid_available is None:
        grobid_available = check_grobid_alive()
    run_id = run_id or new_run_id()
    staging = paths.staging_dir / run_id
    staging.mkdir(parents=True, exist_ok=False)

    print(f"Run {run_id}: {len(targets)} of {len(papers)} papers "
          f"({'full' if max_papers is None else 'partial'} run), GROBID {'up' if grobid_available else 'DOWN'}")
    outcomes, chunks, sources = [], {key: [] for key in CHUNK_KEYS.values()}, []
    for paper in tqdm(targets, desc="Ingesting"):
        outcome, paper_chunks = process_paper(paper, paths, grobid_available, skip_download, sleep)
        outcomes.append(outcome)
        sources.append(paper_chunks["source"])
        for key in CHUNK_KEYS.values():
            chunks[key].extend(paper_chunks[key])
    # Reconcile: exactly one outcome per target, in target order.
    assert [o["arxiv_id"] for o in outcomes] == [p["arxiv_id"] for p in targets]

    covered = corpus.coverage_of(chunks["abstract_chunks"], chunks["child_chunks"])
    report = {
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run_kind": "full" if max_papers is None else "partial",
        "max_papers": max_papers,
        "base_generation": base_generation,   # current when the run began ("v1" if none)
        "base_error": base_error,
        "skip_download": skip_download,
        "metadata_file": paths.metadata_file.name,
        "metadata_sha256": hashlib.sha256(raw).hexdigest(),
        "metadata_records": len(papers),
        "grobid_available": grobid_available,
        "inputs_complete": all(o["inputs_complete"] for o in outcomes),
        "targets": [p["arxiv_id"] for p in targets],
        "summary": {
            "pdf": dict(Counter(o["pdf"] for o in outcomes)),
            "extraction": dict(Counter(o["extraction"] or "none" for o in outcomes)),
            "fallback_reasons": dict(Counter(o["grobid"]["fallback_reason"] for o in outcomes
                                             if o["grobid"] and o["grobid"]["fallback_reason"])),
            "papers_with_body": len(covered["body"]),
            "papers_with_abstract": len(covered["abstract"]),
            "papers_without_chunks": [o["arxiv_id"] for o in outcomes
                                      if o["missing"]["body"] and o["missing"]["abstract"]],
            "inputs_incomplete": [o["arxiv_id"] for o in outcomes if not o["inputs_complete"]],
            "abstract_sources": dict(Counter(o["abstract_source"] for o in outcomes if o["abstract_source"])),
            "sections": dict(Counter(s["status"] for r in sources for s in r["sections"])),
            "skipped_sections": [{"arxiv_id": r["arxiv_id"], "index": s["index"], "heading": s["heading"],
                                  "reason": s["reason"], "chars": s["chars"]}
                                 for r in sources for s in r["sections"] if s["status"] == "skipped"],
            "chunks": {kind: len(chunks[key]) for kind, key in CHUNK_KEYS.items()},
        },
        "outcomes": outcomes,
    }
    for kind, key in CHUNK_KEYS.items():
        _write_json(staging / corpus.CHUNK_FILES[kind], chunks[key])
    _write_json(staging / corpus.SOURCE_FILE, sources)
    _write_json(staging / corpus.REPORT_FILE, report)

    # The validator reports the SHA-256 of the exact bytes it inspected (see
    # corpus.read_candidate). That stamp is kept as returned, never recomputed here:
    # hashing afterwards would describe bytes the validator never checked.
    validation = validator(staging)
    _write_json(staging / corpus.VALIDATION_FILE, validation)

    publication = None
    if publish:
        publication = corpus.publish(staging, paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)
    _print_summary(report, validation, publication, staging)
    return {"run_id": run_id, "staging_dir": staging, "report": report, "validation": validation,
            "publication": publication}


def _print_summary(report, validation, publication, staging):
    s = report["summary"]
    print(f"\nRun {report['run_id']} ({report['run_kind']}), staged in {staging}")
    print(f"  PDFs:        {s['pdf']}")
    print(f"  Extraction:  {s['extraction']}")
    if s["fallback_reasons"]:
        print(f"  Fallback:    {s['fallback_reasons']}")
    print(f"  Coverage:    {s['papers_with_body']} with body, {s['papers_with_abstract']} with abstract")
    if s["papers_without_chunks"]:
        print(f"  No chunks:   {s['papers_without_chunks']}")
    if s["inputs_incomplete"]:
        print(f"  Inputs incomplete for {len(s['inputs_incomplete'])} papers")
    print(f"  Chunks:      {s['chunks']}")
    print(f"  Validation:  {'passed' if validation.get('passed') else 'not passed'}")
    if publication is None:
        print("  Published:   no (publication not requested)")
    elif publication.published:
        print(f"  Published:   yes, generation {publication.generation} (checked against {publication.baseline})")
    else:
        print("  Published:   no; the run stays in staging because:")
        for p in publication.problems:
            print(f"    - {p}")


def preview(paths: IngestPaths | None = None, max_papers: int | None = None) -> dict:
    """Read-only: what a run would do for each target, judged from the files on disk."""
    check_max_papers(max_papers)
    paths = paths or IngestPaths()
    papers = normalize_records(json.loads(paths.metadata_file.read_bytes().decode("utf-8")))
    expected = {}
    for paper in select_targets(papers, max_papers):
        pid = paper["arxiv_id"]
        pdf = pdf_path_for(paths.pdf_dir, pid)
        cached = load_cached(paths.grobid_dir, pid)
        if not (pdf.exists() and pdf.stat().st_size > 0):
            if cached is not None and cached.get("extraction_status") == "success":
                expected[pid] = "reuse the cached GROBID extraction"  # even without the PDF
            else:
                expected[pid] = "download the PDF, then extract"
            continue
        if cached is None:
            expected[pid] = "extract with GROBID (not cached)"
        elif cached.get("extraction_status") == "success":
            expected[pid] = "reuse the cached GROBID extraction"
        else:
            expected[pid] = f"retry GROBID (cached {cached.get('extraction_status')}), else fallback"
    counts = Counter(expected.values())
    print(f"Preview: {len(expected)} of {len(papers)} papers")
    for action, n in counts.most_common():
        print(f"  {n:4}  {action}")
    for pid, action in expected.items():
        if action != "reuse the cached GROBID extraction":
            print(f"    {pid}: {action}")
    return {"targets": len(expected), "metadata_records": len(papers), "counts": dict(counts),
            "papers": expected}


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more (got {value}); leave it out for a full run")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PaperPilot ingestion pipeline (plan 1.5).")
    parser.add_argument("--max-papers", type=_positive_int, default=None, help="development run: first N papers")
    parser.add_argument("--skip-download", action="store_true", help="use only PDFs already on disk")
    parser.add_argument("--no-publish", action="store_true", help="stay in staging even if eligible")
    parser.add_argument("--preview", action="store_true", help="read-only: show what a run would do")
    args = parser.parse_args(argv)
    if args.preview:
        preview(max_papers=args.max_papers)
        return 0
    result = run_ingestion(max_papers=args.max_papers, skip_download=args.skip_download,
                           publish=not args.no_publish)
    return 0 if (result["publication"] is None or result["publication"].published) else 2


if __name__ == "__main__":
    raise SystemExit(main())
