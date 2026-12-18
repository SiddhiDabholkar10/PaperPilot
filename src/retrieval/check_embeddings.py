"""
Checks for the v2 embeddings (plan item 2.1). Read-only: it writes nothing, not even the
build lock (it opens the build with read_only=True and checks the version build.json records).

    python -m src.retrieval.check_embeddings [--sample 64] [--seed 0]

1. The embeddings stage is recorded in build.json for the published corpus, and its files
   still match their recorded SHA-256.
2. Per kind (child, abstract): the ID list equals the chunk file's IDs, in order; the
   vectors are float32, one row per chunk, of the expected dimension, finite and unit length.
3. A random sample of rows is embedded again with the pinned encoder and compared with
   the stored vectors: bit-identical on the machine that built them (measured), and at
   least COSINE_MIN on any machine (decision D3). --sample 0 skips this (no model load).
4. Every row's token count in the report is counted again with the pinned tokenizer
   (review of Stage B: the database marks abstracts truncated from these counts).
   --sample 0 skips this too.
5. It lists the texts over the encoder's token limit (BGE cuts them off at 512 tokens).

v1's script read the 1 GB JSON embeddings and ran as soon as it was imported; it is in git
history (tag v1-baseline).
"""
import argparse
import json
import random

import numpy as np

from src.config import EMBED_DIM, V2_INDEX
from src.retrieval import embedder
from src.retrieval.index_build import encoder_identity, main_for, open_build

COSINE_MIN = 0.9999


class _Report:
    def __init__(self):
        self.ok = True

    def check(self, passed: bool, msg: str) -> bool:
        self.ok = self.ok and bool(passed)
        print(f"  [{'OK' if passed else 'FAIL'}] {msg}")
        return bool(passed)


def check_embeddings(layout=V2_INDEX, encoder=None, sample: int = 64, seed: int = 0, **checks) -> bool:
    """True only if every check passes. Raises BuildRefused if there is no build to check."""
    rep = _Report()
    with open_build(layout, read_only=True, **checks) as build:
        outputs = build.require(embedder.STAGE)
        rep.check(True, f"the embeddings stage is recorded for generation {build.generation} "
                        f"({build.stage_file(embedder.STAGE, embedder.REPORT_NAME).parent.name}), "
                        f"and its {len(outputs)} files match their SHA-256")
        report = json.loads(build.read_output(embedder.STAGE, embedder.REPORT_NAME))
        if report["encoder"] != encoder_identity():
            print("  [NOTE] the installed encoder differs from the one that built these embeddings; "
                  "the sample uses the cosine tolerance")
        dim = report["encoder"]["dim"]
        rep.check(dim == (encoder.dim if encoder else EMBED_DIM), f"the vectors have {dim} dimensions")
        stored = {}
        for kind in embedder.KINDS:
            chunks = build.read_corpus(kind)
            ids = json.loads(build.read_output(embedder.STAGE, embedder.ids_name(kind)))
            vectors = np.load(build.stage_file(embedder.STAGE, embedder.vectors_name(kind)), mmap_mode="r",
                              allow_pickle=False)
            rep.check(ids == [c["chunk_id"] for c in chunks],
                      f"{kind}: the ID list equals the chunk file's {len(chunks)} IDs, in order")
            rep.check(vectors.dtype == np.float32 and vectors.shape == (len(chunks), dim),
                      f"{kind}: vectors are float32 with shape {vectors.shape} (expected {(len(chunks), dim)})")
            if vectors.shape[0]:
                array = np.asarray(vectors)
                norms = np.linalg.norm(array, axis=1)
                rep.check(bool(np.isfinite(array).all()) and float(np.abs(norms - 1).max()) <= embedder.NORM_TOLERANCE,
                          f"{kind}: every vector is finite with length 1 (lengths {norms.min():.6f} to {norms.max():.6f})")
            over = report["kinds"][kind]["over_limit"]
            print(f"  [INFO] {kind}: {len(over)} texts over {report['max_tokens']} tokens "
                  f"(the longest: {report['kinds'][kind]['max_tokens_seen']} tokens)")
            for item in sorted(over, key=lambda o: -o["tokens"])[:20]:
                print(f"           {item['chunk_id']}: {item['tokens']} tokens, {item['chars']} chars")
            stored[kind] = (chunks, vectors)

        if sample > 0:
            encoder = encoder or embedder.BGEEncoder()
            rng = random.Random(seed)
            for kind, (chunks, vectors) in stored.items():
                counted = [int(n) for n in encoder.count_tokens([c["text"] for c in chunks])]
                wrong = [c["chunk_id"] for c, a, b in zip(chunks, counted, report["kinds"][kind]["tokens"]) if a != b]
                rep.check(len(report["kinds"][kind]["tokens"]) == len(chunks) and not wrong,
                          f"{kind}: every row's token count equals the tokenizer's "
                          f"({len(wrong)} differ{', e.g. ' + ', '.join(wrong[:3]) if wrong else ''})")
                rows = sorted(rng.sample(range(len(chunks)), min(sample, len(chunks))))
                if not rows:
                    continue
                fresh = embedder.encode_block(encoder, [chunks[r]["text"] for r in rows])
                old = np.asarray(vectors[rows])
                cosines = np.sum(fresh * old, axis=1)
                identical = sum(bool(np.array_equal(a, b)) for a, b in zip(fresh, old))
                rep.check(float(cosines.min()) >= COSINE_MIN,
                          f"{kind}: {len(rows)} sampled rows embedded again: {identical} bit-identical, "
                          f"lowest cosine {cosines.min():.7f} (needs >= {COSINE_MIN})")
    print("CHECK:", "PASS" if rep.ok else "FAIL")
    return rep.ok


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check the v2 embeddings (plan 2.1); writes nothing")
    parser.add_argument("--sample", type=int, default=64, help="rows per kind to embed again (0: none)")
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    result = {}
    code = main_for(lambda **kw: result.setdefault("ok", check_embeddings(**kw)), sample=args.sample, seed=args.seed)
    return code or (0 if result.get("ok") else 1)


if __name__ == "__main__":
    raise SystemExit(main())
