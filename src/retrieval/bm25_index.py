"""
BM25 over the v2 child chunks (plan item 2.4) and over the v2 parent chunks (plan item 3.9).

    python -m src.retrieval.bm25_index              # the child BM25 (stage "bm25")
    python -m src.retrieval.bm25_index --parents    # the parent BM25 (stage "bm25_parent")

Reads the published chunks through the build (src/retrieval/index_build.py) and writes,
inside the v2 build folder only:

    bm25/v-<id>/bm25_index.pkl               rank_bm25's BM25Okapi, with v1's parameters
    bm25/v-<id>/bm25_chunk_ids.json          document i is child chunk i: the chunk IDs, in order
    bm25_parent/v-<id>/bm25_index.pkl        the same, over the parent chunks (plan 3.9)
    bm25_parent/v-<id>/bm25_chunk_ids.json   document i is parent chunk i

The same tokenizer as v1 (retriever_utils.tokenize) and the same parameters, so Phase 3
compares like with like. The two stages are independent: each has its own version folder and
its own record in build.json, so building the parent BM25 never touches the child BM25 that
the v2 snapshot pinned (review of Stage B). Before a stage is recorded, every document is
checked against its chunk: exactly the same terms with the same counts (the check
`artifacts verify` makes too). Both files of a stage are written into this run's version
folder and switch together when build.json records it (review of Stage B: replaced one at a
time, an interrupted rebuild paired a new index with the old ID list).

A stage's inputs include the chunk file it reads, the tokenizer's source code (its SHA-256),
the rank_bm25 version and the parameters, so a change to any of them rebuilds that index.

v1's builder read data/chunks and wrote data/index, the frozen v1 BM25 files; it is in git
history (tag v1-baseline).
"""
import argparse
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
PARENT_STAGE = "bm25_parent"
FORMAT = 2  # 2: in a version folder
PARENT_FORMAT = 1
PARAMS = {"k1": 1.5, "b": 0.75, "epsilon": 0.25}  # rank_bm25's defaults, which v1 used
INDEX_NAME, IDS_NAME = "bm25_index.pkl", "bm25_chunk_ids.json"   # the same names in both stages


def tokenizer_identity() -> dict:
    return {"function": f"{tokenize.__module__}.{tokenize.__name__}",
            "source_sha256": sha256_bytes(inspect.getsource(tokenize).encode("utf-8"))}


def stage_inputs(kind: str = "child") -> dict:
    fmt = FORMAT if kind == "child" else PARENT_FORMAT
    return {"format": fmt, "reads": [corpus.CHUNK_FILES[kind]], "tokenizer": tokenizer_identity(),
            "rank_bm25": metadata.version("rank-bm25"), "params": PARAMS}


def term_mismatches(bm25, ids: list[str], chunks: list[dict], kind: str = "child") -> list[str]:
    """Problems between a BM25 index, its ID list and the chunks (empty when they agree)."""
    problems = []
    if ids != [c["chunk_id"] for c in chunks]:
        problems.append(f"the ID list isn't the {kind} chunk IDs in order")
    freqs = list(getattr(bm25, "doc_freqs", []))
    if bm25.corpus_size != len(chunks) or len(freqs) != len(chunks):
        problems.append(f"the index holds {bm25.corpus_size} documents for {len(chunks)} {kind} chunks")
        return problems
    bad = [c["chunk_id"] for c, f in zip(chunks, freqs) if Counter(tokenize(c["text"])) != f]
    if bad:
        problems.append(f"{len(bad)} documents don't have exactly their {kind}'s terms, e.g. {bad[:3]}")
    return problems


def _build(kind: str, stage: str, stage_dir, layout, checks) -> dict:
    with open_build(layout, **checks) as build:
        inputs = stage_inputs(kind)
        if build.completed(stage, inputs):
            print(f"{stage} already built for generation {build.generation} with these settings; nothing to do")
            return {}
        chunks = build.read_corpus(kind)
        ids = [c["chunk_id"] for c in chunks]
        if len(set(ids)) != len(ids):
            raise BuildRefused(f"the {kind} chunks have duplicate IDs")
        print(f"Building {stage} over {len(chunks)} {kind} chunks...")
        bm25 = BM25Okapi([tokenize(c["text"]) for c in chunks], **PARAMS)
        problems = term_mismatches(bm25, ids, chunks, kind)
        if problems:
            raise BuildRefused(f"the BM25 index doesn't match the {kind} chunks: " + "; ".join(problems))
        with build.new_version(stage, stage_dir) as folder:  # both files switch together
            index, id_list = folder / INDEX_NAME, folder / IDS_NAME
            with open(index, "wb") as f:
                pickle.dump(bm25, f)
            id_list.write_text(json.dumps(ids, ensure_ascii=False), encoding="utf-8")
            build.record(stage, inputs, folder, [index, id_list])
        empty = sum(1 for n in bm25.doc_len if n == 0)
        print(f"{stage} built: {len(ids)} documents ({empty} with no terms) -> {folder}")
        return {"documents": len(ids), "empty_documents": empty}


def build_bm25_index(layout=V2_INDEX, **checks) -> dict:
    """Build (or reuse) the child BM25 stage. Returns the document count; {} if it was already complete."""
    return _build("child", STAGE, layout.bm25_dir, layout, checks)


def build_parent_bm25_index(layout=V2_INDEX, **checks) -> dict:
    """Build (or reuse) the parent BM25 stage (plan 3.9). The child BM25 stage is left as it is."""
    if layout.bm25_parent_dir is None:
        raise BuildRefused(f"the {layout.name} index is frozen: it has no build folder")
    return _build("parent", PARENT_STAGE, layout.bm25_parent_dir, layout, checks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build the v2 child or parent BM25 index.")
    parser.add_argument("--parents", action="store_true", help="build the parent BM25 (plan 3.9)")
    args = parser.parse_args()
    raise SystemExit(main_for(build_parent_bm25_index if args.parents else build_bm25_index))
