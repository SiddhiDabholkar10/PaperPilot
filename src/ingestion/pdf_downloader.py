"""
PDF download, one paper at a time (plan 1.5).

download_pdf() returns what happened, so the pipeline can record an outcome for every
target paper:
- "cached" / "downloaded": the PDF is on disk;
- "not_found": arXiv answered 404 or 410, so this revision has no PDF (e.g. it was withdrawn).
  That is a confirmed answer about the paper;
- "unavailable": anything else (connection error, timeout, another HTTP error, a response
  that isn't a PDF). That says nothing about the paper, so the run's inputs are incomplete.

A download is written to a temporary file and swapped in only once complete, so an
interrupted download can never look like a cached PDF later. A response that isn't a PDF
(e.g. an HTML error page) is never saved as "<id>.pdf".
"""
import json
import os
import time
from pathlib import Path

import requests
from tqdm import tqdm

from src.config import PDF_DIR, METADATA_FILE
from src.fileutils import unique_partial
from src.ingestion.ids import clean_id, id_to_filename
from src.ingestion.metadata import load_metadata

DELAY_SECONDS = 3  # polite delay between PDF downloads
USER_AGENT = "PaperPilot/1.0 (research project)"
PDF_MAGIC = b"%PDF-"
CONFIRMED_MISSING = {404, 410}  # arXiv has no PDF for this revision


def pdf_path_for(pdf_dir: Path, arxiv_id: str) -> Path:
    return pdf_dir / f"{id_to_filename(arxiv_id)}.pdf"


def download_pdf(paper: dict, pdf_dir: Path = PDF_DIR, timeout: int = 30) -> tuple[str, str | None]:
    """
    Make sure one paper's PDF is on disk. Returns (status, error), status being one of
    "cached", "downloaded", "not_found" or "unavailable" (see the module doc).
    """
    path = pdf_path_for(pdf_dir, paper["arxiv_id"])
    if path.exists() and path.stat().st_size > 0:
        return "cached", None

    try:
        response = requests.get(paper["pdf_url"], timeout=timeout, headers={"User-Agent": USER_AGENT})
        code = response.status_code
        content = response.content
    except Exception as e:
        return "unavailable", f"{type(e).__name__}: {e}"
    if code in CONFIRMED_MISSING:
        return "not_found", f"HTTP {code} for {paper['pdf_url']}"
    if code != 200:
        return "unavailable", f"HTTP {code} for {paper['pdf_url']}"
    if not content.startswith(PDF_MAGIC):
        return "unavailable", f"not a PDF (starts with {content[:15]!r})"

    pdf_dir.mkdir(parents=True, exist_ok=True)
    tmp = unique_partial(path)
    try:
        tmp.write_bytes(content)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return "downloaded", None


def download_pdfs(
    metadata_file: Path = METADATA_FILE,
    pdf_dir: Path = PDF_DIR,
    max_papers: int = None,
    delay: float = DELAY_SECONDS
) -> dict:
    """Download every paper's PDF (standalone use; the pipeline calls download_pdf per target)."""
    papers = load_metadata(metadata_file)  # IDs cleaned; pdf_url keeps its version
    if max_papers:
        papers = papers[:max_papers]

    results = {"success": [], "failed": []}
    for paper in tqdm(papers, desc="Downloading PDFs"):
        status, error = download_pdf(paper, pdf_dir)
        if status in ("not_found", "unavailable"):
            print(f"\nFailed {paper['arxiv_id']} ({status}): {error}")
            results["failed"].append(paper["arxiv_id"])
        else:
            results["success"].append(paper["arxiv_id"])
        if status != "cached":
            time.sleep(delay)

    print(f"\nDownload complete:")
    print(f"  Success: {len(results['success'])}")
    print(f"  Failed:  {len(results['failed'])}")
    if results["failed"]:
        print(f"  Failed IDs: {results['failed']}")

    pdf_dir.mkdir(parents=True, exist_ok=True)
    with open(pdf_dir / "download_results.json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    return results


def main(argv: list[str] | None = None) -> int:
    """
    python -m src.ingestion.pdf_downloader                      # every paper in the metadata
    python -m src.ingestion.pdf_downloader --ids 2505.15075 ...  # only the named papers
    """
    import argparse
    parser = argparse.ArgumentParser(description="Download paper PDFs from arXiv.")
    parser.add_argument("--ids", nargs="+", help="only these paper IDs")
    args = parser.parse_args(argv)
    if not args.ids:
        download_pdfs()
        return 0
    by_id = {p["arxiv_id"]: p for p in load_metadata(METADATA_FILE)}
    ok = True
    for raw_id in args.ids:
        paper = by_id.get(clean_id(raw_id))
        if paper is None:
            print(json.dumps({"arxiv_id": raw_id, "status": "failed", "error": "not in the metadata"}))
            ok = False
            continue
        status, error = download_pdf(paper)
        print(json.dumps({"arxiv_id": paper["arxiv_id"], "pdf_url": paper["pdf_url"], "status": status,
                          "error": error}))
        ok = ok and status in ("cached", "downloaded")
        time.sleep(DELAY_SECONDS)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
