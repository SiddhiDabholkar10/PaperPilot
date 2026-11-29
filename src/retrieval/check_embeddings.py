"""
Sanity checks for the v2 embeddings (plan item 2.1).

v1's script compared the 1 GB JSON embeddings in data/embeddings with data/chunks, and ran
as soon as it was imported. It is in git history (tag v1-baseline). Plan item 2.1 (Stage B)
rewrites it for the new float32 format.

Until then this command runs the build guards (plan 2.0) and stops:

    python -m src.retrieval.check_embeddings
"""
from src.config import V2_INDEX
from src.retrieval.index_build import NotRebuiltYet, main_for, preflight


def check_embeddings(layout=V2_INDEX, **checks) -> None:
    preflight(layout, **checks)
    raise NotRebuiltYet("the embedding check", "2.1", "Stage B")


if __name__ == "__main__":
    raise SystemExit(main_for(check_embeddings))
