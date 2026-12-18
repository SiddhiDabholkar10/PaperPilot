"""
Embeddings for the v2 index (plan item 2.1).

    python -m src.retrieval.embedder

Reads the published corpus through the build (src/retrieval/index_build.py) and writes,
inside the v2 build folder only:

    embeddings/shards/<kind>-<n>.npy, .json        the resume cache: 4,096 rows per shard
    embeddings/v-<id>/embeddings_<kind>.npy        float32, row i = chunk i of the chunk file
    embeddings/v-<id>/embeddings_<kind>_ids.json   the chunk IDs, in row order
    embeddings/v-<id>/embeddings_report.json       token counts, and every text over the limit

for <kind> = child and abstract. v-<id> is this run's version folder; build.json records
which version counts (index_build.Build.new_version), so a run that stops halfway leaves
the previous version in use.

v1's embedder rewrote one 1 GB JSON file every 10 batches and reused a vector whenever its
chunk ID was cached. v1 and v2 share 28,416 chunk IDs, most of them with different text, so
that cache would have kept v1 vectors under v2 IDs. It is in git history (tag v1-baseline).

A shard is reused only if ALL of these match: its rows (the chunk IDs), the SHA-256 of each
row's exact text, and the encoder identity (model and tokenizer revision, maximum length,
dimension, normalization, library versions; index_build.encoder_identity()). Anything else
is embedded again. A shard's vectors are written first and its sidecar (.json, holding the
vectors' SHA-256) last, so a shard interrupted halfway is never reused, and a finished shard
is never rewritten. The shards hold vectors only: every token count is counted again with
the pinned tokenizer on each run (review of Stage B: a count read back from a sidecar is
covered by no hash, and the database marks abstracts truncated from these counts).

The model is loaded at the pinned revision from the local Hugging Face cache only
(local_files_only), so this step makes no network request.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path

import numpy as np
from tqdm import tqdm

from src.config import (
    EMBED_BATCH_SIZE, EMBED_DIM, EMBED_MAX_SEQ_LENGTH, EMBED_MODEL, EMBED_MODEL_REVISION, V2_INDEX,
)
from src.fileutils import atomic_output, write_text_atomic
from src.ingestion import corpus
from src.retrieval.index_build import BuildRefused, encoder_identity, main_for, open_build, sha256_bytes

STAGE = "embeddings"
FORMAT = 2        # the stage's outputs (2: in a version folder)
SHARD_FORMAT = 1  # the shards (unchanged, so the cache stays valid)
KINDS = ("child", "abstract")
SHARD_ROWS = 4096
REPORT_NAME = "embeddings_report.json"
NORM_TOLERANCE = 1e-3  # a normalized vector's length is 1 within float32 rounding


def vectors_name(kind: str) -> str:
    return f"embeddings_{kind}.npy"


def ids_name(kind: str) -> str:
    return f"embeddings_{kind}_ids.json"


def text_fingerprint(text: str) -> str:
    """SHA-256 of the exact text the encoder is given (no normalization: every character counts)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def rows_fingerprint(ids: list[str], fingerprints: list[str]) -> str:
    """One SHA-256 for a whole chunk file as embedded: every row's ID and text fingerprint, in order."""
    return sha256_bytes(_canonical([[i, f] for i, f in zip(ids, fingerprints)]).encode("utf-8"))


# --- the encoder -------------------------------------------------------------------------------

