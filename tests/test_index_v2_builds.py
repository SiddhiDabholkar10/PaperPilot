"""
The local v2 builds (plan 2.1, 2.3, 2.4; Phase 2 Stage B): embeddings, the SQLite database
and BM25. Offline, in temp folders: a tiny corpus is published with the fakes of
tests/pipeline_fixtures.py, the encoder is a fake (deterministic, no GPU, no model), and the
"v1" outputs are temp stand-ins.
"""
import hashlib
import json
import os
import pickle
import sqlite3
from collections import Counter
from types import SimpleNamespace

import numpy as np
import pytest

from src.config import IndexLayout
from src.ingestion import corpus
from src.retrieval import bm25_index, check_embeddings, database, embedder, index_build
from src.retrieval.index_build import BuildRefused, open_build
from src.retrieval.retriever_utils import tokenize
from tests.pipeline_fixtures import FakeServices, make_paths, record, write_metadata, write_v1
from tests.test_index_build import publish, tree

IDS = ["2401.00001", "2401.00002", "2401.00003"]


class FakeEncoder:
    """Deterministic unit vectors from each text's SHA-256; tokens = characters + 2. Records its calls."""

    def __init__(self, revision="fake-1", dim=8, max_tokens=300, libraries=None):
        self.dim, self.max_tokens = dim, max_tokens
        self.identity = {"model": "fake", "revision": revision, "tokenizer_revision": revision,
                         "max_seq_length": max_tokens, "dim": dim, "normalize": True,
                         "libraries": libraries or {"fake-lib": "1.0"}}
        self.run_info = {"device": "test"}
        self.calls = []

    @staticmethod
    def vector(text, dim=8):
        raw = np.frombuffer(hashlib.sha256(text.encode("utf-8")).digest()[:dim * 4], dtype=np.uint32)
        v = raw.astype(np.float64) / 2**32 - 0.5
        return (v / np.linalg.norm(v)).astype(np.float32)

    def encode(self, texts):
        self.calls.append(list(texts))
        return np.stack([self.vector(t, self.dim) for t in texts]) if texts else np.empty((0, self.dim), np.float32)

    def count_tokens(self, texts):
        return [len(t) + 2 for t in texts]

    @property
    def encoded(self):
        return sum(len(c) for c in self.calls)


def enriched_records():
    """The papers with chunks, one paper without any, a versioned ID (joined by clean ID) and a large count."""
    return [{**record(IDS[0]), "citation_count": 228510, "influential_citation_count": 12345, "s2_tldr": "tldr 1"},
            {**record(IDS[1] + "v3"), "citation_count": 7, "influential_citation_count": 1},
            {**record(IDS[2]), "citation_count": None},
            {**record("2401.09999"), "citation_count": 3}]


@pytest.fixture
def world(tmp_path, monkeypatch):
    FakeServices(monkeypatch)
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(i) for i in IDS])
    write_v1(paths, IDS)
    generation = publish(paths)

    v1_index, v1_embeddings, v1_db = tmp_path / "v1_index", tmp_path / "v1_embeddings", tmp_path / "v1.db"
    v1_index.mkdir()
    (v1_index / "bm25_index.pkl").write_bytes(b"v1 bm25")
    v1_embeddings.mkdir()
    (v1_embeddings / "embeddings_child.json").write_text("{}", encoding="utf-8")
    v1_db.write_bytes(b"v1 database")
    enriched = tmp_path / "raw" / "papers_enriched.json"
    enriched.parent.mkdir()
    enriched.write_text(json.dumps(enriched_records()), encoding="utf-8")

    root = tmp_path / "index_v2"
    layout = IndexLayout("v2", "test-v2", root, root / "database" / "paperpilot_v2.db", root / "bm25",
                         root / "embeddings")
    checks = {"corpus_dir": paths.corpus_dir, "v1_dir": paths.v1_chunks_dir,
              "protected_paths": (paths.v1_chunks_dir, v1_index, v1_embeddings, v1_db, paths.corpus_dir,
                                  paths.staging_dir, enriched.parent),
              "protected_indexes": ("paperpilot",)}
    gen_dir = paths.corpus_dir / generation
    chunks = {kind: json.loads((gen_dir / corpus.CHUNK_FILES[kind]).read_text(encoding="utf-8"))
              for kind in ("child", "parent", "abstract")}
    assert len(chunks["child"]) >= 6 and len(chunks["abstract"]) == 3  # enough rows for several shards
    return SimpleNamespace(tmp=tmp_path, paths=paths, generation=generation, layout=layout, checks=checks,
                           enriched=enriched, chunks=chunks)


def embed(world, encoder=None, shard_rows=2):
    encoder = encoder or FakeEncoder()
    stats = embedder.run_embedding(world.layout, encoder=encoder, shard_rows=shard_rows, progress=False,
                                   **world.checks)
    return encoder, stats


def build_db(world):
    return database.build_database(world.layout, enriched_file=world.enriched, **world.checks)


def manifest(world):
    return json.loads(world.layout.build_manifest.read_text(encoding="utf-8"))


def committed(world, stage, name):
    """The recorded (hash-checked) version of one of a stage's files, as the retriever opens it."""
    return index_build.committed_file(world.layout, manifest(world), stage, name)


def versions(folder):
    """The version folders in a stage's folder."""
    return sorted(p.name for p in folder.glob(index_build.VERSION_PREFIX + "*")) if folder.exists() else []


def db_file(world):
    return committed(world, database.STAGE, world.layout.db_path.name)


def no_database(world):
    return database.STAGE not in manifest(world)["stages"] and versions(world.layout.db_path.parent) == []


def shard_files(world):
    folder = world.layout.embeddings_dir / "shards"
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(folder.iterdir())}


# --- 2.1 embeddings --------------------------------------------------------------------------------

