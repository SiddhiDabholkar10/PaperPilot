"""
The v2 snapshot (plan 2.5, Phase 2 Stage D), offline: the tiny published corpus and v2 build
of tests/test_index_v2_builds.py (fake encoder), uploaded to the fake Pinecone of
tests/test_pinecone_store.py, then laid out as a checkout (data/corpus, data/index_v2,
data/raw) for scripts/artifacts.py.
"""
import json
import shutil
import sqlite3

import pytest

from scripts import artifacts as art
from src.ingestion import corpus
from src.retrieval import bm25_index
from tests.test_index_v2_builds import FakeEncoder, build_db, embed, world  # noqa: F401
from tests.test_index_v2_builds import link_folder
from tests.test_pinecone_store import FAST, FakePinecone, change_citation, upload


def lay_out(world, repo):
    """The world's corpus, build and enriched file, where a checkout keeps them."""
    shutil.copytree(world.paths.corpus_dir, repo / art.V2_CORPUS_DIR)
    shutil.copytree(world.layout.root, repo / art.V2_INDEX_DIR)
    (repo / art.V2_ENRICHED).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(world.enriched, repo / art.V2_ENRICHED)
    return repo


@pytest.fixture
def v2(world, tmp_path):
    """A checkout with a complete v2 build, its verified upload, and the fake Pinecone holding it."""
    embed(world)
    build_db(world)
    bm25_index.build_bm25_index(world.layout, **world.checks)
    pc = FakePinecone()
    upload(world, pc)
    repo = lay_out(world, tmp_path / "repo")
    world.repo, world.pc = repo, pc
    return world


def snap(world, version="v2"):
    return art.snapshot(version, root=world.repo, kind="v2")


def verify(root, version="v2", **kw):
    return art.verify(version, root=root, **kw)


def pinned(world, version="v2"):
    return json.loads(art.pinned_path(world.repo, version).read_text(encoding="utf-8"))


def clean_checkout(world, name="clean"):
    """What git gives a fresh clone: the pinned manifest only."""
    clean = world.tmp / name
    (clean / "data/manifests").mkdir(parents=True)
    shutil.copy(art.pinned_path(world.repo, "v2"), clean / "data/manifests")
    return clean


def restore(world, root, force=False):
    art.restore(art.bundle_path(world.repo, "v2"), root=root, force=force)


# --- the layout and the snapshot -------------------------------------------------------------------

def test_the_v2_layout_comes_from_current_and_build_json(v2):
    layout = art.v2_layout(v2.repo)
    build = json.loads((v2.repo / art.V2_INDEX_DIR / "build.json").read_text(encoding="utf-8"))
    assert layout["child_chunks"] == f"{art.V2_CORPUS_DIR}/{v2.generation}/chunks_child.json"
    assert layout["db"] == f"{art.V2_INDEX_DIR}/{build['stages']['database']['folder']}/paperpilot_v2.db"
    assert layout["pinecone_report"].startswith(f"{art.V2_INDEX_DIR}/pinecone/v-")
    assert layout["corpus_pointer"] == f"{art.V2_CORPUS_DIR}/CURRENT"
    assert all((v2.repo / rel).is_file() for rel in layout.values())


def test_a_snapshot_pins_every_v2_file_leaves_the_embeddings_out_and_verifies(v2):
    import zipfile
    snap(v2)
    p = pinned(v2)
    assert (p["kind"], p["generation"], p["pinecone_index"]) == ("v2", v2.generation, "test-v2")
    assert set(p["files"]) == set(p["layout"].values())
    with zipfile.ZipFile(art.bundle_path(v2.repo, "v2")) as zf:
        names = set(zf.namelist())
    assert not any("/embeddings/" in n for n in names)            # left out (D3) ...
    assert p["excluded"] and all("/embeddings/v-" in rel and meta["sha256"] for rel, meta in p["excluded"].items())
    assert verify(v2.repo) is True                                  # ... with their SHA-256 pinned


def test_a_snapshot_needs_the_verified_upload_recorded(world, tmp_path):
    embed(world)
    build_db(world)
    bm25_index.build_bm25_index(world.layout, **world.checks)       # no upload yet
    world.repo = lay_out(world, tmp_path / "repo")
    with pytest.raises(art.ArtifactError, match="'pinecone' isn't recorded"):
        snap(world)
    assert not art.pinned_path(world.repo, "v2").exists()