class BGEEncoder:
    """
    The real encoder: BGE at the pinned revision, from the local cache only.

    An encoder has `identity` (a dict; any change re-embeds), `dim`, `max_tokens`,
    `run_info` (recorded, not compared), encode(texts) and count_tokens(texts).
    """

    def __init__(self, device: str | None = None, batch_size: int = EMBED_BATCH_SIZE):
        from sentence_transformers import SentenceTransformer

        from src.config import get_device

        self.identity = encoder_identity()
        self.device = device or get_device()
        self.batch_size = batch_size
        print(f"Loading {EMBED_MODEL} at revision {EMBED_MODEL_REVISION[:8]} on {self.device} (local files only)...")
        self.model = SentenceTransformer(EMBED_MODEL, device=self.device, revision=EMBED_MODEL_REVISION,
                                         local_files_only=True)
        self.model.max_seq_length = EMBED_MAX_SEQ_LENGTH
        self.dim = self.model.get_sentence_embedding_dimension()
        if self.dim != EMBED_DIM:
            raise BuildRefused(f"{EMBED_MODEL} gives {self.dim}-dimensional vectors, not {EMBED_DIM}")
        self.max_tokens = EMBED_MAX_SEQ_LENGTH
        self.run_info = {"device": self.device, "batch_size": batch_size}

    def encode(self, texts: list[str]) -> np.ndarray:
        return self.model.encode(texts, batch_size=self.batch_size, normalize_embeddings=True,
                                 convert_to_numpy=True, show_progress_bar=False)

    def count_tokens(self, texts: list[str]) -> list[int]:
        """Tokens per text before truncation, special tokens included, as sentence-transformers
        tokenizes it (it strips each text first). More than max_tokens means the end is cut off."""
        encoded = self.model.tokenizer([t.strip() for t in texts], add_special_tokens=True, truncation=False,
                                       return_attention_mask=False, return_token_type_ids=False, verbose=False)
        return [len(ids) for ids in encoded["input_ids"]]


# --- shards ------------------------------------------------------------------------------------

def shard_paths(shard_dir, kind: str, number: int):
    stem = f"{kind}-{number:05d}"
    return shard_dir / f"{stem}.npy", shard_dir / f"{stem}.json"


