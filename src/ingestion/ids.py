"""
Stable ID system for PaperPilot (plan item 1.3).

paper_id:        2401.12345            (new style)   or  solv-int/9901001  (old style)
abstract_id:     2401.12345::abstract
parent_id:       2401.12345::parent::0004
child_id:        2401.12345::parent::0004::child::0002

Three functions handle raw IDs and file names:
- clean_id()        removes only a trailing version suffix ("v2");
- id_to_filename()  makes a filesystem-safe, reversible name ("/" -> "_");
- filename_to_id()  reverses it.

One paper, one identity: IDs are cleaned once, when metadata is read
(src/ingestion/metadata.py). Past that point code *requires* clean IDs
(require_clean_id), so a versioned ID can't become a second identity in a file
name, a cache or a chunk. The download URL keeps its version; only the ID is cleaned.

Code that reads or writes a per-paper file (PDF, cached extraction) builds the
path from the ID with id_to_filename(), and never takes an ID from a file name
without filename_to_id().
"""
import re

_VERSION_SUFFIX = re.compile(r"v\d+$")

# "_" stands for "/" in file names, so an ID must not contain it (that keeps the
# mapping reversible). The rest are characters Windows or Unix forbid in names.
_FORBIDDEN_IN_ID = set('_\\:*?"<>|')


def clean_id(arxiv_id: str) -> str:
    """
    Remove surrounding whitespace and a trailing version suffix, nothing else.

        clean_id("2401.12345v2")        -> "2401.12345"
        clean_id("solv-int/9901001v1")  -> "solv-int/9901001"   (v1 code gave "sol")
    """
    paper_id = _VERSION_SUFFIX.sub("", arxiv_id.strip())
    if not paper_id:
        raise ValueError(f"not an arXiv ID: {arxiv_id!r}")
    return paper_id


def is_clean_id(paper_id: str) -> bool:
    """True when clean_id() would leave the ID unchanged."""
    return bool(paper_id) and paper_id == paper_id.strip() and not _VERSION_SUFFIX.search(paper_id)


def require_clean_id(paper_id: str) -> str:
    """Return the ID unchanged if it is clean; raise otherwise. Used past the metadata boundary."""
    if not isinstance(paper_id, str) or not is_clean_id(paper_id):
        raise ValueError(f"{paper_id!r} is not a clean paper ID; clean it once when reading "
                         f"metadata (src/ingestion/metadata.py)")
    return paper_id


def id_to_filename(paper_id: str) -> str:
    """
    Filesystem-safe name for a clean paper ID, without extension. Reversible.

        id_to_filename("2401.12345")        -> "2401.12345"
        id_to_filename("solv-int/9901001")  -> "solv-int_9901001"

    A versioned ID ("2401.12345v2") is refused: files are named only for clean IDs.
    """
    require_clean_id(paper_id)
    bad = sorted(set(paper_id) & _FORBIDDEN_IN_ID)
    if bad:
        raise ValueError(f"paper ID {paper_id!r} contains {bad}, which can't be stored reversibly")
    return paper_id.replace("/", "_")


def filename_to_id(name: str) -> str:
    """
    Reverse of id_to_filename(). Pass the name **without** its extension, e.g.
    Path("solv-int_9901001.pdf").stem.

    Careful: never call Path(...).stem on a bare new-style ID. Path("2401.12345").stem
    is "2401", because the ".12345" looks like an extension.
    """
    paper_id = name.replace("_", "/")
    if id_to_filename(paper_id) != name:
        raise ValueError(f"not a name made by id_to_filename(): {name!r}")
    return paper_id


def make_abstract_id(paper_id: str) -> str:
    return f"{paper_id}::abstract"


def make_parent_id(paper_id: str, parent_idx: int) -> str:
    return f"{paper_id}::parent::{parent_idx:04d}"


def make_child_id(parent_id: str, child_idx: int) -> str:
    return f"{parent_id}::child::{child_idx:04d}"


def parse_chunk_id(chunk_id: str) -> dict:
    """
    Parse a chunk ID back into its components.

    Returns dict with paper_id, chunk_type, parent_idx, child_idx.
    """
    parts = chunk_id.split("::")

    if len(parts) == 1:
        return {"paper_id": parts[0], "chunk_type": "paper"}

    if parts[1] == "abstract":
        return {"paper_id": parts[0], "chunk_type": "abstract"}

    # Check child BEFORE parent — child has more parts
    if "child" in parts:
        child_pos = parts.index("child")
        return {
            "paper_id": parts[0],
            "chunk_type": "child",
            "parent_idx": int(parts[2]),
            "child_idx": int(parts[child_pos + 1])
        }

    if parts[1] == "parent":
        return {
            "paper_id": parts[0],
            "chunk_type": "parent",
            "parent_idx": int(parts[2])
        }

    return {"paper_id": parts[0], "chunk_type": "unknown"}

def get_parent_id_from_child(child_id: str) -> str:
    """Extract parent_id from a child_id."""
    # 2401.12345::parent::0004::child::002
    # → 2401.12345::parent::0004
    parts = child_id.split("::")
    if len(parts) >= 3 and "child" in parts:
        child_pos = parts.index("child")
        return "::".join(parts[:child_pos])
    return None


if __name__ == "__main__":
    for raw in ["2401.12345v2", "solv-int/9901001v1"]:
        paper_id = clean_id(raw)
        child_id = make_child_id(make_parent_id(paper_id, 4), 2)
        print(f"{raw:22} -> paper_id {paper_id:18} file {id_to_filename(paper_id):18} child {child_id}")
        print(f"{'':22}    parsed child: {parse_chunk_id(child_id)}")
