"""
BM25 over the v2 child chunks (plan item 2.4).

v1's builder read data/chunks and wrote data/index, the frozen v1 BM25 files. It is in git
history (tag v1-baseline). Its v2 replacement (the published children, v1's tokenizer, an
atomic write into the v2 build folder) is plan item 2.4, Stage B.

Until then this command runs the build guards (plan 2.0) and stops, so it can't write v1's
BM25 files and no v2 index comes from the old code:

    python -m src.retrieval.bm25_index
"""
from src.config import V2_INDEX
from src.retrieval.index_build import NotRebuiltYet, main_for, preflight


def build_bm25_index(layout=V2_INDEX, **checks) -> None:
    preflight(layout, **checks)
    raise NotRebuiltYet("the BM25 builder", "2.4", "Stage B")


if __name__ == "__main__":
    raise SystemExit(main_for(build_bm25_index))