def _npy_bytes(array: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    np.save(buffer, array, allow_pickle=False)
    return buffer.getvalue()


def load_shard(npy, sidecar, expected: dict, dim: int):
    """The shard's vectors if it is complete and was made from exactly `expected`; else None."""
    if not (npy.is_file() and sidecar.is_file()):
        return None
    try:
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if any(_canonical(meta.get(key)) != _canonical(value) for key, value in expected.items()):
        return None
    raw = npy.read_bytes()
    if sha256_bytes(raw) != meta.get("npy_sha256"):
        return None  # the vectors aren't the ones the sidecar was written for (e.g. interrupted)
    vectors = np.load(io.BytesIO(raw), allow_pickle=False)
    rows = len(expected["ids"])
    if vectors.dtype != np.float32 or vectors.shape != (rows, dim):
        return None
    return vectors


def encode_block(encoder, texts: list[str]) -> np.ndarray:
    """Encode texts, refusing anything that isn't one finite, unit-length float32 row per text."""
    vectors = np.asarray(encoder.encode(texts))
    if vectors.shape != (len(texts), encoder.dim):
        raise BuildRefused(f"the encoder returned shape {vectors.shape} for {len(texts)} texts "
                           f"(expected {(len(texts), encoder.dim)})")
    vectors = vectors.astype(np.float32, copy=False)
    if not np.isfinite(vectors).all():
        raise BuildRefused("the encoder returned a vector that isn't finite")
    norms = np.linalg.norm(vectors, axis=1)
    if len(norms) and np.abs(norms - 1).max() > NORM_TOLERANCE:
        raise BuildRefused(f"the encoder returned vectors that aren't normalized (lengths "
                           f"{norms.min():.4f} to {norms.max():.4f})")
    return vectors


def embed_rows(kind: str, chunks: list[dict], encoder, shard_dir, shard_rows: int = SHARD_ROWS,
               progress: bool = True):
    """
    Every chunk's vector, in chunk order, reusing each shard that matches (see the module doc),
    and every chunk's token count, always counted again. `shard_dir` must exist (the stage
    makes it with Build.make_dir, which checks where it leads). Returns (vectors, token
    counts, fingerprints, stats).
    """
    ids = [c["chunk_id"] for c in chunks]
    if len(set(ids)) != len(ids):
        raise BuildRefused(f"the {kind} chunks have duplicate IDs")
    texts = [c["text"] for c in chunks]
    fingerprints = [text_fingerprint(t) for t in texts]
    vectors = np.empty((len(chunks), encoder.dim), dtype=np.float32)
    tokens: list[int] = [0] * len(chunks)
    stats = {"shards": 0, "reused": 0, "embedded": 0}
    if not shard_dir.is_dir():
        raise BuildRefused(f"the shard folder {shard_dir} doesn't exist")
    starts = range(0, len(chunks), shard_rows)
    for number, start in enumerate(tqdm(starts, desc=f"{kind} shards", disable=not progress)):
        stop = min(start + shard_rows, len(chunks))
        npy, sidecar = shard_paths(shard_dir, kind, number)
        expected = {"format": SHARD_FORMAT, "kind": kind, "start": start, "ids": ids[start:stop],
                    "fingerprints": fingerprints[start:stop], "encoder": encoder.identity}
        block = load_shard(npy, sidecar, expected, encoder.dim)
        if block is None:
            block = encode_block(encoder, texts[start:stop])
            raw = _npy_bytes(block)
            with atomic_output(npy) as tmp:           # 1. the vectors
                tmp.write_bytes(raw)
            write_text_atomic(sidecar, json.dumps({  # 2. the sidecar: from now on the shard is finished
                **expected, "npy_sha256": sha256_bytes(raw), "rows": stop - start,
                "dim": encoder.dim, "dtype": "float32", "run": getattr(encoder, "run_info", {})}))
            stats["embedded"] += 1
        else:
            stats["reused"] += 1
        block_tokens = [int(n) for n in encoder.count_tokens(texts[start:stop])]
        if len(block_tokens) != stop - start:
            raise BuildRefused(f"the tokenizer returned {len(block_tokens)} counts for {stop - start} texts")
        vectors[start:stop] = block
        tokens[start:stop] = block_tokens
        stats["shards"] += 1
    return vectors, tokens, fingerprints, stats


# --- the stage ---------------------------------------------------------------------------------

def stage_inputs(identity: dict) -> dict:
    return {"format": FORMAT, "encoder": identity, "reads": [corpus.CHUNK_FILES[k] for k in KINDS]}


def run_embedding(layout=V2_INDEX, encoder=None, shard_rows: int = SHARD_ROWS, progress: bool = True,
                  **checks) -> dict:
    """Build (or reuse) the embeddings stage. Returns per-kind stats; {} if it was already complete."""
    with open_build(layout, **checks) as build:
        inputs = stage_inputs(encoder.identity if encoder else encoder_identity())
        if build.completed(STAGE, inputs):
            print(f"Embeddings already built for generation {build.generation} with this encoder; nothing to do")
            return {}
        encoder = encoder or BGEEncoder()  # loaded only when something needs embedding
        shard_dir = build.make_dir(Path(layout.embeddings_dir) / "shards")  # checked level by level
        report = {"format": FORMAT, "generation": build.generation, "encoder": encoder.identity,
                  "max_tokens": encoder.max_tokens, "kinds": {}}
        outputs, summary = [], {}
        with build.new_version(STAGE, layout.embeddings_dir) as folder:
            for kind in KINDS:
                chunks = build.read_corpus(kind)
                vectors, tokens, fingerprints, stats = embed_rows(kind, chunks, encoder, shard_dir,
                                                                  shard_rows, progress)
                ids = [c["chunk_id"] for c in chunks]
                with open(folder / vectors_name(kind), "wb") as f:
                    np.save(f, vectors, allow_pickle=False)
                (folder / ids_name(kind)).write_text(json.dumps(ids, ensure_ascii=False), encoding="utf-8")
                over = [{"chunk_id": c["chunk_id"], "tokens": n, "chars": len(c["text"])}
                        for c, n in zip(chunks, tokens) if n > encoder.max_tokens]
                report["kinds"][kind] = {"rows": len(chunks), "dim": encoder.dim, "dtype": "float32",
                                         "rows_sha256": rows_fingerprint(ids, fingerprints),
                                         "max_tokens_seen": max(tokens, default=0), "over_limit": over,
                                         "tokens": tokens}
                outputs += [folder / vectors_name(kind), folder / ids_name(kind)]
                summary[kind] = {**stats, "rows": len(chunks), "over_limit": len(over)}
                print(f"  {kind}: {len(chunks)} rows; shards reused {stats['reused']}, embedded "
                      f"{stats['embedded']}; {len(over)} over {encoder.max_tokens} tokens")
            (folder / REPORT_NAME).write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            outputs.append(folder / REPORT_NAME)
            build.record(STAGE, inputs, folder, outputs)
        print(f"Embeddings recorded in {layout.build_manifest} ({folder.name})")
        return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Embed the published v2 corpus (plan 2.1)")
    parser.add_argument("--shard-rows", type=int, default=SHARD_ROWS)
    args = parser.parse_args(argv)
    if args.shard_rows < 1:
        parser.error("--shard-rows must be at least 1")
    return main_for(run_embedding, shard_rows=args.shard_rows)


if __name__ == "__main__":
    raise SystemExit(main())