def test_embeddings_follow_the_chunk_files_row_by_row(world):
    encoder, stats = embed(world)
    for kind in embedder.KINDS:
        chunks = world.chunks[kind]
        vectors = np.load(committed(world, "embeddings", embedder.vectors_name(kind)))
        ids = json.loads(committed(world, "embeddings", embedder.ids_name(kind)).read_text(encoding="utf-8"))
        assert ids == [c["chunk_id"] for c in chunks]
        assert vectors.dtype == np.float32 and vectors.shape == (len(chunks), encoder.dim)
        assert np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-6)
        for row, chunk in enumerate(chunks):  # row i is the vector of chunk i's exact text
            assert np.array_equal(vectors[row], FakeEncoder.vector(chunk["text"]))
    assert stats["child"]["shards"] == stats["child"]["embedded"] == -(-len(world.chunks["child"]) // 2)
    stage = manifest(world)["stages"]["embeddings"]
    assert stage["inputs"]["encoder"] == encoder.identity
    folder = stage["folder"]  # one version folder holds every output
    assert folder.startswith("embeddings/v-") and versions(world.layout.embeddings_dir) == [folder.split("/")[1]]
    assert set(stage["outputs"]) == {f"{folder}/{n}" for k in embedder.KINDS
                                     for n in (embedder.vectors_name(k), embedder.ids_name(k))} | {
        f"{folder}/embeddings_report.json"}


def test_the_layouts_embeddings_folder_is_used_throughout(world):
    import dataclasses
    world.layout = dataclasses.replace(world.layout, embeddings_dir=world.layout.root / "vectors")
    embed(world)
    assert committed(world, "embeddings", embedder.vectors_name("child")).parent.parent == world.layout.root / "vectors"
    assert not (world.layout.root / "embeddings").exists()
    assert build_db(world)["abstract_chunks"] == 3
    assert check_embeddings.check_embeddings(world.layout, encoder=FakeEncoder(), sample=2, **world.checks)


def test_a_full_build_writes_only_inside_the_build_folder(world):
    before = tree(world.tmp)
    embed(world)
    build_db(world)
    bm25_index.build_bm25_index(world.layout, **world.checks)
    after = tree(world.tmp)
    assert {path: after[path] for path in before} == before  # the corpus, the v1 stand-ins, the enriched file
    assert all(path.startswith("index_v2") for path in after if path not in before)
    assert not [p for p in after if p.endswith(".partial")]


def test_the_report_lists_the_texts_over_the_token_limit(world):
    longest = max(len(c["text"]) for c in world.chunks["child"])
    encoder = FakeEncoder(max_tokens=longest)  # fake tokens = chars + 2, so the longest children are over
    embed(world, encoder)
    report = json.loads(committed(world, "embeddings", embedder.REPORT_NAME).read_text(encoding="utf-8"))
    over = {o["chunk_id"] for o in report["kinds"]["child"]["over_limit"]}
    assert over == {c["chunk_id"] for c in world.chunks["child"] if len(c["text"]) + 2 > longest}
    assert over and report["kinds"]["child"]["tokens"] == [len(c["text"]) + 2 for c in world.chunks["child"]]
    assert report["kinds"]["abstract"]["over_limit"] == []


def test_a_completed_stage_is_not_embedded_again_and_loads_no_model(world, monkeypatch):
    encoder, _ = embed(world)
    saved = tree(world.layout.root)

    def no_model(*a, **k):
        raise AssertionError("the model was loaded")
    monkeypatch.setattr(embedder, "BGEEncoder", no_model)
    monkeypatch.setattr(embedder, "encoder_identity", lambda: encoder.identity)
    assert embedder.run_embedding(world.layout, shard_rows=2, progress=False, **world.checks) == {}
    assert tree(world.layout.root) == saved


def test_a_resumed_run_embeds_only_the_missing_shards(world):
    class Interrupted(Exception):
        pass

    class FailsOnThirdShard(FakeEncoder):
        def encode(self, texts):
            if len(self.calls) == 2:
                raise Interrupted
            return super().encode(texts)

    with pytest.raises(Interrupted):
        embed(world, FailsOnThirdShard())
    finished = shard_files(world)
    assert len(finished) == 4  # two shards, each .npy + .json
    assert "embeddings" not in manifest(world)["stages"]

    encoder, stats = embed(world)
    rows = len(world.chunks["child"])
    assert encoder.encoded == rows - 4 + len(world.chunks["abstract"])  # the first 2 shards (4 rows) reused
    assert stats["child"]["reused"] == 2
    after = shard_files(world)
    assert {name: after[name] for name in finished} == finished  # byte-identical and never rewritten


@pytest.mark.parametrize("damage", ["vectors without a sidecar", "vectors changed after the sidecar",
                                    "sidecar unreadable"])
def test_an_interrupted_or_damaged_shard_is_not_reused(world, damage):
    embed(world)
    npy, sidecar = embedder.shard_paths(world.layout.embeddings_dir / "shards", "child", 1)
    if damage == "vectors without a sidecar":  # interrupted between the two writes
        sidecar.unlink()
    elif damage == "vectors changed after the sidecar":
        npy.write_bytes(npy.read_bytes()[:-4] + b"\x00\x00\x80\x3f")
    else:
        sidecar.write_text("{", encoding="utf-8")
    committed(world, "embeddings", embedder.REPORT_NAME).unlink()  # so the stage isn't complete

    encoder, stats = embed(world)
    assert stats["child"]["embedded"] == 1 and encoder.calls[0] == [c["text"] for c in world.chunks["child"][2:4]]
    vectors = np.load(committed(world, "embeddings", embedder.vectors_name("child")))
    assert np.array_equal(vectors[2], FakeEncoder.vector(world.chunks["child"][2]["text"]))


def test_a_changed_text_under_an_existing_id_is_embedded_again(world, tmp_path):
    chunks = [dict(c) for c in world.chunks["child"]]
    shards = tmp_path / "shards"
    shards.mkdir()  # the stage makes it with Build.make_dir
    first = FakeEncoder()
    embedder.embed_rows("child", chunks, first, shards, shard_rows=2, progress=False)
    untouched = {p.name: p.read_bytes() for p in shards.iterdir() if not p.name.startswith("child-00001")}

    chunks[3]["text"] = chunks[3]["text"] + " (corrected)"  # same chunk ID, different text
    second = FakeEncoder()
    vectors, _, _, stats = embedder.embed_rows("child", chunks, second, shards, shard_rows=2, progress=False)
    assert second.calls == [[chunks[2]["text"], chunks[3]["text"]]]  # only the shard holding it
    assert np.array_equal(vectors[3], FakeEncoder.vector(chunks[3]["text"]))
    assert {name: (shards / name).read_bytes() for name in untouched} == untouched


@pytest.mark.parametrize("change", [{"revision": "fake-2"}, {"libraries": {"fake-lib": "1.1"}}],
                         ids=["model revision", "library version"])
def test_another_encoder_embeds_identical_text_again(world, change):
    first, _ = embed(world)
    second, stats = embed(world, FakeEncoder(**change))
    assert second.encoded == first.encoded  # every row again
    assert stats["child"]["reused"] == 0
    assert manifest(world)["stages"]["embeddings"]["inputs"]["encoder"] == second.identity


@pytest.mark.parametrize("bad", ["not normalized", "wrong dimension", "not finite"])
def test_an_encoder_that_returns_bad_vectors_is_refused(world, bad):
    class Bad(FakeEncoder):
        def encode(self, texts):
            v = super().encode(texts)
            if bad == "not normalized":
                return v * 2
            if bad == "wrong dimension":
                return v[:, :4]
            v = v.astype(np.float64)
            v[0, 0] = np.nan
            return v
    with pytest.raises(BuildRefused, match="normalized|shape|finite"):
        embed(world, Bad())
    assert not list((world.layout.embeddings_dir / "shards").glob("*.npy"))
    assert versions(world.layout.embeddings_dir) == [] and "embeddings" not in manifest(world)["stages"]


def test_float64_vectors_are_stored_as_float32(world):
    class Float64(FakeEncoder):
        def encode(self, texts):
            return super().encode(texts).astype(np.float64)
    embed(world, Float64())
    assert np.load(committed(world, "embeddings", embedder.vectors_name("child"))).dtype == np.float32


def test_the_embeddings_check_passes_and_writes_nothing(world, capsys):
    encoder, _ = embed(world)
    before = tree(world.tmp)
    assert check_embeddings.check_embeddings(world.layout, encoder=FakeEncoder(), sample=5, **world.checks)
    assert "5 bit-identical" in capsys.readouterr().out
    assert tree(world.tmp) == before


def test_the_embeddings_check_fails_when_a_fresh_embedding_differs(world):
    embed(world)

    class Drifted(FakeEncoder):
        def encode(self, texts):
            return np.stack([self.vector(t + " drift") for t in texts])
    assert not check_embeddings.check_embeddings(world.layout, encoder=Drifted(), sample=3, **world.checks)


def test_the_embeddings_check_refuses_when_nothing_was_built_and_creates_nothing(world):
    before = tree(world.tmp)
    with pytest.raises(BuildRefused, match="nothing has been built"):
        check_embeddings.check_embeddings(world.layout, encoder=FakeEncoder(), sample=1, **world.checks)
    assert tree(world.tmp) == before and not world.layout.root.exists()


def test_the_embeddings_check_refuses_changed_files(world):
    embed(world)
    path = committed(world, "embeddings", embedder.ids_name("child"))
    ids = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(ids[::-1]), encoding="utf-8")  # rows reordered
    with pytest.raises(BuildRefused, match="changed since it was recorded"):
        check_embeddings.check_embeddings(world.layout, encoder=FakeEncoder(), sample=0, **world.checks)