@pytest.mark.parametrize("lock", [".build.lock", "publication"])
def test_a_snapshot_is_refused_while_a_build_upload_or_publication_holds_its_lock(v2, lock):
    from src.fileutils import exclusive_lock
    path = (v2.repo / art.V2_INDEX_DIR / ".build.lock" if lock == ".build.lock"
            else v2.repo / art.V2_CORPUS_DIR / corpus.LOCK_NAME)
    with exclusive_lock(path):
        with pytest.raises(art.ArtifactError, match="is running"):
            snap(v2)
    assert not art.pinned_path(v2.repo, "v2").exists()


def test_a_snapshot_refuses_a_build_made_from_another_generation(v2):
    (v2.repo / art.V2_CORPUS_DIR / "CURRENT").write_text("20990101T000000Z-aaaaaa", encoding="utf-8")
    with pytest.raises(art.ArtifactError, match="built from generation"):
        snap(v2)


# --- verify ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("role", sorted(set(art.GENERATION_ROLES) | set(art.STAGE_ROLES)
                                        | {"enriched", "upload_log", "build_manifest", "corpus_pointer"}))
def test_verify_fails_when_any_v2_file_is_missing(v2, role):
    snap(v2)
    (v2.repo / pinned(v2)["layout"][role]).unlink()
    assert verify(v2.repo) is False


def test_verify_fails_when_a_v2_file_is_modified(v2):
    snap(v2)
    with open(v2.repo / pinned(v2)["layout"]["upload_log"], "ab") as f:
        f.write(b" ")
    assert verify(v2.repo) is False


def rerecord(world, layout, role):
    """Record a changed stage file's new SHA-256 in build.json, as a faulty build would have, so
    only the check meant to catch the change can."""
    stage, name = art.STAGE_ROLES[role]
    path = world.repo / art.V2_INDEX_DIR / "build.json"
    build = json.loads(path.read_text(encoding="utf-8"))
    rel = art.Path(layout[role]).relative_to(art.V2_INDEX_DIR).as_posix()
    build["stages"][stage]["outputs"][rel] = art._sha256_file(world.repo / layout[role])
    path.write_text(json.dumps(build, indent=2), encoding="utf-8")


def _structure(world):
    rep = art._Report()
    art.check_structure_v2(world.repo, art.v2_layout(world.repo), rep)
    return rep.ok


def test_the_structure_check_passes_on_a_good_build(v2):
    assert _structure(v2) is True


@pytest.mark.parametrize("damage", ["child rows reordered", "abstract row missing", "parent row missing",
                                    "extra parent row", "log entry failed", "report count"])
def test_the_structure_check_catches_v2_files_that_disagree(v2, damage):
    layout = art.v2_layout(v2.repo)
    if damage == "report count":
        path = v2.repo / layout["pinecone_report"]
        report = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**report, "records": report["records"] - 1}), encoding="utf-8")
    else:
        db = v2.repo / (layout["upload_log"] if damage == "log entry failed" else layout["db"])
        conn = sqlite3.connect(db)
        with conn:
            if damage == "child rows reordered":
                rows = conn.execute("SELECT chunk_id, row_index FROM child_chunks ORDER BY row_index").fetchall()
                (a, ia), (b, ib) = rows[0], rows[1]
                conn.execute("UPDATE child_chunks SET row_index = -1 WHERE chunk_id = ?", (a,))
                conn.execute("UPDATE child_chunks SET row_index = ? WHERE chunk_id = ?", (ia, b))
                conn.execute("UPDATE child_chunks SET row_index = ? WHERE chunk_id = ?", (ib, a))
            elif damage == "abstract row missing":
                conn.execute("DELETE FROM abstract_chunks WHERE row_index = (SELECT MAX(row_index) FROM abstract_chunks)")
            elif damage == "extra parent row":      # every child still has its parent: only the equality check sees it
                cols = [r[1] for r in conn.execute("PRAGMA table_info(parent_chunks)")]
                picked = ", ".join("'2401.00001::parent::9999'" if c == "chunk_id" else c for c in cols)
                conn.execute(f"INSERT INTO parent_chunks ({', '.join(cols)}) SELECT {picked} FROM parent_chunks LIMIT 1")
            elif damage == "parent row missing":
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute("DELETE FROM parent_chunks WHERE chunk_id = (SELECT MIN(chunk_id) FROM parent_chunks)")
            else:
                conn.execute("UPDATE uploads SET status = 'failed' WHERE rowid = 1")
        conn.close()
    if damage != "log entry failed":
        rerecord(v2, layout, "pinecone_report" if damage == "report count" else "db")
    assert _structure(v2) is False


