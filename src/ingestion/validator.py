"""
The corpus validator (plan item 1.8). It replaces v1's validator, which wrote its report into
data/chunks (a frozen v1 file), ignored its folder argument, had no size checks and passed
an empty corpus.

validate_candidate(staging_dir) inspects one staged run through corpus.read_candidate(),
which reads each file once and fingerprints exactly those bytes, and returns
    {"validator", "passed", "problems", "critical", "samples", "stats", "limits", "validated_files"}
with validated_files = the fingerprints of the bytes it inspected. It never writes anything:
the pipeline saves the result into the run's staging folder.

Critical checks (any one fails the run), each counted in "critical":
- the run: a partial run presented as full; an empty corpus; outcomes that don't match the
  target list one to one; a source-section record that doesn't match the target list or is
  malformed; a section status the skip policy doesn't give for its extraction method,
  heading, length and evidence (chunker.policy_status); a target without body or abstract
  chunks whose outcome doesn't say why; outcome counts that disagree with the chunks;
- the chunks: duplicate IDs; malformed chunks; orphan children; a child not contained in its
  parent at its stated position; a child over 600 or a parent over 2,000 chars; child p90 over
  500 across the whole corpus (even when every child is under 600); a child equal to a parent
  over 600; overlap over 50 chars or inconsistent with the positions;
- the text: a retained section without chunks; a retained section whose parents don't
  reproduce it exactly (compared by fingerprint: whitespace-normalized, word boundaries
  kept); a parent its children don't cover; chunks from a section that isn't retained; an
  abstract that doesn't match its recorded source.

Coverage lost against the current generation, and approved exclusions, are checked by the
publisher (corpus.publish) under the lock, against the generation current at that moment.

Command line (read-only, prints a summary, exit 1 on any critical finding):
    python -m src.ingestion.validator data/staging/<run_id>
    python -m src.ingestion.validator --chunks-only data/chunks    # e.g. the frozen v1 files
"""
import argparse
import json
import math
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from src.config import CHILD_MAX_CHARS, CHILD_P90_MAX_CHARS, CHUNK_OVERLAP, PARENT_MAX_CHARS
from src.ingestion import corpus
from src.ingestion.chunker import EXTRACTION_METHODS, SECTION_STATUSES, normalize, policy_status, text_sha256
from src.ingestion.ids import clean_id

VALIDATOR = "stage_c_v1"
LIMITS = {"child_max_chars": CHILD_MAX_CHARS, "child_p90_max_chars": CHILD_P90_MAX_CHARS,
          "parent_max_chars": PARENT_MAX_CHARS, "max_overlap_chars": CHUNK_OVERLAP}
CHECKS = [
    # the run
    "partial_run_as_full", "empty_corpus", "outcomes_mismatch", "source_record_mismatch",
    "status_not_by_policy", "target_without_reason", "outcome_counts_mismatch",
    # the chunks
    "duplicate_chunk_ids", "malformed_chunks", "orphan_children", "child_not_in_parent",
    "child_too_long", "parent_too_long", "child_p90_too_high", "child_equals_large_parent", "bad_overlap",
    # the text
    "retained_section_without_chunks", "section_not_reconstructed", "parent_not_covered",
    "chunk_outside_retained_section", "abstract_mismatch",
]
SAMPLES = 5