# --- 2.3 the database ------------------------------------------------------------------------------

def query(world, sql, *args):
    conn = sqlite3.connect(db_file(world))
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def test_the_database_needs_the_embeddings_stage_first(world):
    with pytest.raises(BuildRefused, match="'embeddings' hasn't completed"):
        build_db(world)
    assert no_database(world)


def test_the_database_rows_match_the_chunk_files(world):
    embed(world)
    counts = build_db(world)
    c = world.chunks
    assert counts == {"papers": 3, "parent_chunks": len(c["parent"]), "child_chunks": len(c["child"]),
                      "abstract_chunks": 3, "truncated_abstracts": 0}
    assert [r[0] for r in query(world, "SELECT chunk_id FROM child_chunks ORDER BY row_index")] == [
        x["chunk_id"] for x in c["child"]]
    assert [r[0] for r in query(world, "SELECT chunk_id FROM parent_chunks ORDER BY rowid")] == [
        x["chunk_id"] for x in c["parent"]]
    assert query(world, "SELECT chunk_id, text, abstract_source FROM abstract_chunks ORDER BY row_index") == [
        (x["chunk_id"], x["text"], x["abstract_source"]) for x in c["abstract"]]
    texts = dict(query(world, "SELECT chunk_id, text FROM child_chunks"))
    assert texts == {x["chunk_id"]: x["text"] for x in c["child"]}
    # only the papers that have chunks (decision D2); the enriched-only paper is left out
    assert sorted(r[0] for r in query(world, "SELECT arxiv_id FROM papers")) == IDS


def test_every_child_has_its_parent(world):
    embed(world)
    build_db(world)
    orphans = query(world, "SELECT c.chunk_id FROM child_chunks c LEFT JOIN parent_chunks p "
                           "ON p.chunk_id = c.parent_chunk_id WHERE p.chunk_id IS NULL")
    assert orphans == [] and query(world, "PRAGMA foreign_key_check") == []


