"""
Reading paper metadata: the one place where paper IDs are cleaned (plan item 1.3).

Every ingestion step that works from the metadata file reads it with
load_metadata(). Each record's `arxiv_id` is cleaned (version suffix removed),
so the same paper ID is used for file names, lookups and chunk fields. Other
fields, including the versioned `pdf_url`, are kept as stored.

The file itself is only read, never rewritten.
"""
import json
from collections import Counter
from pathlib import Path

from src.config import METADATA_FILE
from src.ingestion.ids import clean_id


def normalize_records(papers: list[dict]) -> list[dict]:
    """
    Copies of `papers` with `arxiv_id` cleaned. Raises ValueError if two records
    are the same paper (e.g. `2401.12345v1` and `2401.12345v2`): which one to keep
    is a corpus decision for the target list (plan 1.5), not something to guess here.
    """
    out = [{**p, "arxiv_id": clean_id(p["arxiv_id"])} for p in papers]
    dupes = sorted(pid for pid, n in Counter(p["arxiv_id"] for p in out).items() if n > 1)
    if dupes:
        raise ValueError(f"{len(dupes)} paper IDs appear more than once after cleaning: {dupes[:5]}")
    return out


def load_metadata(metadata_file: Path = METADATA_FILE) -> list[dict]:
    with open(metadata_file, "r", encoding="utf-8") as f:
        return normalize_records(json.load(f))


def by_clean_id(papers: list[dict]) -> dict[str, dict]:
    """Records keyed by clean paper ID, for joining to chunks (whose IDs are always clean)."""
    return {p["arxiv_id"]: p for p in normalize_records(papers)}
