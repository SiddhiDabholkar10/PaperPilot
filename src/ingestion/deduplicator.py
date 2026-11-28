"""
Duplicate check for the paper metadata (plan item 1.1).

**Report-only.** This module never modifies the metadata file. It reads it,
lists duplicate *candidates* and writes `dedup_report.json`. Removing a paper
changes the corpus, so any removal goes through the target list (plan 1.5)
and is recorded as a corpus change, never done silently here.

The report is written beside the metadata file it checks (dedup_report.json),
unless another path is given, so checking a scratch copy never replaces the
corpus's own report.

A paper is a duplicate candidate when:
- it has the same arXiv ID as an earlier record, ignoring the version suffix
  (exact duplicate), or
- its title similarity > TITLE_THRESHOLD **and** its abstract similarity >
  ABSTRACT_THRESHOLD against an earlier, non-duplicate record (near duplicate).

The near-duplicate rules are unchanged from v1. Exact duplicates now also catch
two versions of one paper (`2401.12345v1` / `2401.12345v2`); the corpus has none.

Run from the repo root:
    python -m src.ingestion.deduplicator
"""
import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from tqdm import tqdm

from src.config import METADATA_FILE
from src.ingestion.ids import clean_id

REPORT_NAME = "dedup_report.json"

TITLE_THRESHOLD = 0.85
ABSTRACT_THRESHOLD = 0.80


def normalize_title(title: str) -> str:
    """Normalize title for comparison."""
    # Lowercase
    title = title.lower()
    # Remove punctuation
    title = re.sub(r'[^\w\s]', '', title)
    # Remove extra whitespace
    title = re.sub(r'\s+', ' ', title).strip()
    return title


def title_similarity(t1: str, t2: str) -> float:
    """Simple word overlap similarity between two titles."""
    words1 = set(normalize_title(t1).split())
    words2 = set(normalize_title(t2).split())

    # Remove common stop words
    stop_words = {
        'a', 'an', 'the', 'of', 'in', 'on', 'for',
        'to', 'and', 'or', 'with', 'via', 'using',
        'towards', 'toward', 'from', 'is', 'are'
    }
    words1 = words1 - stop_words
    words2 = words2 - stop_words

    if not words1 or not words2:
        return 0.0

    intersection = words1 & words2
    union = words1 | words2
    return len(intersection) / len(union)


def abstract_similarity(a1: str, a2: str) -> float:
    """Simple word overlap similarity between two abstracts."""
    # Use first 200 chars only — enough to detect duplicates, fast
    a1 = a1[:200].lower()
    a2 = a2[:200].lower()

    words1 = set(re.findall(r'\w+', a1))
    words2 = set(re.findall(r'\w+', a2))

    stop_words = {
        'a', 'an', 'the', 'of', 'in', 'on', 'for',
        'to', 'and', 'or', 'with', 'we', 'our',
        'this', 'that', 'is', 'are', 'paper', 'propose'
    }
    words1 = words1 - stop_words
    words2 = words2 - stop_words

    if not words1 or not words2:
        return 0.0

    intersection = words1 & words2
    union = words1 | words2
    return len(intersection) / len(union)


def find_duplicates(
    papers: list[dict],
    title_threshold: float = TITLE_THRESHOLD,
    abstract_threshold: float = ABSTRACT_THRESHOLD,
) -> dict:
    """
    List duplicate candidates in `papers`. Pure function: no file access, and
    `papers` is not modified.

    The first record of each group counts as the original; later records are
    the candidates. `unique_count` is how many records would remain if every
    candidate were removed.
    """
    # Step 1: exact duplicates by arXiv ID, ignoring the version suffix
    first_position = {}
    exact = []
    id_unique = []
    for position, paper in enumerate(papers):
        arxiv_id = clean_id(paper["arxiv_id"])
        if arxiv_id in first_position:
            original = first_position[arxiv_id]
            exact.append({
                "candidate_position": position,
                "original_position": original,
                "arxiv_id": arxiv_id,
                "stored_ids": [papers[original]["arxiv_id"], paper["arxiv_id"]],
            })
        else:
            first_position[arxiv_id] = position
            id_unique.append(paper)

    # Step 2: near duplicates by title + abstract similarity
    unique = []
    near = []
    for paper in tqdm(id_unique, desc="Checking near-duplicates"):
        match = None
        for kept in unique:
            t_sim = title_similarity(paper["title"], kept["title"])
            # Only check the abstract if the title is similar (saves computation)
            if t_sim > title_threshold:
                a_sim = abstract_similarity(paper.get("abstract", ""), kept.get("abstract", ""))
                if a_sim > abstract_threshold:
                    match = {
                        "candidate": paper["arxiv_id"],
                        "matches": kept["arxiv_id"],
                        "title_sim": round(t_sim, 3),
                        "abstract_sim": round(a_sim, 3),
                        "title": paper["title"],
                    }
                    break
        if match:
            near.append(match)
        else:
            unique.append(paper)

    return {
        "record_count": len(papers),
        "unique_id_count": len(id_unique),
        "unique_count": len(unique),
        "exact_duplicate_candidates": exact,
        "near_duplicate_candidates": near,
    }


def write_dedup_report(
    metadata_file: Path = METADATA_FILE,
    report_file: Path | None = None,
    title_threshold: float = TITLE_THRESHOLD,
    abstract_threshold: float = ABSTRACT_THRESHOLD,
) -> dict:
    """
    Check `metadata_file` for duplicates and write the report to `report_file`,
    by default dedup_report.json beside the metadata file. The metadata file is
    only read, never written.
    """
    metadata_file = Path(metadata_file)
    report_file = Path(report_file) if report_file else metadata_file.parent / REPORT_NAME
    if report_file.resolve() == metadata_file.resolve():
        raise ValueError(f"report_file must not be the metadata file: {metadata_file}")

    raw = metadata_file.read_bytes()
    papers = json.loads(raw.decode("utf-8"))
    print(f"Checking {len(papers)} records for duplicates (report-only)")

    result = find_duplicates(papers, title_threshold, abstract_threshold)
    report = {
        "mode": "report_only",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "input_file": metadata_file.name,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "title_threshold": title_threshold,
        "abstract_threshold": abstract_threshold,
        **result,
    }

    report_file.parent.mkdir(parents=True, exist_ok=True)
    with open(report_file, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    n_exact = len(result["exact_duplicate_candidates"])
    n_near = len(result["near_duplicate_candidates"])
    print(f"  Records:                    {result['record_count']}")
    print(f"  Exact duplicate candidates: {n_exact}")
    print(f"  Near-duplicate candidates:  {n_near}")
    print(f"  Unique if all removed:      {result['unique_count']}")
    for c in result["exact_duplicate_candidates"]:
        print(f"    exact: {c['arxiv_id']} at positions {c['original_position']} and {c['candidate_position']}")
    for c in result["near_duplicate_candidates"]:
        print(f"    near:  {c['candidate']} ~ {c['matches']} "
              f"(title {c['title_sim']}, abstract {c['abstract_sim']}): {c['title'][:70]}")
    print(f"Report saved to {report_file} (metadata file not modified)")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report-only duplicate check for paper metadata.")
    parser.add_argument("--metadata", type=Path, default=METADATA_FILE)
    parser.add_argument("--report", type=Path, default=None,
                        help=f"default: {REPORT_NAME} beside the metadata file")
    args = parser.parse_args(argv)
    write_dedup_report(args.metadata, args.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
