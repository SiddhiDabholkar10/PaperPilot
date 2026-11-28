"""Tests for scripts/artifacts.py, built on a small synthetic artifact set (no real data needed)."""
import json
import pickle
import shutil
import sqlite3

import pytest
from rank_bm25 import BM25Okapi

from scripts import artifacts as art
from src.retrieval.retriever_utils import tokenize

INDEX = "test-index"
TEXTS = ["alpha beta", "gamma delta epsilon", "zeta eta theta iota kappa"]


def _build(root):
    """Create a consistent mini artifact set under root using the v1 layout."""
    L = {k: root / v for k, v in art.V1_LAYOUT.items()}
    for p in L.values():
        p.parent.mkdir(parents=True, exist_ok=True)
    children = [{"chunk_id": f"2401.0000{i}::parent::0000::child::{i:04d}", "text": t} for i, t in enumerate(TEXTS)]
    parent_ids = [f"2401.0000{i}::parent::0000" for i in range(len(TEXTS))]
    L["child_chunks"].write_text(json.dumps(children), encoding="utf-8")
    L["parent_chunks"].write_text(json.dumps([{"chunk_id": p, "text": "x"} for p in parent_ids]), encoding="utf-8")
    L["abstract_chunks"].write_text("[]", encoding="utf-8")
    L["validation_report"].write_text("{}", encoding="utf-8")
    L["bm25_ids"].write_text(json.dumps([c["chunk_id"] for c in children]), encoding="utf-8")
    with open(L["bm25_index"], "wb") as f:
        pickle.dump(BM25Okapi([tokenize(t) for t in TEXTS]), f)
    conn = sqlite3.connect(L["db"])
    conn.executescript("CREATE TABLE parent_chunks (chunk_id TEXT PRIMARY KEY);"
                       "CREATE TABLE upserted_chunks (chunk_id TEXT, arxiv_id TEXT, chunk_type TEXT, pinecone_index TEXT);")
    conn.executemany("INSERT INTO parent_chunks VALUES (?)", [(p,) for p in parent_ids])
    conn.executemany("INSERT INTO upserted_chunks VALUES (?, ?, 'child', ?)",
                     [(c["chunk_id"], c["chunk_id"].split("::")[0], INDEX) for c in children])
    conn.commit()
    conn.close()


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "repo"
    _build(r)
    art.snapshot("t1", root=r, pinecone_index=INDEX)
    return r


def _cli_verify(root):
    return art.main(["--root", str(root), "verify", "--version", "t1"])


def test_snapshot_then_verify_passes(root):
    assert _cli_verify(root) == 0
    assert art.bundle_path(root, "t1").exists() and art.pinned_path(root, "t1").exists()
    assert not list((root / "data/snapshots").glob(".*partial"))


def test_snapshot_refuses_to_reuse_a_version(root):
    before = art._sha256_file(art.bundle_path(root, "t1"))
    with pytest.raises(art.ArtifactError, match="immutable"):
        art.snapshot("t1", root=root, pinecone_index=INDEX)
    assert art._sha256_file(art.bundle_path(root, "t1")) == before