def p90(values: list[int]) -> int:
    """Nearest-rank 90th percentile (the smallest value with at least 90% of values at or below it)."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


class Findings:
    def __init__(self):
        self.counts = Counter()
        self.samples = defaultdict(list)
        self.notes = {}

    def add(self, check: str, message: str) -> None:
        assert check in CHECKS, check
        self.counts[check] += 1
        if len(self.samples[check]) < SAMPLES:
            self.samples[check].append(message)

    def result(self, stats: dict) -> dict:
        problems = []
        for check in CHECKS:
            if self.counts[check]:
                note = self.notes.get(check) or "; ".join(self.samples[check][:2])
                problems.append(f"{check}: {self.counts[check]} ({note})")
        return {"validator": VALIDATOR, "passed": not problems, "problems": problems,
                "critical": {c: self.counts[c] for c in CHECKS}, "samples": dict(self.samples),
                "stats": stats, "limits": LIMITS}


# --- chunk checks (shared with --chunks-only) ------------------------------------------------------

def check_chunks(abstracts: list, parents: list, children: list, f: Findings, positions: bool = True) -> dict:
    """
    Checks on the chunk files alone. With positions=False (e.g. the v1 files, which have no
    char_start/char_end), containment is checked as a whitespace-normalized substring.
    """
    seen = set()
    for kind, chunks in (("abstract", abstracts), ("parent", parents), ("child", children)):
        for c in chunks:
            cid = c.get("chunk_id")
            if cid in seen:
                f.add("duplicate_chunk_ids", str(cid))
            seen.add(cid)
            text = c.get("text")
            if (not isinstance(text, str) or not text.strip() or c.get("chunk_type") != kind
                    or not isinstance(cid, str) or not cid.startswith(f"{c.get('arxiv_id')}::")
                    or c.get("char_count") != len(text)):
                f.add("malformed_chunks", f"{cid} ({kind})")

    parent_by_id = {p.get("chunk_id"): p for p in parents}
    for p in parents:
        if len(p.get("text") or "") > PARENT_MAX_CHARS:
            f.add("parent_too_long", f"{p['chunk_id']}: {len(p['text'])} chars")
    sizes = []
    for c in children:
        text = c.get("text") or ""
        sizes.append(len(text))
        if len(text) > CHILD_MAX_CHARS:
            f.add("child_too_long", f"{c.get('chunk_id')}: {len(text)} chars")
        parent = parent_by_id.get(c.get("parent_chunk_id"))
        if (parent is None or parent.get("arxiv_id") != c.get("arxiv_id")
                or not str(c.get("chunk_id")).startswith(f"{c.get('parent_chunk_id')}::child::")):
            f.add("orphan_children", f"{c.get('chunk_id')} -> {c.get('parent_chunk_id')}")
            continue
        if text == parent["text"] and len(parent["text"]) > CHILD_MAX_CHARS:
            f.add("child_equals_large_parent", f"{c['chunk_id']}: parent {len(parent['text'])} chars")
        if positions:
            ok = (c.get("section_index") == parent.get("section_index")
                  and parent["char_start"] <= c.get("char_start", -1) < c.get("char_end", -1) <= parent["char_end"]
                  and normalize(text) == normalize(parent["text"])[c["char_start"] - parent["char_start"]:
                                                                   c["char_end"] - parent["char_start"]])
        else:
            ok = normalize(text) in normalize(parent["text"])
        if not ok:
            f.add("child_not_in_parent", f"{c.get('chunk_id')} in {parent['chunk_id']}")
    if sizes and p90(sizes) > CHILD_P90_MAX_CHARS:
        f.add("child_p90_too_high", f"child p90 is {p90(sizes)} chars")
        f.notes["child_p90_too_high"] = f"child p90 is {p90(sizes)} chars, limit {CHILD_P90_MAX_CHARS}"

    def dist(values):
        if not values:
            return None
        return {"count": len(values), "median": statistics.median(values), "p90": p90(values), "max": max(values)}
    return {"chunks": {"abstract": len(abstracts), "parent": len(parents), "child": len(children)},
            "child_chars": dist(sizes), "parent_chars": dist([len(p.get("text") or "") for p in parents]),
            "abstract_chars": dist([len(a.get("text") or "") for a in abstracts])}


# --- text preservation ---------------------------------------------------------------------------

def _stitch(spans: list[tuple[int, int, str]], total: int, allow_overlap: bool, parent_text: str | None = None):
    """
    Rebuild normalized text from (start, end, normalized text) spans in order. A gap of one
    character is a space (checked against parent_text when given); anything else is a failure.
    Returns (text, problem).
    """
    out, cur = [], 0
    for i, (s, e, t) in enumerate(spans):
        if e - s != len(t):
            return None, f"span {s}-{e} holds {len(t)} chars"
        if i == 0 and s != 0:
            return None, f"starts at {s}, not 0"
        if s > cur + (1 if i else 0):
            return None, f"gap {cur}-{s}"
        if i and s == cur + 1:  # the space between two words, sentences or paragraphs
            if parent_text is not None and parent_text[cur] != " ":
                return None, f"char {cur} isn't a space"
            out.append(" " + t)
        else:  # s <= cur: the first span, adjacent pieces of one token, or an overlap
            if s < cur and not allow_overlap:
                return None, f"overlap {s}-{cur}"
            if e <= cur and i:
                return None, f"span {s}-{e} adds nothing"
            out.append(t[cur - s:])
        cur = e
    if cur != total:
        return None, f"ends at {cur}, expected {total}"
    return "".join(out), None


def check_text(records: list[dict], abstracts: list, parents: list, children: list, f: Findings) -> dict:
    by_paper = {kind: defaultdict(list) for kind in ("abstract", "parent", "child")}
    for kind, chunks in (("abstract", abstracts), ("parent", parents), ("child", children)):
        for c in chunks:
            by_paper[kind][c.get("arxiv_id")].append(c)
    children_of = defaultdict(list)
    for c in children:
        children_of[c.get("parent_chunk_id")].append(c)

    skipped, retained = [], 0
    for rec in records:
        pid = rec["arxiv_id"]
        sections = {s["index"]: s for s in rec["sections"]}
        parents_of = defaultdict(list)
        for p in by_paper["parent"][pid]:
            parents_of[p.get("section_index")].append(p)
        for c in by_paper["parent"][pid] + by_paper["child"][pid]:
            s = sections.get(c.get("section_index"))
            if s is None or s["status"] != "retained":
                f.add("chunk_outside_retained_section", f"{c.get('chunk_id')} (section {c.get('section_index')})")
        for s in rec["sections"]:
            if s["status"] == "skipped":
                skipped.append({"arxiv_id": pid, "index": s["index"], "heading": s["heading"],
                                "reason": s["reason"], "chars": s["chars"]})
            if s["status"] != "retained":
                continue
            retained += 1
            ps = sorted(parents_of.get(s["index"], []), key=lambda p: p.get("char_start", -1))
            where = f"{pid} section {s['index']} ({s['heading']!r})"
            if not ps:
                f.add("retained_section_without_chunks", where)
                continue
            text, problem = _stitch([(p.get("char_start", -1), p.get("char_end", -1), normalize(p.get("text")))
                                     for p in ps], s["chars"], allow_overlap=False)
            if problem is None and text_sha256(text) != s["sha256"]:
                problem = "text differs from the source"
            if problem:
                f.add("section_not_reconstructed", f"{where}: {problem}")
            for p in ps:
                kids = sorted(children_of.get(p["chunk_id"], []), key=lambda c: c.get("char_start", -1))
                ptext = normalize(p.get("text"))
                base = p.get("char_start", 0)
                spans = [(c.get("char_start", -1) - base, c.get("char_end", -1) - base, normalize(c.get("text")))
                         for c in kids]
                _, problem = _stitch(spans, len(ptext), allow_overlap=True, parent_text=ptext) if kids \
                    else (None, "no children")
                if problem:
                    f.add("parent_not_covered", f"{p['chunk_id']}: {problem}")
                for prev, c in zip(kids, kids[1:]):
                    overlap = max(0, prev.get("char_end", 0) - c.get("char_start", 0))
                    if c.get("overlap_chars") != overlap or overlap > CHUNK_OVERLAP:
                        f.add("bad_overlap", f"{c['chunk_id']}: overlap_chars {c.get('overlap_chars')}, "
                                             f"positions give {overlap}")
                if kids and kids[0].get("overlap_chars") != 0:
                    f.add("bad_overlap", f"{kids[0]['chunk_id']}: a parent's first child repeats nothing")

        own = by_paper["abstract"][pid]
        expected = rec.get("abstract")
        if len(own) > 1 or bool(own) != bool(expected):
            f.add("abstract_mismatch", f"{pid}: {len(own)} abstract chunks, record says "
                                       f"{expected['source'] if expected else 'none'}")
        elif own:
            a = own[0]
            text = normalize(a.get("text"))
            if (text_sha256(text) != expected["sha256"] or len(text) != expected["chars"]
                    or a.get("abstract_source") != expected["source"]):
                f.add("abstract_mismatch", f"{pid}: abstract text or source differs from the {expected['source']} abstract")
    return {"sections_retained": retained, "sections_skipped": skipped}


# --- the run --------------------------------------------------------------------------------

def check_run(report: dict, records: list, abstracts: list, children: list, parents: list, f: Findings) -> dict:
    targets = report.get("targets") or []
    kind = report.get("run_kind")
    if kind not in ("full", "partial"):
        f.add("partial_run_as_full", f"run_kind is {kind!r}")
    elif kind == "full" and (report.get("max_papers") is not None or len(targets) != report.get("metadata_records")
                             or len(set(targets)) != len(targets)):
        f.add("partial_run_as_full", f"a full run with {len(targets)} targets of {report.get('metadata_records')} "
                                     f"records (max_papers={report.get('max_papers')})")
    if not children and not abstracts:
        f.add("empty_corpus", "no child or abstract chunks")

    outcomes = report.get("outcomes") or []
    if [o.get("arxiv_id") for o in outcomes] != targets:
        f.add("outcomes_mismatch", "the outcomes don't list the targets one to one, in order")
    if [r.get("arxiv_id") for r in records] != targets:
        f.add("source_record_mismatch", "the source-section record doesn't list the targets one to one, in order")
    for r in records:
        sections = r.get("sections") or []
        method = r.get("extraction_method")
        ok = (method in (None, *EXTRACTION_METHODS)
              and [s.get("index") for s in sections] == list(range(len(sections)))
              and all(s.get("status") in SECTION_STATUSES for s in sections)
              and (method is not None or not sections))
        if not ok:
            f.add("source_record_mismatch", f"{r.get('arxiv_id')}: malformed record")
            continue
        # Every status must be the one the skip policy gives for this method, heading, length
        # and evidence: a skip the policy doesn't authorise (e.g. "Results" recorded as a
        # reference list) fails, whatever reason it names.
        for s in sections:
            expected = policy_status(method, s.get("heading", ""), s.get("chars", 0), s.get("reference_entries", 0))
            if (s["status"], s.get("reason")) != expected:
                f.add("status_not_by_policy", f"{r.get('arxiv_id')} section {s['index']} ({s.get('heading')!r}): "
                                              f"recorded {s['status']}/{s.get('reason')}, policy gives "
                                              f"{expected[0]}/{expected[1]}")

    body = Counter(clean_id(c["arxiv_id"]) for c in children if c.get("arxiv_id"))
    parent_count = Counter(clean_id(c["arxiv_id"]) for c in parents if c.get("arxiv_id"))
    abstract = Counter(clean_id(c["arxiv_id"]) for c in abstracts if c.get("arxiv_id"))
    target_set = set(targets)
    for pid in sorted(set(body) | set(parent_count) | set(abstract)):
        if pid not in target_set:
            f.add("malformed_chunks", f"chunks for {pid}, which is not a target")
    record_by_id = {r.get("arxiv_id"): r for r in records}
    for o in outcomes:
        pid, missing = o.get("arxiv_id"), o.get("missing") or {}
        if not body[pid] and not missing.get("body"):
            f.add("target_without_reason", f"{pid}: no body chunks and no recorded reason")
        if not abstract[pid] and not missing.get("abstract"):
            f.add("target_without_reason", f"{pid}: no abstract chunk and no recorded reason")
        rec_abstract = (record_by_id.get(pid) or {}).get("abstract")
        if (o.get("body_chunks") != body[pid] or o.get("parent_chunks") != parent_count[pid]
                or (body[pid] and missing.get("body")) or (abstract[pid] and missing.get("abstract"))
                or o.get("abstract_source") != (rec_abstract["source"] if rec_abstract and abstract[pid] else None)):
            f.add("outcome_counts_mismatch", f"{pid}: the outcome disagrees with the chunks")
    return {"targets": len(targets), "run_kind": kind,
            "papers_with_body": len(target_set & set(body)), "papers_with_abstract": len(target_set & set(abstract)),
            "abstract_sources": dict(Counter(r["abstract"]["source"] for r in records if r.get("abstract"))),
            "extraction_methods": dict(Counter(r.get("extraction_method") or "none" for r in records)),
            "children_with_overlap": sum(1 for c in children if c.get("overlap_chars"))}


# --- entry points -------------------------------------------------------------------------------

def check_candidate(data: dict) -> dict:
    """All checks on one candidate's parsed files (file name -> JSON)."""
    f = Findings()
    abstracts = data[corpus.CHUNK_FILES["abstract"]]
    parents = data[corpus.CHUNK_FILES["parent"]]
    children = data[corpus.CHUNK_FILES["child"]]
    records, report = data[corpus.SOURCE_FILE], data[corpus.REPORT_FILE]
    stats = check_run(report, records, abstracts, children, parents, f)
    stats.update(check_chunks(abstracts, parents, children, f, positions=True))
    stats.update(check_text(records, abstracts, parents, children, f))
    return f.result(stats)