# --- restore ---------------------------------------------------------------------------------------

def test_a_restore_into_a_clean_checkout_recreates_current_and_verifies(v2):
    snap(v2)
    clean = clean_checkout(v2)
    restore(v2, clean)
    files = corpus.resolve_corpus(clean / art.V2_CORPUS_DIR, clean / "data/chunks", verify_hashes=True)
    assert files.generation == v2.generation                     # CURRENT resolves to the bundled generation
    assert verify(clean) is True


def test_a_restore_writes_build_json_and_current_last(v2, monkeypatch):
    snap(v2)
    clean = clean_checkout(v2)
    pin = art.pinned_path(clean, "v2")              # the pointers listed first: the restore still writes them last
    p = json.loads(pin.read_text(encoding="utf-8"))
    first = {p["layout"][r] for r in art.POINTER_ROLES}
    p["files"] = dict(sorted(p["files"].items(), key=lambda item: item[0] not in first))
    pin.write_text(json.dumps(p, indent=2), encoding="utf-8")
    written, real_replace = [], art.os.replace
    monkeypatch.setattr(art.os, "replace", lambda src, dst: written.append(str(dst)) or real_replace(src, dst))
    restore(v2, clean)
    last_two = {art.Path(w).name for w in written[-2:]}
    assert last_two == {"build.json", "CURRENT"} and len(written) == len(pinned(v2)["files"])


def test_a_restore_refuses_when_current_names_another_generation_unless_forced(v2):
    snap(v2)
    clean = clean_checkout(v2)
    pointer = clean / art.V2_CORPUS_DIR / "CURRENT"
    pointer.parent.mkdir(parents=True)
    pointer.write_text("20990101T000000Z-aaaaaa", encoding="utf-8")
    with pytest.raises(art.ArtifactError, match="CURRENT exists with different content"):
        restore(v2, clean)
    assert pointer.read_text(encoding="utf-8") == "20990101T000000Z-aaaaaa"
    assert sorted(p.name for p in pointer.parent.iterdir() if p.name != corpus.LOCK_NAME) == ["CURRENT"]  # nothing else
    restore(v2, clean, force=True)
    assert pointer.read_text(encoding="utf-8").strip() == v2.generation
    assert verify(clean) is True


# --- verify --pinecone ------------------------------------------------------------------------------

def test_verify_pinecone_runs_the_upload_checks_with_the_recorded_embeddings(v2):
    snap(v2)
    assert verify(v2.repo, check_pinecone=True, client=v2.pc, verify_options=FAST) is True


def test_verify_pinecone_in_a_clean_checkout_embeds_the_checked_records_afresh(v2):
    snap(v2)
    clean = clean_checkout(v2)
    restore(v2, clean)
    encoder = FakeEncoder()
    assert verify(clean, check_pinecone=True, client=v2.pc, encoder=encoder, verify_options=FAST) is True
    assert encoder.encoded > 0                                    # no recorded embeddings there


@pytest.mark.parametrize("where", ["repo", "clean"])
def test_verify_pinecone_fails_on_a_damaged_remote_record(v2, where):
    snap(v2)
    root = v2.repo
    if where == "clean":
        root = clean_checkout(v2)
        restore(v2, root)
    data = v2.pc.index().data[""]
    target = sorted(data)[0]
    values, meta, sent = data[target]
    data[target] = (-values, meta, sent)
    assert verify(root, check_pinecone=True, client=v2.pc, encoder=FakeEncoder(), verify_options=FAST) is False


def test_the_cli_picks_the_v2_layout_for_a_version_named_v2(v2):
    assert art.main(["--root", str(v2.repo), "snapshot", "--version", "v2"]) == 0
    assert pinned(v2)["kind"] == "v2"
    assert art.main(["--root", str(v2.repo), "verify", "--version", "v2"]) == 0


# --- review of Stage D, round 1 --------------------------------------------------------------------

