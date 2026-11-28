import re
from src.config import (
    PARENT_CHUNK_SIZE, CHILD_CHUNK_SIZE, CHUNK_OVERLAP,
)
from src.ingestion.ids import make_abstract_id, make_parent_id, make_child_id, require_clean_id


def clean_section_text(text: str) -> str:
    """Clean text from a Grobid-extracted section."""
    # Remove excessive whitespace
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r'[ \t]+', ' ', text)
    # Remove leftover XML artifacts
    text = re.sub(r'<[^>]+>', '', text)
    return text.strip()


def make_chunks_from_text(
    text: str,
    chunk_size: int,
    overlap: int = CHUNK_OVERLAP
) -> list[str]:
    """Split text into chunks of approximately chunk_size chars with overlap."""
    if not text.strip():
        return []

    # Split by paragraphs first
    paragraphs = [p.strip() for p in text.split('\n\n') if p.strip()]
    
    chunks = []
    current = []
    current_size = 0

    for para in paragraphs:
        if current_size + len(para) > chunk_size and current:
            chunks.append('\n\n'.join(current))
            # Overlap: keep last paragraph
            last = current[-1]
            current = [last, para] if len(last) <= overlap * 3 else [para]
            current_size = sum(len(p) for p in current)
        else:
            current.append(para)
            current_size += len(para)

    if current:
        chunks.append('\n\n'.join(current))

    return [c for c in chunks if len(c) > 80]


def chunk_paper(paper: dict, metadata: dict) -> dict:
    """
    Convert a Grobid-extracted paper into parent + child chunks.
    
    Structure:
    - 1 abstract chunk (special, always retrieved with parent)
    - N parent chunks per section (large, for synthesis context)
    - M child chunks per parent (small, for retrieval matching)
    """

    arxiv_id = require_clean_id(paper["arxiv_id"])  # same ID for chunk fields and chunk IDs
    base_meta = {
        "arxiv_id": arxiv_id,
        "title": metadata.get("title", paper.get("title", "")),
        "authors": metadata.get("authors", paper.get("authors", [])),
        "published": metadata.get("published", ""),
        "year": metadata.get("published", "")[:4],
        "categories": metadata.get("categories", []),
        "primary_category": metadata.get("primary_category", ""),
        "extraction_method": paper.get("extraction_method", "grobid"),
    }

    abstract_chunks = []
    parent_chunks = []
    child_chunks = []

    # --- Abstract chunk (special) ---
    abstract_text = clean_section_text(paper.get("abstract", ""))
    if abstract_text:
        abstract_chunk = {
            **base_meta,
            "chunk_id": make_abstract_id(arxiv_id),
            "chunk_type": "abstract",
            "section": "ABSTRACT",
            "section_heading": "Abstract",
            "text": abstract_text,
            "parent_chunk_id": None,
            "char_count": len(abstract_text)
        }
        abstract_chunks.append(abstract_chunk)

    # --- Section chunks ---
    parent_idx = 0
    child_idx = 0

    for section in paper.get("sections", []):
        heading = section.get("heading", "")
        section_num = section.get("section_num", "")
        
        # Skip empty or noise sections
        section_text = clean_section_text(section.get("text", ""))
        if not section_text or len(section_text) < 100:
            continue

        # Skip reference/acknowledgment sections
        heading_lower = heading.lower()
        if any(skip in heading_lower for skip in [
            "acknowledg", "appendix", "funding", "declaration"
        ]):
            continue

        # Normalize section name
        section_label = heading.upper() if heading else f"SECTION_{section_num}"

        # --- Parent chunks (large, for synthesis) ---
        parent_texts = make_chunks_from_text(section_text, PARENT_CHUNK_SIZE)

        for parent_text in parent_texts:
            parent_chunk_id = make_parent_id(arxiv_id, parent_idx)

            parent_chunk = {
                **base_meta,
                "chunk_id": parent_chunk_id,
                "chunk_type": "parent",
                "section": section_label,
                "section_heading": heading,
                "section_num": section_num,
                "text": parent_text,
                "parent_chunk_id": None,
                "char_count": len(parent_text)
            }
            parent_chunks.append(parent_chunk)

            # --- Child chunks (small, for retrieval) ---
            child_texts = make_chunks_from_text(parent_text, CHILD_CHUNK_SIZE)

            for child_text in child_texts:
                child_chunk = {
                    **base_meta,
                    "chunk_id": make_child_id(parent_chunk_id, child_idx),
                    "chunk_type": "child",
                    "section": section_label,
                    "section_heading": heading,
                    "section_num": section_num,
                    "text": child_text,
                    "parent_chunk_id": parent_chunk_id,
                    "char_count": len(child_text)
                }
                child_chunks.append(child_chunk)
                child_idx += 1

            parent_idx += 1

    return {
        "arxiv_id": arxiv_id,
        "abstract_chunks": abstract_chunks,
        "parent_chunks": parent_chunks,
        "child_chunks": child_chunks,
        "stats": {
            "abstract_chunks": len(abstract_chunks),
            "parent_chunks": len(parent_chunks),
            "child_chunks": len(child_chunks),
            "sections_processed": len(paper.get("sections", [])),
            "references": len(paper.get("references", []))
        }
    }


# v1's chunk_all() chunked every cached file in the folder and wrote the shared chunk files
# (data/chunks, the frozen v1 files). It was removed in plan 1.5: the pipeline chunks each
# target paper with chunk_paper() and writes only to its staging folder.
