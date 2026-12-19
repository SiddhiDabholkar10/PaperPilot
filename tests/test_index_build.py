"""
Building an index version from the published corpus (plan 2.0, Phase 2 Stage A): the layout
guards, the published-corpus requirement, the build manifest, the retriever's layout and
the clean-ID join. Offline, in temp folders: a tiny corpus is published with the fakes of
tests/pipeline_fixtures.py, and the "v1" outputs are temp stand-ins.
"""
import dataclasses
from contextlib import contextmanager
import json
import pickle
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import config, fileutils
from src.config import V1_INDEX, V2_INDEX, IndexLayout, index_layout
from src.ingestion import corpus
from src.ingestion.metadata import by_clean_id
from src.retrieval import bm25_index, check_embeddings, database, embedder, index_build, pinecone_store
from src.retrieval.index_build import (
    BuildRefused, NotRebuiltYet, check_layout, encoder_identity, main_for, open_build, sha256_file,
)
from tests.pipeline_fixtures import FakeServices, make_paths, passing_validator, record, run, write_metadata, write_v1

IDS = ["2401.00001", "2401.00002"]
BUILDERS = {
    "embedder": embedder.run_embedding,
    "bm25": bm25_index.build_bm25_index,
    "bm25_parent": bm25_index.build_parent_bm25_index,
    "check_embeddings": check_embeddings.check_embeddings,
    "database": database.build_database,
    "store": pinecone_store.run_store,
}


def opening(layout, **checks):
    """open_build as a plain call, for the tests that treat it like a builder."""
    with open_build(layout, **checks):
        pass


ALL_ENTRY_POINTS = {**BUILDERS, "open_build": opening}


def tree(root: Path) -> dict:
    """Every file and folder under `root`, with file bytes: a full picture of what was written."""
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))}