def test_a_forced_restore_through_a_junction_never_writes_into_v1(v2):
    # P1: a v2 BM25 folder linked to v1's index resolved inside the checkout and passed the guard
    snap(v2)
    clean = clean_checkout(v2)
    v1_index = clean / "data" / "index"
    v1_index.mkdir(parents=True)
    (v1_index / "bm25_index.pkl").write_bytes(b"frozen v1 bm25")
    bm25_folder = art.Path(pinned(v2)["layout"]["bm25_index"]).parent
    link_folder(v1_index, clean / bm25_folder)
    with pytest.raises(art.ArtifactError, match="is a link"):
        restore(v2, clean, force=True)
    assert (v1_index / "bm25_index.pkl").read_bytes() == b"frozen v1 bm25"
    assert sorted(p.name for p in v1_index.iterdir()) == ["bm25_index.pkl"]


@pytest.mark.parametrize("rel", ["data/index/bm25_index.pkl", "data/paperpilot.db", "data/chunks/chunks_child.json",
                                 "data/embeddings/x.json", "data/other/x.json", "data/index_v2/../index/x.pkl"])
def test_a_v2_restore_accepts_only_v2_paths(tmp_path, rel):
    with pytest.raises(art.ArtifactError, match="not a v2 path|unsafe path"):
        art._destination(tmp_path, rel, "v2")


def test_a_snapshot_refuses_a_database_built_from_another_enriched_file(world, tmp_path):
    # P2: after a citation update and a verified re-upload, the old database passed the checks
    embed(world)
    build_db(world)
    bm25_index.build_bm25_index(world.layout, **world.checks)
    pc = FakePinecone()
    upload(world, pc)
    change_citation(world)                      # the enriched file changes ...
    upload(world, pc)                           # ... and the upload is redone and verified; the database isn't
    world.repo = lay_out(world, tmp_path / "repo")
    with pytest.raises(art.ArtifactError, match="don't match"):
        snap(world)
    build_db(world)                             # rebuilt from the same enriched file: accepted
    shutil.rmtree(world.repo)
    world.repo = lay_out(world, tmp_path / "repo")
    snap(world)


def test_the_structure_check_refuses_an_upload_made_from_other_embeddings(v2):
    path = v2.repo / art.V2_INDEX_DIR / "build.json"
    build = json.loads(path.read_text(encoding="utf-8"))
    some = next(iter(build["stages"]["pinecone"]["inputs"]["embeddings"]))
    build["stages"]["pinecone"]["inputs"]["embeddings"][some] = "0" * 64
    path.write_text(json.dumps(build, indent=2), encoding="utf-8")
    assert _structure(v2) is False


@pytest.mark.parametrize("damage", ["one ID swapped for an unrelated one", "one fingerprint changed"])
def test_the_structure_check_compares_the_exact_logged_ids_and_their_fingerprints(v2, damage, capsys):
    # P2: a missing ID and an unrelated one cancelled out in a count
    conn = sqlite3.connect(v2.repo / art.v2_layout(v2.repo)["upload_log"])
    with conn:
        if damage.startswith("one ID"):
            conn.execute("UPDATE uploads SET record_id = '2401.09999::abstract' WHERE rowid = 1")
        else:
            conn.execute("UPDATE uploads SET fingerprint = 'f' || substr(fingerprint, 2) WHERE rowid = 1")
    conn.close()
    capsys.readouterr()
    assert _structure(v2) is False
    failed = [line for line in capsys.readouterr().out.splitlines() if "[FAIL]" in line]
    meant = "holds exactly" if damage.startswith("one ID") else "records digest"
    assert any(meant in line for line in failed)          # the check meant for it, not only another one


@pytest.mark.parametrize("lock", art.V2_LOCKS)
def test_a_v2_restore_is_refused_while_a_build_or_publication_holds_its_lock(v2, lock):
    # P2: the restore replaced files a running build or publication was using
    from src.fileutils import exclusive_lock
    snap(v2)
    clean = clean_checkout(v2)
    with exclusive_lock(clean / lock):
        with pytest.raises(art.ArtifactError, match="is running"):
            restore(v2, clean)
    assert not (clean / art.V2_CORPUS_DIR / "CURRENT").exists()
    assert not any(p.is_file() and p.suffix != ".lock" and p.name != corpus.LOCK_NAME
                   for p in (clean / "data").rglob("*") if "manifests" not in p.parts)


# --- the parent BM25 (plan 3.9) --------------------------------------------------------------------

@pytest.fixture
def v2p(world, tmp_path):
    """As v2, with the parent BM25 stage recorded beside the child BM25."""
    embed(world)
    build_db(world)
    bm25_index.build_bm25_index(world.layout, **world.checks)
    bm25_index.build_parent_bm25_index(world.layout, **world.checks)
    pc = FakePinecone()
    upload(world, pc)
    world.repo, world.pc = lay_out(world, tmp_path / "repo"), pc
    return world