def test_interrupted_snapshot_publishes_nothing(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    _build(r)

    def crash(path, *_):
        path.write_bytes(b"half-written")
        raise RuntimeError("disk full")

    monkeypatch.setattr(art, "_write_zip", crash)
    with pytest.raises(RuntimeError):
        art.snapshot("t2", root=r, pinecone_index=INDEX)
    assert not art.bundle_path(r, "t2").exists()
    assert not art.pinned_path(r, "t2").exists()
    assert not list((r / "data/snapshots").glob(".*partial"))


@pytest.mark.parametrize("role", sorted(art.V1_LAYOUT))
def test_verify_fails_when_a_required_file_is_missing(root, role):
    (root / art.V1_LAYOUT[role]).unlink()
    assert _cli_verify(root) != 0


def test_verify_fails_without_pinned_manifest(root):
    art.pinned_path(root, "t1").unlink()
    assert _cli_verify(root) != 0


def test_verify_fails_when_a_file_is_modified(root):
    with open(root / art.V1_LAYOUT["parent_chunks"], "a", encoding="utf-8") as f:
        f.write(" ")
    assert _cli_verify(root) != 0


def test_structure_check_detects_reordered_ids(tmp_path):
    r = tmp_path / "repo"
    _build(r)
    ids_file = r / art.V1_LAYOUT["bm25_ids"]
    ids_file.write_text(json.dumps(list(reversed(json.loads(ids_file.read_text())))), encoding="utf-8")
    rep = art._Report()
    art.check_structure(r, art.V1_LAYOUT, INDEX, rep)
    assert rep.ok is False


def test_structure_check_detects_same_length_passage_swap(tmp_path):
    r = tmp_path / "repo"
    _build(r)
    child_file = r / art.V1_LAYOUT["child_chunks"]
    children = json.loads(child_file.read_text())
    children[0]["text"] = "omega sigma"  # was "alpha beta": different words, same token count
    child_file.write_text(json.dumps(children), encoding="utf-8")
    rep = art._Report()
    art.check_structure(r, art.V1_LAYOUT, INDEX, rep)
    assert rep.ok is False


def _crash(*_args, **_kwargs):
    raise RuntimeError("crash between publishing the bundle and writing the pin")


def test_interruption_before_pin_is_recovered_by_rerun(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    _build(r)
    with monkeypatch.context() as m:
        m.setattr(art, "_write_text_atomic", _crash)
        with pytest.raises(RuntimeError):
            art.snapshot("t4", root=r, pinecone_index=INDEX)
    bundle = art.bundle_path(r, "t4")
    assert bundle.exists() and not art.pinned_path(r, "t4").exists()
    before = art._sha256_file(bundle)

    art.snapshot("t4", root=r, pinecone_index=INDEX)  # rerun adopts the complete bundle
    assert art.pinned_path(r, "t4").exists()
    assert art._sha256_file(bundle) == before
    assert art.main(["--root", str(r), "verify", "--version", "t4"]) == 0


def test_unpinned_bundle_that_no_longer_matches_is_refused_then_moved_aside(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    _build(r)
    with monkeypatch.context() as m:
        m.setattr(art, "_write_text_atomic", _crash)
        with pytest.raises(RuntimeError):
            art.snapshot("t5", root=r, pinecone_index=INDEX)
    (r / art.V1_LAYOUT["validation_report"]).write_text('{"changed": true}', encoding="utf-8")

    with pytest.raises(art.ArtifactError, match="doesn't match"):
        art.snapshot("t5", root=r, pinecone_index=INDEX)
    art.snapshot("t5", root=r, pinecone_index=INDEX, discard_incomplete=True)
    assert art.main(["--root", str(r), "verify", "--version", "t5"]) == 0
    assert list((r / "data/snapshots").glob("paperpilot-t5-artifacts.unpinned-*.zip"))  # kept, not deleted


def test_concurrent_writer_is_refused(tmp_path):
    r = tmp_path / "repo"
    _build(r)
    with art._version_lock(art.lock_path(r, "t6")):  # another writer holds the reservation
        with pytest.raises(art.ArtifactError, match="in progress"):
            art.snapshot("t6", root=r, pinecone_index=INDEX)
    assert not art.bundle_path(r, "t6").exists()
    art.snapshot("t6", root=r, pinecone_index=INDEX)  # reservation released: works
    assert art.pinned_path(r, "t6").exists()


def test_partial_files_have_unique_names(tmp_path):
    target = tmp_path / "x.zip"
    assert art._unique_partial(target) != art._unique_partial(target)


def test_snapshot_refuses_inconsistent_artifacts(tmp_path):
    r = tmp_path / "repo"
    _build(r)
    with open(r / art.V1_LAYOUT["bm25_index"], "wb") as f:  # index built from different documents
        pickle.dump(BM25Okapi([["one"], ["two", "three"]]), f)
    with pytest.raises(art.ArtifactError, match="don't match"):
        art.snapshot("t3", root=r, pinecone_index=INDEX)


def _fresh_checkout_with_pin(src_root, tmp_path, name):
    """A checkout that has only what git provides: the pinned manifest, no data artifacts."""
    clean = tmp_path / name
    (clean / "data/manifests").mkdir(parents=True)
    shutil.copy(art.pinned_path(src_root, "t1"), clean / "data/manifests")
    return clean


def test_restore_into_clean_checkout_then_verify(root, tmp_path):
    clean = _fresh_checkout_with_pin(root, tmp_path, "clean")
    assert art.main(["--root", str(clean), "restore", "--bundle", str(art.bundle_path(root, "t1"))]) == 0
    assert _cli_verify(clean) == 0


def test_restore_rejects_a_different_bundle_claiming_the_same_version(root, tmp_path):
    other = tmp_path / "other"
    _build(other)
    (other / art.V1_LAYOUT["parent_chunks"]).write_text('[{"chunk_id": "changed"}]', encoding="utf-8")
    art.snapshot("t1", root=other, pinecone_index=INDEX)  # same version name, different content
    clean = _fresh_checkout_with_pin(root, tmp_path, "clean")
    assert art.main(["--root", str(clean), "restore", "--bundle", str(art.bundle_path(other, "t1"))]) != 0
    assert not (clean / art.V1_LAYOUT["bm25_index"]).exists()


def test_restore_refuses_without_pinned_manifest(root, tmp_path):
    clean = tmp_path / "nopin"
    clean.mkdir()
    assert art.main(["--root", str(clean), "restore", "--bundle", str(art.bundle_path(root, "t1"))]) != 0