def test_an_orphan_child_is_refused(world, monkeypatch):
    embed(world)  # the corpus can't be edited (its hashes are checked), so the parents read are cut
    original = index_build.Build.read_corpus

    def without_first_parent(self, kind):
        rows = original(self, kind)
        return rows[1:] if kind == "parent" else rows
    monkeypatch.setattr(index_build.Build, "read_corpus", without_first_parent)
    with pytest.raises(BuildRefused, match="FOREIGN KEY"):
        build_db(world)
    assert no_database(world)


def test_large_counts_are_not_truncated_and_years_parse(world):
    embed(world)
    build_db(world)
    rows = {r[0]: r[1:] for r in query(world, "SELECT arxiv_id, citation_count, influential_citation_count, year "
                                              "FROM papers")}
    assert rows[IDS[0]] == (228510, 12345, 2024)   # v1's safe_int() gave 2285 and 1234
    assert rows[IDS[1]] == (7, 1, 2024)            # joined by clean ID from "2401.00002v3"
    assert rows[IDS[2]][0] == 0                     # missing count: 0, as in v1
    assert {r[0] for r in query(world, "SELECT DISTINCT year FROM child_chunks")} == {2024}


@pytest.mark.parametrize("value, expected", [(228510, 228510), ("228510", 228510), (12.0, 12), (None, 0), ("", 0)])
def test_parse_count_keeps_every_digit(value, expected):
    assert database.parse_count(value) == expected


@pytest.mark.parametrize("value", ["12k", -1, 3.5, True, "1,234", [1]])
def test_parse_count_refuses_anything_that_is_not_a_count(value):
    with pytest.raises(ValueError):
        database.parse_count(value)


def test_parse_year():
    assert database.parse_year({"year": "2026"}) == 2026
    assert database.parse_year({"year": 2019}) == 2019
    assert database.parse_year({"year": None, "published": "2017-06-12 17:57:34+00:00"}) == 2017
    for bad in ({"year": "20x6"}, {"published": "June"}, {}):
        with pytest.raises(ValueError):
            database.parse_year(bad)


def test_a_rerun_updates_a_changed_citation_count(world):
    embed(world)
    build_db(world)
    first_hash = dict(query(world, "SELECT key, value FROM build_info"))["enriched_sha256"]
    assert build_db(world) == {}  # same inputs: nothing to do

    records = enriched_records()
    records[1]["citation_count"] = 8
    world.enriched.write_text(json.dumps(records), encoding="utf-8")
    assert build_db(world)["papers"] == 3
    assert query(world, "SELECT citation_count FROM papers WHERE arxiv_id = ?", IDS[1]) == [(8,)]
    info = dict(query(world, "SELECT key, value FROM build_info"))
    assert info["enriched_sha256"] == hashlib.sha256(world.enriched.read_bytes()).hexdigest() != first_hash
    assert info["generation"] == world.generation
    assert manifest(world)["stages"]["database"]["inputs"]["enriched_sha256"] == info["enriched_sha256"]


def test_an_interrupted_build_leaves_no_database(world, monkeypatch):
    embed(world)
    real_write = database._write

    def write_then_crash(path, *rows):
        real_write(path, *rows)  # the new database is complete...
        raise KeyboardInterrupt  # ...but the build stops before it is recorded
    monkeypatch.setattr(database, "_write", write_then_crash)
    with pytest.raises(KeyboardInterrupt):
        build_db(world)
    assert no_database(world)

    monkeypatch.setattr(database, "_write", real_write)
    build_db(world)
    db = db_file(world)
    saved = db.read_bytes()
    records = enriched_records()
    records[0]["citation_count"] = 1
    world.enriched.write_text(json.dumps(records), encoding="utf-8")
    monkeypatch.setattr(database, "_write", write_then_crash)
    with pytest.raises(KeyboardInterrupt):
        build_db(world)
    assert db_file(world) == db and db.read_bytes() == saved  # the previous database is still the recorded one
    assert versions(world.layout.db_path.parent) == [db.parent.name]


def test_a_paper_missing_from_the_enriched_file_is_refused(world):
    embed(world)
    world.enriched.write_text(json.dumps(enriched_records()[1:]), encoding="utf-8")
    with pytest.raises(BuildRefused, match="no record in the enriched file"):
        build_db(world)
    assert no_database(world)


@pytest.mark.parametrize("over", [True, False])
def test_abstract_token_counts_come_from_the_embeddings(world, over):
    # the fixture's abstracts share one text, so the limit puts all of them over it, or none
    length = len(world.chunks["abstract"][0]["text"])
    embed(world, FakeEncoder(max_tokens=length + (1 if over else 2)))  # fake tokens = chars + 2
    counts = build_db(world)
    rows = query(world, "SELECT chunk_id, token_count, truncated FROM abstract_chunks ORDER BY row_index")
    assert rows == [(c["chunk_id"], len(c["text"]) + 2, int(over)) for c in world.chunks["abstract"]]
    assert counts["truncated_abstracts"] == (3 if over else 0)


def test_abstracts_that_were_not_the_ones_embedded_are_refused(world):
    embed(world)
    report = json.loads(committed(world, "embeddings", embedder.REPORT_NAME).read_text(encoding="utf-8"))
    report["kinds"]["abstract"]["rows_sha256"] = "0" * 64
    pretend_recorded(world, report)  # so only the row check can catch it
    with pytest.raises(BuildRefused, match="aren't the ones the embeddings stage embedded"):
        build_db(world)


# --- 2.4 BM25 --------------------------------------------------------------------------------------