def validate_candidate(staging_dir: Path) -> dict:
    """Validate one staged run (the pipeline's validator). Reads only; never writes."""
    def failure(problem):
        return {"validator": VALIDATOR, "passed": False, "problems": [problem], "critical": {}, "samples": {},
                "stats": {}, "limits": LIMITS}
    try:
        candidate = corpus.read_candidate(Path(staging_dir))
    except (OSError, ValueError) as e:
        return {**failure(f"the candidate can't be read: {e}"), "validated_files": {}}
    try:
        result = check_candidate(candidate.data)
    except (KeyError, TypeError, AttributeError, IndexError) as e:  # malformed files: fail, don't crash the run
        result = failure(f"malformed candidate: {e!r}")
    result["validated_files"] = candidate.hashes  # the bytes inspected, kept as returned (plan 1.5)
    return result


def check_chunk_folder(folder: Path) -> dict:
    """Chunk-level checks only (sizes, p90, IDs, orphans, containment) on any chunk folder. Reads only."""
    def load(kind):
        with open(Path(folder) / corpus.CHUNK_FILES[kind], encoding="utf-8") as fh:
            return json.load(fh)
    f = Findings()
    abstracts, parents, children = load("abstract"), load("parent"), load("child")
    positions = bool(children) and all("char_start" in c for c in children)
    stats = check_chunks(abstracts, parents, children, f, positions=positions)
    if not children and not abstracts:
        f.add("empty_corpus", "no child or abstract chunks")
    return f.result(stats)


def _print(result: dict, label: str) -> None:
    print(f"Validation of {label}: {'PASSED' if result['passed'] else 'FAILED'}")
    stats = result.get("stats") or {}
    for key in ("chunks", "child_chars", "parent_chars", "papers_with_body", "papers_with_abstract",
                "abstract_sources", "sections_retained"):
        if key in stats:
            print(f"  {key}: {stats[key]}")
    if "sections_skipped" in stats:
        print(f"  sections_skipped: {len(stats['sections_skipped'])}")
    for p in result["problems"]:
        print(f"  [FAIL] {p}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate a staged run (plan 1.8). Read-only.")
    parser.add_argument("folder", type=Path, help="a staging folder, or a chunk folder with --chunks-only")
    parser.add_argument("--chunks-only", action="store_true", help="only the chunk-level checks")
    args = parser.parse_args(argv)
    result = check_chunk_folder(args.folder) if args.chunks_only else validate_candidate(args.folder)
    _print(result, str(args.folder))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