def test_a_build_without_the_parent_bm25_has_no_parent_roles(v2):
    assert not set(art.OPTIONAL_STAGE_ROLES) & set(art.v2_layout(v2.repo))


def test_a_snapshot_pins_the_parent_bm25_and_a_clean_restore_verifies(v2p):
    layout = art.v2_layout(v2p.repo)
    assert layout["bm25_parent_index"].startswith(f"{art.V2_INDEX_DIR}/bm25_parent/v-")
    assert layout["bm25_parent_ids"].endswith("/bm25_chunk_ids.json")
    assert layout["bm25_index"].startswith(f"{art.V2_INDEX_DIR}/bm25/v-")      # the child BM25 stays
    snap(v2p)
    assert {"bm25_parent_index", "bm25_parent_ids"} <= set(pinned(v2p)["layout"])
    assert verify(v2p.repo) is True
    clean = clean_checkout(v2p)
    restore(v2p, clean)
    assert verify(clean) is True
    assert (clean / layout["bm25_parent_index"]).read_bytes() == (v2p.repo / layout["bm25_parent_index"]).read_bytes()


@pytest.mark.parametrize("role", sorted(art.OPTIONAL_STAGE_ROLES))
def test_verify_fails_when_a_parent_bm25_file_is_missing(v2p, role):
    snap(v2p)
    (v2p.repo / pinned(v2p)["layout"][role]).unlink()
    assert verify(v2p.repo) is False


@pytest.mark.parametrize("damage", ["reordered", "other terms"])
def test_the_structure_check_catches_a_parent_bm25_that_disagrees_with_the_parents(v2p, damage, capsys):
    import pickle
    from rank_bm25 import BM25Okapi
    from src.retrieval.retriever_utils import tokenize
    layout = art.v2_layout(v2p.repo)
    parents = json.loads((v2p.repo / layout["parent_chunks"]).read_text(encoding="utf-8"))
    texts = [p["text"] for p in parents]
    texts = texts[::-1] if damage == "reordered" else [t + " unrelatedterm" for t in texts]
    path = v2p.repo / layout["bm25_parent_index"]
    path.write_bytes(pickle.dumps(BM25Okapi([tokenize(t) for t in texts])))
    if damage == "reordered":   # also the IDs, so only the per-document term check can catch it
        ids_path = v2p.repo / layout["bm25_parent_ids"]
        ids_path.write_text(json.dumps([p["chunk_id"] for p in parents][::-1]), encoding="utf-8")
    build_path = v2p.repo / art.V2_INDEX_DIR / "build.json"     # as a faulty build would have recorded it
    build = json.loads(build_path.read_text(encoding="utf-8"))
    outputs = build["stages"]["bm25_parent"]["outputs"]
    for role in art.OPTIONAL_STAGE_ROLES:
        outputs[art.Path(layout[role]).relative_to(art.V2_INDEX_DIR).as_posix()] = art._sha256_file(v2p.repo / layout[role])
    build_path.write_text(json.dumps(build, indent=2), encoding="utf-8")
    assert _structure(v2p) is False
    out = capsys.readouterr().out
    assert "[FAIL] parent BM25" in out and "[FAIL] BM25" not in out             # the child BM25 check still passes


@pytest.mark.parametrize("left_out", sorted(art.OPTIONAL_STAGE_ROLES))
def test_a_layout_with_only_one_parent_bm25_file_fails_without_an_error(v2p, left_out, capsys):
    # review of 3.9: the index without its ID list raised KeyError; the ID list alone skipped the check
    layout = {role: rel for role, rel in art.v2_layout(v2p.repo).items() if role != left_out}
    rep = art._Report()
    art.check_structure_v2(v2p.repo, layout, rep)
    assert rep.ok is False
    assert f"[FAIL] the layout lists both parent BM25 files (missing: ['{left_out}'])" in capsys.readouterr().out


def test_a_layout_that_leaves_out_a_recorded_parent_bm25_fails(v2p):
    layout = {role: rel for role, rel in art.v2_layout(v2p.repo).items() if role not in art.OPTIONAL_STAGE_ROLES}
    rep = art._Report()
    art.check_structure_v2(v2p.repo, layout, rep)
    assert rep.ok is False