def test_bm25_document_i_has_exactly_the_terms_of_child_i(world):
    result = bm25_index.build_bm25_index(world.layout, **world.checks)
    children = world.chunks["child"]
    assert result["documents"] == len(children)
    ids = json.loads(committed(world, "bm25", world.layout.bm25_ids.name).read_text(encoding="utf-8"))
    with open(committed(world, "bm25", world.layout.bm25_index.name), "rb") as f:
        bm25 = pickle.load(f)
    assert ids == [c["chunk_id"] for c in children]
    assert [dict(f) for f in bm25.doc_freqs] == [dict(Counter(tokenize(c["text"]))) for c in children]
    assert (bm25.k1, bm25.b, bm25.epsilon) == (1.5, 0.75, 0.25)
    assert bm25_index.term_mismatches(bm25, ids, children) == []
    folder = manifest(world)["stages"]["bm25"]["folder"]
    assert set(manifest(world)["stages"]["bm25"]["outputs"]) == {f"{folder}/bm25_index.pkl",
                                                                 f"{folder}/bm25_chunk_ids.json"}


def test_the_bm25_check_catches_a_reordered_or_altered_index(world):
    bm25_index.build_bm25_index(world.layout, **world.checks)
    with open(committed(world, "bm25", world.layout.bm25_index.name), "rb") as f:
        bm25 = pickle.load(f)
    children = world.chunks["child"]
    ids = [c["chunk_id"] for c in children]
    assert bm25_index.term_mismatches(bm25, ids[::-1], children)          # the ID list reordered
    bm25.doc_freqs[0], bm25.doc_freqs[1] = bm25.doc_freqs[1], bm25.doc_freqs[0]
    assert "don't have exactly their child's terms" in bm25_index.term_mismatches(bm25, ids, children)[0]


def test_bm25_is_rebuilt_only_when_its_inputs_change(world, monkeypatch):
    bm25_index.build_bm25_index(world.layout, **world.checks)
    saved = tree(world.layout.root)
    assert bm25_index.build_bm25_index(world.layout, **world.checks) == {}
    assert tree(world.layout.root) == saved
    monkeypatch.setattr(bm25_index, "tokenizer_identity", lambda: {"function": "changed", "source_sha256": "x"})
    assert bm25_index.build_bm25_index(world.layout, **world.checks)["documents"] == len(world.chunks["child"])


def bm25_files(world):
    return tuple(committed(world, "bm25", path.name).read_bytes()
                 for path in (world.layout.bm25_index, world.layout.bm25_ids))


