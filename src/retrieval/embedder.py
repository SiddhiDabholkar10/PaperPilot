"""
Embeddings for the v2 index (plan item 2.1).

v1's embedder read data/chunks and rewrote one 1 GB JSON file in data/embeddings every 10
batches, with a cache keyed by chunk ID alone (v1 and v2 share 28,416 chunk IDs, most of
them with different text). It is in git history (tag v1-baseline). Its v2 replacement
(float32 shards, reused only when the text fingerprints and the pinned encoder match) is
plan item 2.1, Stage B.

Until then this command runs the build guards (plan 2.0) and stops, so it can't write v1's
embeddings and no v2 embedding comes from the old code:

    python -m src.retrieval.embedder
"""
from src.config import V2_INDEX
from src.retrieval.index_build import NotRebuiltYet, main_for, preflight


def run_embedding(layout=V2_INDEX, **checks) -> None:
    preflight(layout, **checks)
    raise NotRebuiltYet("the embedder", "2.1", "Stage B")


if __name__ == "__main__":
    raise SystemExit(main_for(run_embedding))
