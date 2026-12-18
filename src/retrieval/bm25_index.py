"""
BM25 over the v2 child chunks (plan item 2.4).

    python -m src.retrieval.bm25_index

Reads the published children through the build (src/retrieval/index_build.py) and writes,
inside the v2 build folder only:

    bm25/v-<id>/bm25_index.pkl        rank_bm25's BM25Okapi, with v1's parameters
    bm25/v-<id>/bm25_chunk_ids.json   document i is child chunk i: the chunk IDs, in order

The same tokenizer as v1 (retriever_utils.tokenize), the same parameters, children only
(Phase 3 decides about the abstracts), so Phase 3 compares like with like. Before the stage
is recorded, every document is checked against its child chunk: exactly the same terms with
the same counts (the check `artifacts verify` makes for v1). Both files are written into
this run's version folder and switch together when build.json records it (review of
Stage B: replaced one at a time, an interrupted rebuild paired a new index with the old
ID list).

The stage's inputs include the tokenizer's source code (its SHA-256), the rank_bm25
version and the parameters, so a change to any of them rebuilds the index.

v1's builder read data/chunks and wrote data/index, the frozen v1 BM25 files; it is in git
history (tag v1-baseline).
"""
import inspect
import json
import pickle
from collections import Counter
from importlib import metadata

from rank_bm25 import BM25Okapi

from src.config import V2_INDEX
from src.ingestion import corpus
from src.retrieval.index_build import BuildRefused, main_for, open_build, sha256_bytes
from src.retrieval.retriever_utils import tokenize

STAGE = "bm25"
FORMAT = 2  # 2: in a version folder
PARAMS = {"k1": 1.5, "b": 0.75, "epsilon": 0.25}  # rank_bm25's defaults, which v1 used


def tokenizer_identity() -> dict:
    return {"function": f"{tokenize.__module__}.{tokenize.__name__}",
            "source_sha256": sha256_bytes(inspect.getsource(tokenize).encode("utf-8"))}


def stage_inputs() -> dict:
    return {"format": FORMAT, "reads": [corpus.CHUNK_FILES["child"]], "tokenizer": tokenizer_identity(),
            "rank_bm25": metadata.version("rank-bm25"), "params": PARAMS}


def term_mismatches(bm25, ids: list[str], children: list[dict]) -> list[str]:
    """Problems between a BM25 index, its ID list and the child chunks (empty when they agree)."""
    problems = []
    if ids != [c["chunk_id"] for c in children]:
        problems.append("the ID list isn't the child chunk IDs in order")
    freqs = list(getattr(bm25, "doc_freqs", []))
    if bm25.corpus_size != len(children) or len(freqs) != len(children):
        problems.append(f"the index holds {bm25.corpus_size} documents for {len(children)} children")
        return problems
    bad = [c["chunk_id"] for c, f in zip(children, freqs) if Counter(tokenize(c["text"])) != f]
    if bad:
        problems.append(f"{len(bad)} documents don't have exactly their child's terms, e.g. {bad[:3]}")
    return problems


def build_bm25_index(layout=V2_INDEX, **checks) -> dict:
    """Build (or reuse) the BM25 stage. Returns the document count; {} if it was already complete."""
    with open_build(layout, **checks) as build:
        inputs = stage_inputs()
        if build.completed(STAGE, inputs):
            print(f"BM25 already built for generation {build.generation} with these settings; nothing to do")
            return {}
        children = build.read_corpus("child")
        ids = [c["chunk_id"] for c in children]
        if len(set(ids)) != len(ids):
            raise BuildRefused("the child chunks have duplicate IDs")
        print(f"Building BM25 over {len(children)} children...")
        bm25 = BM25Okapi([tokenize(c["text"]) for c in children], **PARAMS)
        problems = term_mismatches(bm25, ids, children)
        if problems:
            raise BuildRefused("the BM25 index doesn't match the children: " + "; ".join(problems))
        with build.new_version(STAGE, layout.bm25_dir) as folder:  # both files switch together
            index, id_list = folder / layout.bm25_index.name, folder / layout.bm25_ids.name
            with open(index, "wb") as f:
                pickle.dump(bm25, f)
            id_list.write_text(json.dumps(ids, ensure_ascii=False), encoding="utf-8")
            build.record(STAGE, inputs, folder, [index, id_list])
        empty = sum(1 for n in bm25.doc_len if n == 0)
        print(f"BM25 built: {len(ids)} documents ({empty} with no terms) -> {folder}")
        return {"documents": len(ids), "empty_documents": empty}


if __name__ == "__main__":
    raise SystemExit(main_for(build_bm25_index))