def test_an_interrupted_bm25_write_leaves_the_previous_files(world, monkeypatch):
    bm25_index.build_bm25_index(world.layout, **world.checks)
    saved, kept = bm25_files(world), versions(world.layout.bm25_dir)

    def crash(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(bm25_index, "tokenizer_identity", lambda: {"function": "changed", "source_sha256": "x"})
    monkeypatch.setattr(bm25_index.pickle, "dump", crash)
    with pytest.raises(KeyboardInterrupt):
        bm25_index.build_bm25_index(world.layout, **world.checks)
    assert bm25_files(world) == saved and versions(world.layout.bm25_dir) == kept


# --- the parent BM25 (plan 3.9) ----------------------------------------------------------------------

def parent_bm25(world):
    with open(committed(world, bm25_index.PARENT_STAGE, bm25_index.INDEX_NAME), "rb") as f:
        bm25 = pickle.load(f)
    ids = json.loads(committed(world, bm25_index.PARENT_STAGE, bm25_index.IDS_NAME).read_text(encoding="utf-8"))
    return bm25, ids


def test_parent_bm25_document_i_has_exactly_the_terms_of_parent_i(world):
    result = bm25_index.build_parent_bm25_index(world.layout, **world.checks)
    parents = world.chunks["parent"]
    assert result["documents"] == len(parents)
    bm25, ids = parent_bm25(world)
    assert ids == [p["chunk_id"] for p in parents]
    assert [dict(f) for f in bm25.doc_freqs] == [dict(Counter(tokenize(p["text"]))) for p in parents]
    assert (bm25.k1, bm25.b, bm25.epsilon) == (1.5, 0.75, 0.25)
    assert bm25_index.term_mismatches(bm25, ids, parents, "parent") == []
    record = manifest(world)["stages"][bm25_index.PARENT_STAGE]
    assert record["folder"].startswith("bm25_parent/v-")                 # its own folder, beside bm25/
    assert set(record["outputs"]) == {f"{record['folder']}/bm25_index.pkl", f"{record['folder']}/bm25_chunk_ids.json"}
    assert record["inputs"]["reads"] == ["chunks_parent.json"]


def test_building_the_parent_bm25_leaves_the_child_bm25_as_it_was(world):
    bm25_index.build_bm25_index(world.layout, **world.checks)
    child_record, child_bytes = manifest(world)["stages"]["bm25"], bm25_files(world)
    child_versions = versions(world.layout.bm25_dir)
    bm25_index.build_parent_bm25_index(world.layout, **world.checks)
    assert manifest(world)["stages"]["bm25"] == child_record
    assert bm25_files(world) == child_bytes and versions(world.layout.bm25_dir) == child_versions
    assert versions(world.layout.bm25_parent_dir) and bm25_index.PARENT_STAGE in manifest(world)["stages"]


def test_the_parent_bm25_check_catches_a_reordered_or_altered_index(world):
    bm25_index.build_parent_bm25_index(world.layout, **world.checks)
    bm25, ids = parent_bm25(world)
    parents = world.chunks["parent"]
    assert bm25_index.term_mismatches(bm25, ids[::-1], parents, "parent")
    bm25.doc_freqs[0] = {**bm25.doc_freqs[0], "unrelatedterm": 1}     # the fixture's parents share text
    assert "exactly their parent's terms" in bm25_index.term_mismatches(bm25, ids, parents, "parent")[0]


def test_the_parent_bm25_is_rebuilt_only_when_its_inputs_change(world, monkeypatch):
    bm25_index.build_parent_bm25_index(world.layout, **world.checks)
    assert bm25_index.build_parent_bm25_index(world.layout, **world.checks) == {}
    monkeypatch.setattr(bm25_index, "tokenizer_identity", lambda: {"function": "changed", "source_sha256": "x"})
    assert bm25_index.build_parent_bm25_index(world.layout, **world.checks)["documents"] == len(world.chunks["parent"])
    assert len(versions(world.layout.bm25_parent_dir)) == 1               # the old version was replaced


def test_an_interrupted_parent_bm25_write_leaves_the_previous_version(world, monkeypatch):
    bm25_index.build_parent_bm25_index(world.layout, **world.checks)
    record, kept = manifest(world)["stages"][bm25_index.PARENT_STAGE], versions(world.layout.bm25_parent_dir)

    def crash(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(bm25_index, "tokenizer_identity", lambda: {"function": "changed", "source_sha256": "x"})
    monkeypatch.setattr(bm25_index.pickle, "dump", crash)
    with pytest.raises(KeyboardInterrupt):
        bm25_index.build_parent_bm25_index(world.layout, **world.checks)
    assert manifest(world)["stages"][bm25_index.PARENT_STAGE] == record
    assert versions(world.layout.bm25_parent_dir) == kept


def test_the_parent_bm25_refuses_the_frozen_v1_layout():
    from src.config import V1_INDEX
    with pytest.raises(index_build.BuildRefused, match="frozen"):
        bm25_index.build_parent_bm25_index(V1_INDEX)


def test_the_retriever_reads_the_parent_bm25_only_when_asked(world, monkeypatch):
    from src.retrieval import retriever

    embed(world)
    build_db(world)
    bm25_index.build_bm25_index(world.layout, **world.checks)
    monkeypatch.setattr(retriever, "SentenceTransformer", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(retriever, "Pinecone", lambda api_key=None: SimpleNamespace(Index=lambda name: name))
    with pytest.raises(index_build.BuildRefused, match="bm25_parent"):   # not built yet: never another index
        retriever.HybridRetriever(world.layout, bm25_level="parent")
    bm25_index.build_parent_bm25_index(world.layout, **world.checks)
    parent = retriever.HybridRetriever(world.layout, bm25_level="parent")
    assert parent.bm25_chunk_ids == [p["chunk_id"] for p in world.chunks["parent"]]
    assert parent.bm25_path.parent.parent == world.layout.bm25_parent_dir
    child = retriever.HybridRetriever(world.layout)
    assert child.bm25_chunk_ids == [c["chunk_id"] for c in world.chunks["child"]]


# --- the retriever reads what was built --------------------------------------------------------------

def test_the_retriever_reads_the_v2_build(world, monkeypatch):
    from src.retrieval import retriever

    embed(world)
    build_db(world)
    bm25_index.build_bm25_index(world.layout, **world.checks)
    monkeypatch.setattr(retriever, "SentenceTransformer", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(retriever, "Pinecone", lambda api_key=None: SimpleNamespace(Index=lambda name: name))
    r = retriever.HybridRetriever(world.layout)

    # The fixture's papers share their text, so every BM25 weight is 0 here: check the loaded
    # index itself rather than a ranking.
    assert r.bm25_chunk_ids == [c["chunk_id"] for c in world.chunks["child"]]
    assert len(r.bm25.get_scores(tokenize("integrable lattice equations"))) == len(world.chunks["child"])
    child = world.chunks["child"][-1]
    conn = r._get_db()
    try:
        parent = r._fetch_parent_chunk(conn, child["parent_chunk_id"])
        assert child["text"] in parent["text"]
        assert r._fetch_paper_metadata(conn, IDS[0])["citation_count"] == 228510
        assert r._fetch_child_chunk_from_db(conn, child["chunk_id"])["parent_chunk_id"] == child["parent_chunk_id"]
    finally:
        conn.close()


# --- review of Stage B -------------------------------------------------------------------------------

def pretend_recorded(world, report):
    """Rewrite the recorded embeddings report and its hash in build.json, so only a deeper check can catch it."""
    path = committed(world, "embeddings", embedder.REPORT_NAME)
    raw = json.dumps(report)
    path.write_text(raw, encoding="utf-8")
    m = manifest(world)
    rel = path.relative_to(world.layout.root).as_posix()
    m["stages"]["embeddings"]["outputs"][rel] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    world.layout.build_manifest.write_text(json.dumps(m), encoding="utf-8")


def link_folder(target, link):
    """A folder link: a junction on Windows (no admin rights needed), a symbolic link elsewhere."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def build_all(world):
    embed(world)
    build_db(world)
    bm25_index.build_bm25_index(world.layout, **world.checks)


@pytest.mark.parametrize("target", ["protected", "outside"])
@pytest.mark.parametrize("where", ["embeddings/shards", "embeddings", "bm25", "database"])
def test_a_link_out_of_the_build_folder_is_refused_before_anything_is_written_through_it(world, where, target):
    # P1: a junction under embeddings/shards redirected the shards into a protected v1 folder
    pointed = world.tmp / "v1_embeddings" if target == "protected" else world.tmp / "elsewhere"
    pointed.mkdir(exist_ok=True)
    (pointed / "child-00000.npy").write_bytes(b"v1 data")
    (pointed / "child-00000.json").write_text("{}", encoding="utf-8")
    before = tree(pointed)
    link_folder(pointed, world.layout.root / where)
    with pytest.raises(BuildRefused, match="protected path|outside the build folder|not inside the build folder"):
        build_all(world)
    assert tree(pointed) == before  # nothing written, replaced or removed there
    if world.layout.build_manifest.exists():
        stage = {"embeddings/shards": "embeddings", "embeddings": "embeddings", "bm25": "bm25",
                 "database": "database"}[where]
        assert stage not in manifest(world)["stages"]


def stage_folder(world, stage):
    return {"embeddings": world.layout.embeddings_dir, "database": world.layout.db_path.parent,
            "bm25": world.layout.bm25_dir}[stage]


def rebuild_with_changed_inputs(world, stage, monkeypatch):
    if stage == "embeddings":
        embed(world, FakeEncoder(revision="fake-2"))
    elif stage == "database":
        records = enriched_records()
        records[0]["citation_count"] = 1
        world.enriched.write_text(json.dumps(records), encoding="utf-8")
        build_db(world)
    else:
        monkeypatch.setattr(bm25_index, "PARAMS", {"k1": 1.2, "b": 0.75, "epsilon": 0.25})
        bm25_index.build_bm25_index(world.layout, **world.checks)


def open_retriever(world, monkeypatch):
    from src.retrieval import retriever
    monkeypatch.setattr(retriever, "SentenceTransformer", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(retriever, "Pinecone", lambda api_key=None: SimpleNamespace(Index=lambda name: name))
    return retriever.HybridRetriever(world.layout)


@pytest.mark.parametrize("stage", ["embeddings", "database", "bm25"])
def test_a_rebuild_that_stops_before_it_is_recorded_leaves_the_previous_version_in_use(world, monkeypatch, stage):
    # P1: BM25's pickle was replaced before its ID list, so a failure between them broke the
    # recorded build while the retriever loaded the unrecorded pickle
    build_all(world)
    saved_manifest = world.layout.build_manifest.read_bytes()
    folder = stage_folder(world, stage)
    kept = versions(folder)
    kept_files = tree(folder / kept[0])

    real_record = index_build.Build.record

    def stop_before_recording(self, name, *args, **kwargs):
        if name == stage:
            raise KeyboardInterrupt  # every new file is written; the switch never happens
        return real_record(self, name, *args, **kwargs)
    monkeypatch.setattr(index_build.Build, "record", stop_before_recording)
    with pytest.raises(KeyboardInterrupt):
        rebuild_with_changed_inputs(world, stage, monkeypatch)

    assert world.layout.build_manifest.read_bytes() == saved_manifest
    assert versions(folder) == kept and tree(folder / kept[0]) == kept_files  # the new folder is gone
    with open_build(world.layout, read_only=True, **world.checks) as build:
        assert build.require(stage)  # the previous version still counts
    r = open_retriever(world, monkeypatch)
    assert r.db_path == db_file(world) and r.bm25.k1 == 1.5  # the recorded files only


STAGES = ["embeddings", "database", "bm25"]


def build_stage(world, stage, monkeypatch, rebuild=False):
    """Run one stage (the stages before it first, if they haven't run); with rebuild, on changed inputs."""
    if rebuild:
        return rebuild_with_changed_inputs(world, stage, monkeypatch)
    {"embeddings": lambda: embed(world), "database": lambda: build_db(world),
     "bm25": lambda: bm25_index.build_bm25_index(world.layout, **world.checks)}[stage]()


def ctrl_c_on_switch(world, monkeypatch, stage):
    """A real SIGINT right after os.replace puts in the build.json that records a new version of `stage`."""
    import signal
    before = manifest(world)["stages"].get(stage, {}).get("folder") if world.layout.build_manifest.exists() else None
    real_replace, fired = os.replace, []

    def replace(src, dst, *args, **kwargs):
        real_replace(src, dst, *args, **kwargs)
        if not fired and os.fspath(dst) == os.fspath(world.layout.build_manifest):
            folder = json.loads(world.layout.build_manifest.read_text(encoding="utf-8"))["stages"].get(stage, {})
            if folder.get("folder") not in (None, before):
                fired.append(True)
                signal.raise_signal(signal.SIGINT)
    monkeypatch.setattr(os, "replace", replace)
    return fired


@pytest.mark.parametrize("rebuild", [False, True], ids=["first-build", "rebuild"])
@pytest.mark.parametrize("stage", STAGES)
def test_ctrl_c_right_after_the_switch_keeps_the_version_build_json_names(world, monkeypatch, stage, rebuild):
    # review round 2, P1: cleanup read the stale in-memory manifest and deleted the folder
    # the new build.json named, so a fresh reader refused the stage
    for earlier in STAGES[:STAGES.index(stage) + rebuild]:
        build_stage(world, earlier, monkeypatch)
    fired = ctrl_c_on_switch(world, monkeypatch, stage)
    with pytest.raises(KeyboardInterrupt):
        build_stage(world, stage, monkeypatch, rebuild)
    assert fired
    record = manifest(world)["stages"][stage]
    assert (world.layout.root / record["folder"]).is_dir()
    with open_build(world.layout, read_only=True, **world.checks) as build:
        assert build.require(stage) == record["outputs"]  # every recorded file, hash-checked


def test_an_unreadable_build_json_during_cleanup_keeps_the_folder(world, monkeypatch):
    # publication status uncertain: keep the folder (a leftover is removed later; a deleted
    # recorded version is lost)
    build_all(world)
    recorded = versions(world.layout.bm25_dir)
    path_type = type(world.layout.root)
    real_read_text = path_type.read_text

    def read_text(self, *args, **kwargs):
        if self == world.layout.build_manifest:
            raise PermissionError("build.json is locked by another program")
        return real_read_text(self, *args, **kwargs)

    def stop_with_build_json_unreadable(self, *args, **kwargs):
        monkeypatch.setattr(path_type, "read_text", read_text)  # from the cleanup on
        raise KeyboardInterrupt
    monkeypatch.setattr(index_build.Build, "record", stop_with_build_json_unreadable)
    with pytest.raises(KeyboardInterrupt):
        rebuild_with_changed_inputs(world, "bm25", monkeypatch)
    monkeypatch.undo()
    leftover = [v for v in versions(world.layout.bm25_dir) if v not in recorded]
    assert len(leftover) == 1  # kept, though (as it turns out) not recorded
    assert manifest(world)["stages"]["bm25"]["folder"] == f"bm25/{recorded[0]}"
    assert open_retriever(world, monkeypatch).bm25.k1 == 1.5  # the recorded version stays in use

    rebuild_with_changed_inputs(world, "bm25", monkeypatch)  # the next recorded run removes the leftover
    assert len(versions(world.layout.bm25_dir)) == 1


def test_a_switch_that_fails_before_build_json_is_replaced_removes_the_new_folder(world, monkeypatch):
    build_all(world)
    saved_manifest = world.layout.build_manifest.read_bytes()
    kept = versions(world.layout.bm25_dir)
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        if os.fspath(dst) == os.fspath(world.layout.build_manifest):
            raise PermissionError("build.json is open in another program")
        return real_replace(src, dst, *args, **kwargs)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(PermissionError):
        rebuild_with_changed_inputs(world, "bm25", monkeypatch)
    monkeypatch.undo()
    assert world.layout.build_manifest.read_bytes() == saved_manifest
    assert versions(world.layout.bm25_dir) == kept  # the unrecorded folder is gone
    assert open_retriever(world, monkeypatch).bm25.k1 == 1.5


def test_an_id_list_that_fails_to_write_leaves_the_previous_bm25_in_use(world, monkeypatch):
    # the reviewer's case: the ID list's write fails after the new pickle is written
    build_all(world)
    saved = bm25_files(world)
    real_write_text = type(world.layout.root).write_text

    def failing_write_text(self, *args, **kwargs):
        if self.name == world.layout.bm25_ids.name:
            raise OSError("disk full")
        return real_write_text(self, *args, **kwargs)
    monkeypatch.setattr(type(world.layout.root), "write_text", failing_write_text)
    monkeypatch.setattr(bm25_index, "PARAMS", {"k1": 1.2, "b": 0.75, "epsilon": 0.25})
    with pytest.raises(OSError, match="disk full"):
        bm25_index.build_bm25_index(world.layout, **world.checks)
    monkeypatch.undo()

    assert bm25_files(world) == saved and len(versions(world.layout.bm25_dir)) == 1
    with open_build(world.layout, read_only=True, **world.checks) as build:
        assert build.require("bm25")
    assert open_retriever(world, monkeypatch).bm25.k1 == 1.5


def test_a_recorded_rebuild_switches_to_the_new_version_and_removes_the_old_one(world, monkeypatch):
    build_all(world)
    first = versions(world.layout.bm25_dir)
    rebuild_with_changed_inputs(world, "bm25", monkeypatch)
    second = versions(world.layout.bm25_dir)
    assert len(second) == 1 and second != first
    assert manifest(world)["stages"]["bm25"]["folder"] == f"bm25/{second[0]}"
    assert open_retriever(world, monkeypatch).bm25.k1 == 1.2


def test_the_retriever_refuses_a_recorded_file_that_changed(world, monkeypatch):
    build_all(world)
    path = committed(world, "bm25", world.layout.bm25_ids.name)
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(BuildRefused, match="changed since stage 'bm25' recorded it"):
        open_retriever(world, monkeypatch)


def test_token_counts_are_counted_again_on_resume_never_read_from_a_shard(world):
    # P2: a changed count in a shard's sidecar survived resume and marked an abstract truncated
    embed(world)
    _, sidecar = embedder.shard_paths(world.layout.embeddings_dir / "shards", "abstract", 0)
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    assert "tokens" not in meta  # the shards hold vectors only
    meta["tokens"] = [10_000] * meta["rows"]  # an old or altered count in the cache is ignored
    sidecar.write_text(json.dumps(meta), encoding="utf-8")
    committed(world, "embeddings", embedder.REPORT_NAME).unlink()  # so the stage runs again

    class CountsDifferently(FakeEncoder):  # same identity: every shard is reused
        def count_tokens(self, texts):
            return [len(t) + 5 for t in texts]
    encoder, stats = embed(world, CountsDifferently())
    assert encoder.encoded == 0 and stats["abstract"]["reused"] == stats["abstract"]["shards"]
    report = json.loads(committed(world, "embeddings", embedder.REPORT_NAME).read_text(encoding="utf-8"))
    assert report["kinds"]["abstract"]["tokens"] == [len(c["text"]) + 5 for c in world.chunks["abstract"]]
    build_db(world)
    assert query(world, "SELECT token_count, truncated FROM abstract_chunks ORDER BY row_index") == [
        (len(c["text"]) + 5, 0) for c in world.chunks["abstract"]]


def test_the_check_counts_every_token_count_again(world, capsys):
    embed(world)
    report = json.loads(committed(world, "embeddings", embedder.REPORT_NAME).read_text(encoding="utf-8"))
    report["kinds"]["abstract"]["tokens"][0] += 1000
    pretend_recorded(world, report)  # the hashes match, so only the recount can catch it
    assert not check_embeddings.check_embeddings(world.layout, encoder=FakeEncoder(), sample=2, **world.checks)
    out = capsys.readouterr().out
    assert "[FAIL] abstract: every row's token count equals the tokenizer's (1 differ" in out
    assert "[OK] child: every row's token count equals the tokenizer's (0 differ)" in out


def test_the_check_takes_no_lock_and_writes_nothing(world):
    # P3: with .build.lock absent, the check created it
    embed(world)
    (world.layout.root / index_build.LOCK_NAME).unlink()
    before = tree(world.tmp)
    assert check_embeddings.check_embeddings(world.layout, encoder=FakeEncoder(), sample=2, **world.checks)
    assert tree(world.tmp) == before


def test_the_check_runs_while_a_build_holds_the_lock_and_a_read_only_build_cannot_write(world):
    embed(world)
    with open_build(world.layout, **world.checks):
        assert check_embeddings.check_embeddings(world.layout, encoder=FakeEncoder(), sample=2, **world.checks)
    with open_build(world.layout, read_only=True, **world.checks) as build:
        with pytest.raises(BuildRefused, match="read-only"):
            build.make_dir(world.layout.bm25_dir)
        with pytest.raises(BuildRefused, match="read-only"):
            with build.new_version("bm25", world.layout.bm25_dir):
                pass
    assert not world.layout.bm25_dir.exists()
