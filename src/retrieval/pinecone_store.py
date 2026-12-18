"""
The Pinecone upload for the v2 index (plan item 2.2, Stage C).

v1's version wrote the frozen v1 database (data/paperpilot.db, with INSERT OR IGNORE, so
rows were never updated) and uploaded to the v1 index, logging uploads by chunk ID inside
that same database. It is in git history (tag v1-baseline). Its v2 replacements are:
- plan 2.3 (Stage B, done): src/retrieval/database.py builds a fresh database in the v2
  build folder;
- plan 2.2 (Stage C, after approval): a new index `paperpilot-v2`, with an upload log of
  its own, resumed only for records whose whole fingerprint matches and that are present
  in the remote index.

Until Stage C the command runs the build guards (plan 2.0) and stops, so it can't write
v1's index, and nothing reaches Pinecone:

    python -m src.retrieval.pinecone_store

Kept from v1, because 2.2 keeps v1's metadata fields: the pure helpers below. Known bug,
fixed in 2.2 with a test: safe_int() keeps only the first 4 characters (a rule meant for
years), so 12 large citation counts are truncated in v1 (e.g. 228,510 -> 2,285). The
database (2.3) already uses database.parse_count(), which never truncates; 2.2 switches
the metadata to it.
"""
import json
from pathlib import Path

from src.config import ENRICHED_FILE, V2_INDEX
from src.ingestion.metadata import by_clean_id
from src.retrieval.index_build import NotRebuiltYet, main_for, preflight


# --- Safe helpers (v1) ---

def safe_int(value, fallback: int = 0) -> int:
    """Safely parse an integer with fallback."""
    try:
        if value is None or value == "":
            return fallback
        return int(str(value)[:4])
    except (ValueError, TypeError):
        return fallback


def safe_year(chunk: dict) -> int:
    """Extract year safely from chunk or published date."""
    year = chunk.get("year")
    if year:
        return safe_int(year)
    published = chunk.get("published", "")
    if published and len(published) >= 4:
        return safe_int(published[:4])
    return 0


def sanitize_metadata_value(value):
    """Ensure Pinecone metadata value is a valid primitive/list type."""
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        # Pinecone allows list[str] metadata values.
        return [str(v) for v in value if v is not None]
    # Fallback for unexpected types (e.g., dict)
    return str(value)


def sanitize_metadata(metadata: dict) -> dict:
    """Remove/convert unsupported metadata values before Pinecone upsert."""
    return {k: sanitize_metadata_value(v) for k, v in metadata.items()}


def get_index_stats(index) -> dict:
    """Safely get Pinecone index stats."""
    try:
        stats = index.describe_index_stats()
        # Handle both attribute and dict access
        if hasattr(stats, "total_vector_count"):
            return {"total_vector_count": stats.total_vector_count}
        elif isinstance(stats, dict):
            return {"total_vector_count": stats.get("total_vector_count", 0)}
        else:
            return {"total_vector_count": str(stats)}
    except Exception as e:
        return {"total_vector_count": f"error: {e}"}


# --- Data loading ---

def load_enriched_map(enriched_file: Path = ENRICHED_FILE) -> dict:
    """Enrichment data keyed by clean paper ID, the ID chunks carry (plan 2.0)."""
    with open(enriched_file, encoding="utf-8") as f:
        return by_clean_id(json.load(f))


# --- Pinecone metadata (v1's fields) ---

def build_pinecone_metadata(
    chunk: dict,
    enriched_map: dict
) -> dict:
    """Build lightweight Pinecone metadata for a chunk."""
    arxiv_id = chunk["arxiv_id"]
    enriched = enriched_map.get(arxiv_id, {})

    metadata = {
        "chunk_id": chunk["chunk_id"],
        "arxiv_id": arxiv_id,
        "title": chunk.get("title", "")[:200],
        "year": safe_year(chunk),
        "section": chunk.get("section", "")[:100],
        "section_heading": chunk.get("section_heading", "")[:100],
        "chunk_type": chunk.get("chunk_type", "child"),
        "parent_chunk_id": chunk.get("parent_chunk_id", ""),
        "extraction_method": chunk.get("extraction_method", ""),
        "citation_count": safe_int(enriched.get("citation_count", 0)),
        "influential_citation_count": safe_int(
            enriched.get("influential_citation_count", 0)
        ),
        "primary_category": chunk.get("primary_category", ""),
    }
    return sanitize_metadata(metadata)


# --- Main ---

def run_store(layout=V2_INDEX, **checks) -> None:
    preflight(layout, **checks)
    raise NotRebuiltYet("the Pinecone upload", "2.2", "Stage C")


if __name__ == "__main__":
    raise SystemExit(main_for(run_store))