def publish(paths):
    result = run(paths, publish=True, validator=passing_validator)
    assert result["publication"].published, result["publication"].problems
    return result["run_id"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A published corpus, stand-ins for the v1 outputs, and a v2 layout, all in tmp_path."""
    FakeServices(monkeypatch)
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(i) for i in IDS])
    write_v1(paths, IDS)
    generation = publish(paths)

    v1_index = tmp_path / "v1_index"
    v1_index.mkdir()
    (v1_index / "bm25_index.pkl").write_bytes(b"v1 bm25")
    v1_db = tmp_path / "v1.db"
    v1_db.write_bytes(b"v1 database")
    v1_embeddings = tmp_path / "v1_embeddings"
    v1_embeddings.mkdir()
    (v1_embeddings / "embeddings_child.json").write_text("{}", encoding="utf-8")

    root = tmp_path / "index_v2"
    layout = IndexLayout("v2", "test-v2", root, root / "database" / "v2.db", root / "bm25", root / "embeddings")
    checks = {"corpus_dir": paths.corpus_dir, "v1_dir": paths.v1_chunks_dir,
              "protected_paths": (paths.v1_chunks_dir, v1_index, v1_embeddings, v1_db, paths.corpus_dir,
                                  paths.staging_dir),
              "protected_indexes": ("paperpilot",)}
    return SimpleNamespace(tmp=tmp_path, paths=paths, generation=generation, layout=layout, checks=checks,
                           v1_index=v1_index, v1_db=v1_db, v1_embeddings=v1_embeddings)


# --- the layout guard (on the real configuration; nothing is written) ------------------------

def test_the_real_v2_layout_passes_the_guard():
    check_layout(V2_INDEX)
    assert V2_INDEX.root == config.DATA_DIR / "index_v2"
    assert V2_INDEX.pinecone_index == "paperpilot-v2"


def test_the_v1_layout_is_frozen():
    with pytest.raises(BuildRefused, match="frozen"):
        check_layout(V1_INDEX)


@pytest.mark.parametrize("change", [
    {"db_path": config.DB_PATH},
    {"bm25_dir": config.INDEX_DIR},
    {"embeddings_dir": config.EMBEDDINGS_DIR},
    {"embeddings_dir": config.CHUNKS_DIR},
    {"root": config.DATA_DIR},                    # would contain every v1 file
    {"root": config.INDEX_DIR / "v2"},            # inside v1's BM25 folder
    {"root": config.CORPUS_DIR / "index"},        # inside the published corpus
    {"pinecone_index": config.V1_PINECONE_INDEX},
    {"pinecone_index": config.V1_INDEX.pinecone_index},
    {"pinecone_index": ""},
], ids=lambda c: f"{next(iter(c))}={next(iter(c.values()))}")
def test_every_v1_output_and_the_v1_index_are_refused(change):
    with pytest.raises(BuildRefused, match="refused"):
        check_layout(dataclasses.replace(V2_INDEX, **change))


@pytest.mark.parametrize("change", [
    {"db_path": V2_INDEX.upload_log},                         # review: a database rebuild would erase the log
    {"db_path": V2_INDEX.build_manifest},
    {"db_path": V2_INDEX.root / ".build.lock"},
    {"bm25_dir": V2_INDEX.embeddings_dir},
    {"bm25_dir": V2_INDEX.embeddings_dir / "bm25"},           # one output folder inside another
    {"db_path": V2_INDEX.bm25_dir / "paperpilot_v2.db"},      # a file inside an output folder
    {"bm25_dir": V2_INDEX.bm25_parent_dir},                   # plan 3.9: one BM25 rebuild would erase the other
    {"db_path": V2_INDEX.bm25_parent_dir / "paperpilot_v2.db"},
], ids=lambda c: f"{next(iter(c))}={next(iter(c.values())).name}")
def test_outputs_that_overlap_each_other_are_refused(change):
    with pytest.raises(BuildRefused, match="overlap"):
        check_layout(dataclasses.replace(V2_INDEX, **change))


def test_the_protected_v1_index_is_the_one_pinned_in_git():
    pinned = json.loads((config.DATA_DIR / "manifests" / "paperpilot-v1-artifacts.json").read_text(encoding="utf-8"))
    assert pinned["pinecone_index"] == config.V1_PINECONE_INDEX
    assert config.V1_PINECONE_INDEX in index_build.PROTECTED_INDEXES


def test_every_output_must_be_inside_the_build_folder(world):
    outside = dataclasses.replace(world.layout, embeddings_dir=world.tmp / "elsewhere")
    with pytest.raises(BuildRefused, match="not inside the build folder"):
        check_layout(outside, world.checks["protected_paths"])


# --- nothing is written without a published, intact corpus -----------------------------------

def break_current(world, how):
    pointer = world.paths.corpus_dir / corpus.POINTER_NAME
    child = world.paths.corpus_dir / world.generation / corpus.CHUNK_FILES["child"]
    if how == "missing":
        pointer.unlink()
    elif how == "names a missing generation":
        pointer.write_text("20990101T000000Z-abcdef\n", encoding="utf-8")
    elif how == "names v1":
        pointer.write_text("v1\n", encoding="utf-8")
    elif how == "a chunk file modified":  # same size, so only the SHA-256 can tell
        raw = child.read_bytes()
        assert b"Solitons" in raw
        child.write_bytes(raw.replace(b"Solitons", b"Solitonz", 1))


@pytest.mark.parametrize("entry", ALL_ENTRY_POINTS)
@pytest.mark.parametrize("how", ["missing", "names a missing generation", "names v1", "a chunk file modified"])
def test_without_an_intact_published_corpus_nothing_is_written(world, entry, how):
    break_current(world, how)
    before = tree(world.tmp)

    with pytest.raises(BuildRefused) as refusal:
        ALL_ENTRY_POINTS[entry](world.layout, **world.checks)

    assert not isinstance(refusal.value, NotRebuiltYet)  # stopped by the corpus check itself
    if how == "missing":
        assert "CURRENT" in str(refusal.value) and "v1" in str(refusal.value)
    assert tree(world.tmp) == before
    assert not world.layout.root.exists()


@pytest.mark.parametrize("entry", BUILDERS)
@pytest.mark.parametrize("change", ["db_path", "bm25_dir", "embeddings_dir", "pinecone_index"])
def test_every_builder_refuses_v1_outputs_before_writing(world, entry, change):
    value = {"db_path": world.v1_db, "bm25_dir": world.v1_index, "embeddings_dir": world.v1_embeddings,
             "pinecone_index": "paperpilot"}[change]
    before = tree(world.tmp)

    with pytest.raises(BuildRefused, match="refused") as refusal:
        BUILDERS[entry](dataclasses.replace(world.layout, **{change: value}), **world.checks)

    assert not isinstance(refusal.value, NotRebuiltYet)
    assert tree(world.tmp) == before


@pytest.mark.parametrize("entry", BUILDERS)
def test_every_builder_refuses_a_database_that_is_the_upload_log(world, entry):
    before = tree(world.tmp)
    with pytest.raises(BuildRefused, match="overlap") as refusal:
        BUILDERS[entry](dataclasses.replace(world.layout, db_path=world.layout.upload_log), **world.checks)
    assert not isinstance(refusal.value, NotRebuiltYet)
    assert tree(world.tmp) == before


@pytest.mark.parametrize("upload", [False, True], ids=["plan", "upload"])
def test_the_pinecone_upload_needs_the_local_build_first_and_calls_nothing_without_it(world, upload):
    # Stage A stopped every builder here; Stages B and C rebuilt them (tests/test_index_v2_builds.py,
    # tests/test_pinecone_store.py). With nothing built, the upload stops before any Pinecone call.
    class NoCallsAllowed:
        calls = []

        def __getattr__(self, name):
            self.calls.append(name)
            raise AssertionError(f"Pinecone was called: {name}")

    before = tree(world.tmp)
    client = NoCallsAllowed()

    with pytest.raises(BuildRefused, match="nothing has been built" if not upload else "hasn't completed"):
        pinecone_store.run_store(world.layout, client=client, upload=upload, max_write_units=10**9, **world.checks)

    assert client.calls == []
    if not upload:
        assert tree(world.tmp) == before  # the plan writes nothing at all


def test_the_command_line_prints_the_refusal_and_exits_1(world, capsys):
    (world.paths.corpus_dir / corpus.POINTER_NAME).unlink()
    assert main_for(embedder.run_embedding, layout=world.layout, **world.checks) == 1
    assert "Refused: no published v2 corpus" in capsys.readouterr().out


# --- the build manifest ------------------------------------------------------------------------

def test_opening_a_build_records_the_corpus_and_writes_only_in_its_folder(world):
    before = tree(world.tmp)

    with open_build(world.layout, **world.checks) as build:
        assert build.generation == world.generation

    manifest = json.loads(world.layout.build_manifest.read_text(encoding="utf-8"))
    published = json.loads((world.paths.corpus_dir / world.generation / corpus.GENERATION_FILE)
                           .read_text(encoding="utf-8"))["files"]
    assert manifest["corpus"] == {"generation": world.generation,
                                  "files": {name: published[name]["sha256"] for name in corpus.CHUNK_FILES.values()}}
    assert (manifest["layout"], manifest["pinecone_index"], manifest["stages"]) == ("v2", "test-v2", {})
    after = tree(world.tmp)
    new = {path for path in after if path not in before}
    assert new == {"index_v2", "index_v2/build.json", "index_v2/.build.lock"}
    assert {path: after[path] for path in before} == before


def test_reopening_continues_the_same_build(world):
    with open_build(world.layout, **world.checks) as first:
        pass
    with open_build(world.layout, **world.checks) as second:
        assert second.build_id == first.build_id


def test_a_build_folder_of_another_generation_is_refused(world):
    with open_build(world.layout, **world.checks):
        pass
    saved = world.layout.build_manifest.read_bytes()
    newer = publish(world.paths)

    with pytest.raises(BuildRefused, match=f"holds a build of generation {world.generation}.*{newer}"):
        with open_build(world.layout, **world.checks):
            pass
    assert world.layout.build_manifest.read_bytes() == saved


def test_a_corpus_published_during_the_build_stops_it_from_recording(world):
    with open_build(world.layout, **world.checks) as build:
        with bm25_version(build, world) as (folder, out):
            publish(world.paths)
            with pytest.raises(BuildRefused, match="changed during the build"):
                build.record("bm25", {"tokenizer": "v1"}, folder, [out])
    assert json.loads(world.layout.build_manifest.read_text(encoding="utf-8"))["stages"] == {}
    assert list(world.layout.bm25_dir.iterdir()) == []  # the unrecorded version was removed


@contextmanager
def bm25_version(build, world):
    """A new BM25 version folder holding one file, as a builder would write it."""
    with build.new_version("bm25", world.layout.bm25_dir) as folder:
        out = folder / "bm25_index.pkl"
        out.write_bytes(b"index")
        yield folder, out


def set_current(world, generation):
    """Point CURRENT at an existing generation, as a publication would."""
    (world.paths.corpus_dir / corpus.POINTER_NAME).write_text(generation + "\n", encoding="utf-8")


def two_generations(world):
    """An older generation the build opens on, and a newer one CURRENT can switch to."""
    newer = publish(world.paths)
    set_current(world, world.generation)
    return world.generation, newer


def test_a_corpus_switch_while_the_outputs_are_hashed_stops_the_record(world, monkeypatch):
    older, newer = two_generations(world)
    with open_build(world.layout, **world.checks) as build:
        assert build.generation == older
        with bm25_version(build, world) as (folder, out):
            real_hash = index_build.sha256_file

            def hash_while_a_generation_is_published(path):  # review: CURRENT switched during hashing
                digest = real_hash(path)
                if Path(path).resolve() == out.resolve():
                    set_current(world, newer)
                return digest
            monkeypatch.setattr(index_build, "sha256_file", hash_while_a_generation_is_published)

            with pytest.raises(BuildRefused, match="changed during the build"):
                build.record("bm25", {"tokenizer": "v1"}, folder, [out])
            monkeypatch.setattr(index_build, "sha256_file", real_hash)
        with pytest.raises(BuildRefused):
            build.require("bm25")
    assert json.loads(world.layout.build_manifest.read_text(encoding="utf-8"))["stages"] == {}


def test_a_recorded_stage_is_not_required_once_the_corpus_has_moved_on(world):
    older, newer = two_generations(world)
    with open_build(world.layout, **world.checks) as build:
        with bm25_version(build, world) as (folder, out):
            build.record("bm25", {"tokenizer": "v1"}, folder, [out])
        assert build.require("bm25")
        set_current(world, newer)
        with pytest.raises(BuildRefused, match="changed during the build"):
            build.require("bm25")


def test_a_stage_is_not_recorded_while_a_publication_holds_the_corpus_lock(world):
    with open_build(world.layout, **world.checks) as build, bm25_version(build, world) as (folder, out):
        with fileutils.exclusive_lock(world.paths.corpus_dir / corpus.LOCK_NAME):  # a publisher mid-publish
            with pytest.raises(BuildRefused, match="publication is in progress"):
                build.record("bm25", {"tokenizer": "v1"}, folder, [out])
        build.record("bm25", {"tokenizer": "v1"}, folder, [out])  # once it's done (and nothing changed), it records
    assert set(json.loads(world.layout.build_manifest.read_text(encoding="utf-8"))["stages"]) == {"bm25"}


def test_a_stage_counts_only_for_the_same_inputs_and_unchanged_outputs(world):
    with open_build(world.layout, **world.checks) as build:
        with bm25_version(build, world) as (folder, out):
            build.record("bm25", {"tokenizer": "v1"}, folder, [out])
        expected = {f"bm25/{folder.name}/bm25_index.pkl": sha256_file(out)}

        assert build.completed("bm25", {"tokenizer": "v1"}) == expected
        assert build.completed("bm25", {"tokenizer": "v2"}) is None  # other inputs: redo the stage
        assert build.require("bm25") == expected
        with pytest.raises(BuildRefused, match="hasn't completed"):
            build.require("embeddings")

    with open_build(world.layout, **world.checks) as reopened:  # recorded in build.json
        assert reopened.completed("bm25", {"tokenizer": "v1"}) == expected
        out.write_bytes(b"tampered")
        assert reopened.completed("bm25", {"tokenizer": "v1"}) is None
        with pytest.raises(BuildRefused, match="changed since it was recorded"):
            reopened.require("bm25")


def test_only_paths_inside_the_build_folder_can_be_outputs(world):
    elsewhere = world.tmp / "elsewhere.bin"
    elsewhere.write_bytes(b"x")
    with open_build(world.layout, **world.checks) as build, bm25_version(build, world) as (folder, out):
        with pytest.raises(BuildRefused, match="not inside the build folder"):
            build.output("..", "elsewhere.bin")
        with pytest.raises(BuildRefused, match="not inside the build folder"):
            build.record("bm25", {}, folder, [elsewhere])
        with pytest.raises(BuildRefused, match="not in the version folder"):
            build.record("bm25", {}, folder, [build.output("bm25", "beside.bin")])
        with pytest.raises(BuildRefused, match="doesn't exist"):
            build.record("bm25", {}, folder, [folder / "missing.bin"])
        with pytest.raises(BuildRefused, match="not a version folder"):
            build.record("bm25", {}, world.layout.bm25_dir, [out])


def test_corpus_files_are_read_from_the_bytes_the_build_recorded(world):
    with open_build(world.layout, **world.checks) as build:
        children = build.read_corpus("child")
        assert {c["arxiv_id"] for c in children} == set(IDS)
        child = world.paths.corpus_dir / world.generation / corpus.CHUNK_FILES["child"]
        child.write_bytes(child.read_bytes().replace(b"Solitons", b"Solitonz", 1))
        with pytest.raises(BuildRefused, match="changed since the build started"):
            build.read_corpus("child")


def test_a_second_build_is_refused_while_one_is_open(world):
    with open_build(world.layout, **world.checks):
        with pytest.raises(BuildRefused, match="another build"):
            with open_build(world.layout, **world.checks):
                pass


def test_the_encoder_identity_pins_the_model_revision(monkeypatch):
    identity = encoder_identity()
    assert identity["model"] == config.EMBED_MODEL
    assert identity["revision"] == identity["tokenizer_revision"] == config.EMBED_MODEL_REVISION
    assert set(identity["libraries"]) == {"sentence-transformers", "transformers", "tokenizers", "torch"}
    monkeypatch.setattr(index_build, "EMBED_MODEL_REVISION", "another-commit")
    assert encoder_identity() != identity  # a new revision is a different encoder


# --- the retriever picks a layout; v2 by default since Phase 3 ----------------------------------

def test_index_layout_defaults_to_v2_and_v1_stays_selectable(monkeypatch):
    monkeypatch.delenv("PAPERPILOT_INDEX", raising=False)
    assert index_layout() is V2_INDEX
    assert index_layout("v1") is V1_INDEX
    monkeypatch.setenv("PAPERPILOT_INDEX", "v1")
    assert index_layout() is V1_INDEX
    monkeypatch.setenv("PAPERPILOT_INDEX", "  ")              # blank counts as unset
    assert index_layout() is V2_INDEX
    with pytest.raises(ValueError, match="unknown index version"):
        index_layout("v3")


def test_v1s_layout_is_what_the_retriever_read_before():
    assert (V1_INDEX.pinecone_index, V1_INDEX.bm25_index, V1_INDEX.bm25_ids, V1_INDEX.db_path) == (
        config.PINECONE_INDEX, config.INDEX_DIR / "bm25_index.pkl", config.INDEX_DIR / "bm25_chunk_ids.json",
        config.DB_PATH)


@pytest.fixture
def fake_retriever(monkeypatch, tmp_path):
    from src.retrieval import retriever

    class FakePinecone:
        def __init__(self, api_key=None):
            pass

        def Index(self, name):
            return SimpleNamespace(name=name)

    monkeypatch.setattr(retriever, "SentenceTransformer", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(retriever, "Pinecone", FakePinecone)

    def layout(name):
        root = tmp_path / name
        # frozen (no build folder), so the retriever reads fixed paths, as for v1; reading a
        # built layout's recorded versions is tested in tests/test_index_v2_builds.py
        made = IndexLayout(name, f"index-{name}", None, root / "db.sqlite", root / "bm25", root / "embeddings")
        made.bm25_dir.mkdir(parents=True)
        made.bm25_index.write_bytes(pickle.dumps({"bm25": name}))
        made.bm25_ids.write_text(json.dumps([f"{name}::chunk"]), encoding="utf-8")
        return made
    return SimpleNamespace(module=retriever, layout=layout)


def test_the_retriever_reads_the_layout_it_is_given(fake_retriever):
    layout = fake_retriever.layout("v2")
    r = fake_retriever.module.HybridRetriever(layout)
    assert (r.layout, r.index.name, r.bm25, r.bm25_chunk_ids, r.db_path) == (
        layout, "index-v2", {"bm25": "v2"}, ["v2::chunk"], layout.db_path)


def test_the_retriever_defaults_to_v2_and_follows_paperpilot_index(fake_retriever, monkeypatch):
    v1, v2 = fake_retriever.layout("v1"), fake_retriever.layout("v2")
    monkeypatch.setitem(config.INDEX_LAYOUTS, "v1", v1)
    monkeypatch.setitem(config.INDEX_LAYOUTS, "v2", v2)
    monkeypatch.delenv("PAPERPILOT_INDEX", raising=False)
    assert fake_retriever.module.HybridRetriever().index.name == "index-v2"
    monkeypatch.setenv("PAPERPILOT_INDEX", "v1")
    assert fake_retriever.module.HybridRetriever().index.name == "index-v1"


# --- the enriched file joins chunks by clean ID ------------------------------------------------

def test_records_are_joined_by_clean_id():
    joined = by_clean_id([{"arxiv_id": "2401.12345v2", "citation_count": 37}, {"arxiv_id": "solv-int/9901001"}])
    assert set(joined) == {"2401.12345", "solv-int/9901001"}
    assert joined["2401.12345"]["citation_count"] == 37
    with pytest.raises(ValueError, match="more than once"):
        by_clean_id([{"arxiv_id": "2401.12345v1"}, {"arxiv_id": "2401.12345v2"}])


def test_the_store_joins_the_enriched_file_by_clean_id(tmp_path):
    enriched = tmp_path / "papers_enriched.json"
    enriched.write_text(json.dumps([{"arxiv_id": "2401.12345v2", "citation_count": 37,
                                     "influential_citation_count": 3}]), encoding="utf-8")
    joined = pinecone_store.load_enriched_map(enriched)
    chunk = {"chunk_id": "2401.12345::abstract", "arxiv_id": "2401.12345", "chunk_type": "abstract", "year": "2024"}
    metadata = pinecone_store.build_pinecone_metadata(chunk, joined)
    assert (metadata["citation_count"], metadata["influential_citation_count"]) == (37, 3)
