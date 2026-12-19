"""
Data artifact snapshots: freeze, restore and verify the files the retriever needs.

Git doesn't track the large generated files (BM25 index, chunks). This script:
  snapshot  packs one index version into a checksummed zip and pins its identity in git
  restore   unpacks a bundle into a checkout, after checking it against the pinned identity
  verify    proves a checkout's artifacts are complete, unmodified and consistent with each other

    python -m scripts.artifacts snapshot --version v1
    python -m scripts.artifacts snapshot --version v2            # the v2 layout (plan 2.5)
    python -m scripts.artifacts restore --bundle data/snapshots/paperpilot-v1-artifacts.zip
    python -m scripts.artifacts verify --version v1 [--pinecone]

Where a version's identity lives:
  data/snapshots/paperpilot-<version>-artifacts.zip    the bundle (large, git-ignored)
  data/manifests/paperpilot-<version>-artifacts.json   pinned manifest (small, TRACKED IN GIT):
                                                       SHA-256 of every file and of the bundle
Checksums inside a zip only prove the zip agrees with itself. The pinned manifest in git is
independent of the bundle, so a restored bundle (especially the BM25 pickle) is checked
against the frozen identity before anything is unpickled.

Publishing a version (snapshot):
  - A version is PUBLISHED once its pinned manifest exists. The pin is the commit point.
  - Published versions are immutable: snapshot never reuses or overwrites one.
  - Each version is reserved with an exclusive OS-level lock while it's being written. The OS
    releases the lock if the process dies, so a crash can't leave the version stuck, and a
    second concurrent writer fails immediately.
  - The bundle is written to a uniquely named temporary file, re-checked, then moved into place.
  - If a run is interrupted after the bundle is in place but before the pin is written,
    rerunning snapshot adopts that bundle when it exactly matches the current artifacts.
    Otherwise it refuses, unless --discard-incomplete is given, which moves the unpinned
    bundle aside (it is never deleted).

Not included: data/embeddings (about 1 GB). The vectors live in the Pinecone index named in
the manifest, and they're only needed to re-upsert.

The v2 layout (plan 2.5). Its files have no fixed paths: they are read from the checkout,
from the generation data/corpus/CURRENT names and the versions data/index_v2/build.json
records (see v2_layout):
  - the generation's folder: its chunk files, source record, reports and generation.json;
  - the v2 BM25 files, database and verified Pinecone upload report, and build.json;
  - the parent BM25 files (plan 3.9), whenever build.json records that stage: verify then checks
    them against the parent chunks (document i = parent i's terms), as it checks the child BM25;
  - the enriched paper file and the upload log (so a restored checkout can verify the
    remote metadata and resumes an upload instead of sending everything again);
  - CURRENT itself. A restore writes it, and build.json, last, then checks that CURRENT
    resolves to the bundled generation with every hash matching. A CURRENT naming another
    generation is refused unless --force: without CURRENT, readers fall back to v1.
The embeddings (about 370 MB) are left out, with their SHA-256 pinned (D3). A v2 snapshot
needs the verified Pinecone upload recorded, and holds the build and publication locks
while it reads. verify --pinecone checks the remote index as the upload does (2.2): the full
ID set, a sample and self-queries; without the embeddings, the records checked are
embedded afresh with the pinned encoder.
"""
import argparse
import hashlib
import json
import os
import pickle
import sqlite3
import sys
import tempfile
import zipfile
from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.config import BASE_DIR, CHUNKS_DIR, CORPUS_DIR, DB_PATH, EMBEDDINGS_DIR, ENRICHED_FILE, INDEX_DIR, \
    PINECONE_INDEX, V2_INDEX
from src.fileutils import LockHeld, exclusive_lock, unique_partial, write_text_atomic
from src.ingestion import corpus
from src.ingestion.ids import get_parent_id_from_child
from src.retrieval.retriever_utils import tokenize

# Role -> path relative to the repo root, for the v1 layout. Plan item 2.5 adds the v2 layout.
V1_LAYOUT = {
    "bm25_index": "data/index/bm25_index.pkl",
    "bm25_ids": "data/index/bm25_chunk_ids.json",
    "child_chunks": "data/chunks/chunks_child.json",
    "parent_chunks": "data/chunks/chunks_parent.json",
    "abstract_chunks": "data/chunks/chunks_abstract.json",
    "validation_report": "data/chunks/validation_report.json",
    "db": "data/paperpilot.db",
}
MANIFEST_NAME = "MANIFEST.json"
KINDS = ("v1", "v2")

# The v2 layout's folders, relative to the repo root, and the roles in them (plan 2.5).
V2_CORPUS_DIR = CORPUS_DIR.relative_to(BASE_DIR).as_posix()        # data/corpus
V2_INDEX_DIR = V2_INDEX.root.relative_to(BASE_DIR).as_posix()     # data/index_v2
V2_ENRICHED = ENRICHED_FILE.relative_to(BASE_DIR).as_posix()
GENERATION_ROLES = {"child_chunks": corpus.CHUNK_FILES["child"], "parent_chunks": corpus.CHUNK_FILES["parent"],
                    "abstract_chunks": corpus.CHUNK_FILES["abstract"], "source_sections": corpus.SOURCE_FILE,
                    "ingestion_report": corpus.REPORT_FILE, "validation_report": corpus.VALIDATION_FILE,
                    "generation_manifest": corpus.GENERATION_FILE}
STAGE_ROLES = {"bm25_index": ("bm25", "bm25_index.pkl"), "bm25_ids": ("bm25", "bm25_chunk_ids.json"),
               "db": ("database", "paperpilot_v2.db"), "pinecone_report": ("pinecone", "upload_report.json")}
# Plan 3.9: included whenever build.json records the stage (a snapshot made before it has none)
OPTIONAL_STAGE_ROLES = {"bm25_parent_index": ("bm25_parent", "bm25_index.pkl"),
                        "bm25_parent_ids": ("bm25_parent", "bm25_chunk_ids.json")}
POINTER_ROLES = ("build_manifest", "corpus_pointer")   # restored last: they switch to the files before them
V1_PATHS = tuple(p.relative_to(BASE_DIR).as_posix() for p in (CHUNKS_DIR, INDEX_DIR, EMBEDDINGS_DIR, DB_PATH))
V2_LOCKS = (f"{V2_INDEX_DIR}/.build.lock", f"{V2_CORPUS_DIR}/{corpus.LOCK_NAME}")   # always taken in this order


class ArtifactError(Exception):
    """A snapshot or restore that must not go ahead."""


def _read_build(root: Path) -> tuple[str, dict]:
    """(the generation CURRENT names, build.json), refused unless build.json was built from it."""
    pointer = root / V2_CORPUS_DIR / corpus.POINTER_NAME
    build_file = root / V2_INDEX_DIR / "build.json"
    if not pointer.is_file():
        raise ArtifactError(f"no published v2 corpus: {pointer} is missing")
    if not build_file.is_file():
        raise ArtifactError(f"nothing has been built in {build_file.parent}: no build.json")
    generation = pointer.read_text(encoding="utf-8").strip()
    build = json.loads(build_file.read_text(encoding="utf-8"))
    built_from = (build.get("corpus") or {}).get("generation")
    if built_from != generation:
        raise ArtifactError(f"build.json was built from generation {built_from!r}, but CURRENT names {generation!r}")
    return generation, build


def v2_layout(root: Path) -> dict:
    """Role -> path of every v2 file in the bundle, as the checkout stands: the generation CURRENT
    names and the versions build.json records. Refused unless every stage, the verified
    Pinecone upload included, is recorded."""
    generation, build = _read_build(root)
    layout = {role: f"{V2_CORPUS_DIR}/{generation}/{name}" for role, name in GENERATION_ROLES.items()}
    for role, (stage, name) in STAGE_ROLES.items():
        record = build.get("stages", {}).get(stage)
        if record is None or "folder" not in record:
            raise ArtifactError(f"stage {stage!r} isn't recorded in build.json; finish the v2 build "
                                f"(the verified Pinecone upload included) first")
        rel = f"{record['folder']}/{name}"
        if rel not in record["outputs"]:
            raise ArtifactError(f"stage {stage!r} recorded no file {name!r}")
        layout[role] = f"{V2_INDEX_DIR}/{rel}"
    for role, (stage, name) in OPTIONAL_STAGE_ROLES.items():
        record = build.get("stages", {}).get(stage)
        if record is None:
            continue
        rel = f"{record.get('folder')}/{name}"
        if "folder" not in record or rel not in record["outputs"]:
            raise ArtifactError(f"stage {stage!r} is recorded without its file {name!r}; build it again")
        layout[role] = f"{V2_INDEX_DIR}/{rel}"
    layout.update(enriched=V2_ENRICHED, upload_log=f"{V2_INDEX_DIR}/upload_log.sqlite",
                  build_manifest=f"{V2_INDEX_DIR}/build.json",
                  corpus_pointer=f"{V2_CORPUS_DIR}/{corpus.POINTER_NAME}")
    return layout


def v2_excluded(root: Path) -> dict:
    """The embeddings stage's files, left out of the bundle with their SHA-256 pinned (D3)."""
    record = _read_build(root)[1]["stages"].get("embeddings")
    if record is None:
        raise ArtifactError("stage 'embeddings' isn't recorded in build.json")
    return {f"{V2_INDEX_DIR}/{rel}": {"sha256": digest} for rel, digest in record["outputs"].items()}


def bundle_path(root: Path, version: str) -> Path:
    return root / "data" / "snapshots" / f"paperpilot-{version}-artifacts.zip"


def pinned_path(root: Path, version: str) -> Path:
    return root / "data" / "manifests" / f"paperpilot-{version}-artifacts.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _sha256_member(zf: zipfile.ZipFile, name: str) -> str:
    h = hashlib.sha256()
    with zf.open(name) as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


_unique_partial = unique_partial        # shared helpers (src/fileutils.py); names kept for the tests
_write_text_atomic = write_text_atomic


class _Report:
    def __init__(self):
        self.ok = True

    def check(self, passed: bool, msg: str) -> bool:
        self.ok = self.ok and bool(passed)
        print(f"  [{'OK' if passed else 'FAIL'}] {msg}")
        return bool(passed)


# ----------------------------------------------------------------------------- content checks
def check_structure(root: Path, layout: dict, pinecone_index: str, rep: _Report) -> dict:
    """
    BM25 index <-> BM25 id list <-> child chunks <-> SQLite. Loads the BM25 pickle, so
    callers must confirm its digest first (verify) or own the files (snapshot).
    Returns the upsert-log counts per chunk type.
    """
    p = {role: root / rel for role, rel in layout.items()}
    ids = _check_bm25(p, rep)

    conn = sqlite3.connect(p["db"])
    try:
        parents = {r[0] for r in conn.execute("SELECT chunk_id FROM parent_chunks")}
        upserted = dict(conn.execute(
            "SELECT chunk_type, COUNT(*) FROM upserted_chunks WHERE pinecone_index = ? GROUP BY chunk_type",
            (pinecone_index,),
        ).fetchall())
    finally:
        conn.close()
    missing = sum(1 for cid in ids if get_parent_id_from_child(cid) not in parents)
    rep.check(missing == 0, f"every BM25 child has its parent in SQLite (missing: {missing})")
    rep.check(upserted.get("child", 0) == len(ids),
              f"SQLite upsert log for '{pinecone_index}' has the same {len(ids)} children "
              f"(log: {upserted.get('child', 0)})")
    return upserted


def _check_bm25(p: dict, rep: _Report, kind: str = "child", index_role: str = "bm25_index",
                ids_role: str = "bm25_ids") -> list[str]:
    """BM25 index <-> BM25 id list <-> its chunks (the child chunks in both layouts; the parent
    chunks for the v2 parent BM25, plan 3.9). Returns the id list."""
    label = "BM25" if kind == "child" else f"{kind} BM25"
    ids = json.loads(p[ids_role].read_text(encoding="utf-8"))
    rep.check(len(ids) == len(set(ids)), f"{label} ids are unique ({len(ids)})")

    chunks = json.loads(p[f"{kind}_chunks"].read_text(encoding="utf-8"))
    rep.check([c["chunk_id"] for c in chunks] == ids,
              f"{label} id list equals the {kind} chunk ids, in the same order")

    with open(p[index_role], "rb") as f:
        bm25 = pickle.load(f)  # noqa: S301 - only reached for trusted, digest-checked files
    doc_freqs = list(getattr(bm25, "doc_freqs", []))
    corpus_size = getattr(bm25, "corpus_size", None)
    sizes_ok = rep.check(corpus_size == len(ids) == len(doc_freqs),
                         f"{label} index holds {corpus_size} documents (id list: {len(ids)})")
    if sizes_ok and len(chunks) == len(doc_freqs):
        # BM25 stores each document's term frequencies. They must equal the tokenized text of
        # the chunk at the same position: same words with the same counts, not just
        # the same number of tokens.
        mismatched = sum(1 for c, freqs in zip(chunks, doc_freqs) if Counter(tokenize(c["text"])) != freqs)
        rep.check(mismatched == 0,
                  f"{label} document i has exactly the terms of {kind} chunk i (mismatches: {mismatched})")
    return ids


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def check_structure_v2(root: Path, layout: dict, rep: _Report) -> int:
    """
    The v2 files against each other: BM25 <-> child chunks (as v1); SQLite's parent, child and
    abstract tables <-> the chunk files, in order; build.json <-> the generation CURRENT names
    and the files it recorded; the verified upload <-> every chunk, the enriched file and the
    upload log. Loads the BM25 pickle (see check_structure). Returns the expected vector count.
    """
    p = {role: root / rel for role, rel in layout.items()}
    ids = _check_bm25(p, rep)
    listed = [role for role in OPTIONAL_STAGE_ROLES if role in layout]   # plan 3.9
    if listed:   # both files or neither: check the pair before using it (review of 3.9)
        missing = [role for role in OPTIONAL_STAGE_ROLES if role not in layout]
        if rep.check(not missing, f"the layout lists both parent BM25 files (missing: {missing or 'none'})"):
            _check_bm25(p, rep, "parent", "bm25_parent_index", "bm25_parent_ids")
    load = lambda role: json.loads(p[role].read_text(encoding="utf-8"))   # noqa: E731
    parents, abstracts = load("parent_chunks"), load("abstract_chunks")

    conn = _read_only(p["db"])
    try:
        db_parents = {r[0] for r in conn.execute("SELECT chunk_id FROM parent_chunks")}
        db_children = [r[0] for r in conn.execute("SELECT chunk_id FROM child_chunks ORDER BY row_index")]
        db_abstracts = [r[0] for r in conn.execute("SELECT chunk_id FROM abstract_chunks ORDER BY row_index")]
    finally:
        conn.close()
    rep.check(db_parents == {c["chunk_id"] for c in parents},
              f"SQLite parent_chunks equal the {len(parents)} parent chunks")
    rep.check(db_children == ids, f"SQLite child_chunks equal the {len(ids)} child chunks, in order")
    rep.check(db_abstracts == [c["chunk_id"] for c in abstracts],
              f"SQLite abstract_chunks equal the {len(abstracts)} abstract chunks, in order")
    missing = sum(1 for cid in ids if get_parent_id_from_child(cid) not in db_parents)
    rep.check(missing == 0, f"every child has its parent in SQLite (missing: {missing})")

    generation = p["corpus_pointer"].read_text(encoding="utf-8").strip()
    gen_dir = p["generation_manifest"].parent
    try:
        published = corpus.check_generation(gen_dir, verify_hashes=True)["files"]
        gen_ok = gen_dir.name == generation
    except corpus.CorpusError as e:
        published, gen_ok = {}, rep.check(False, f"the generation CURRENT names is complete ({e})")
    build = load("build_manifest")
    chunk_hashes = {name: (published.get(name) or {}).get("sha256") for name in corpus.CHUNK_FILES.values()}
    rep.check(gen_ok and build.get("corpus") == {"generation": generation, "files": chunk_hashes},
              f"build.json was built from generation {generation}, the one CURRENT names, with its chunk files")
    optional = {role: sn for role, sn in OPTIONAL_STAGE_ROLES.items() if role in layout}
    for role, (stage, name) in {**STAGE_ROLES, **optional}.items():
        rel = Path(layout[role]).relative_to(V2_INDEX_DIR).as_posix()
        recorded = build["stages"].get(stage, {}).get("outputs", {}).get(rel)
        rep.check(recorded == _sha256_file(p[role]), f"{layout[role]} is the version build.json recorded")
    for role, (stage, name) in OPTIONAL_STAGE_ROLES.items():   # a recorded stage can't be left out
        if stage in build["stages"]:
            rep.check(role in layout, f"build.json records stage {stage!r}, and its {name} is in the layout")

    expected_ids = ids + [c["chunk_id"] for c in abstracts]     # the upload's record order: children, abstracts
    expected = len(expected_ids)
    report = load("pinecone_report")
    stages = build["stages"]
    inputs = stages.get("pinecone", {}).get("inputs", {})
    rep.check(report.get("records") == expected and inputs.get("records") == expected,
              f"the verified upload covered all {expected} chunks (report: {report.get('records')})")

    # provenance (review of Stage D): the database and the upload were built from the files being pinned
    enriched = _sha256_file(p["enriched"])
    db_inputs = stages.get("database", {}).get("inputs", {})
    conn = _read_only(p["db"])
    try:
        info = dict(conn.execute("SELECT key, value FROM build_info").fetchall())
    finally:
        conn.close()
    rep.check(inputs.get("enriched_sha256") == enriched == db_inputs.get("enriched_sha256")
              == info.get("enriched_sha256"),
              "the database and the verified upload were both built from the bundled enriched file")
    embeddings = stages.get("embeddings", {}).get("outputs")
    report_rel = next((rel for rel in embeddings or {} if rel.endswith("/embeddings_report.json")), None)
    rep.check(embeddings is not None and inputs.get("embeddings") == embeddings
              and db_inputs.get("embeddings_report_sha256") == embeddings.get(report_rel),
              "the verified upload and the database used the embeddings being pinned")

    destination = report.get("destination") or [None, None, None]
    conn = _read_only(p["upload_log"])
    try:
        logged = dict(conn.execute("SELECT record_id, fingerprint FROM uploads WHERE index_name = ? AND host = ? "
                                   "AND namespace = ? AND status = 'uploaded'", tuple(destination)).fetchall())
    finally:
        conn.close()
    missing, extra = set(expected_ids) - set(logged), set(logged) - set(expected_ids)
    rep.check(not missing and not extra,
              f"the upload log holds exactly the {expected} records as uploaded (missing: {len(missing)}, "
              f"extra: {len(extra)})")
    digest = hashlib.sha256("\n".join(logged.get(i, "") for i in expected_ids).encode("utf-8")).hexdigest()
    rep.check(digest == inputs.get("records_sha256"),
              "the upload log's fingerprints, in record order, match the verified upload's records digest")
    return expected


# ----------------------------------------------------------------------------- verify
def verify(version: str, root: Path = BASE_DIR, check_pinecone: bool = False, client=None, encoder=None,
           verify_options: dict | None = None) -> bool:
    """True only if every pinned file is present, unmodified, and consistent with the others."""
    rep = _Report()
    pin_file = pinned_path(root, version)
    if not rep.check(pin_file.exists(), f"pinned manifest for '{version}' exists ({pin_file.name})"):
        print("VERIFY: FAIL")
        return False
    pinned = json.loads(pin_file.read_text(encoding="utf-8"))
    rep.check(set(pinned["files"]) == set(pinned["layout"].values()),
              "pinned manifest covers every file in the layout")

    files_ok = True
    for rel, meta in pinned["files"].items():
        f = root / rel
        if not f.exists():
            files_ok = rep.check(False, f"{rel} is present") and files_ok
            continue
        files_ok = rep.check(_sha256_file(f) == meta["sha256"], f"{rel} matches the pinned SHA-256") and files_ok
    if not (files_ok and rep.ok):
        print("  Content checks skipped: files are missing or modified "
              "(the BM25 pickle is only loaded after its digest is verified).")
        print("VERIFY: FAIL")
        return False

    if pinned.get("kind", "v1") == "v2":
        expected = check_structure_v2(root, pinned["layout"], rep)
        if check_pinecone and rep.ok:
            _verify_pinecone_v2(root, pinned, expected, rep, client, encoder, verify_options)
        print("VERIFY:", "PASS" if rep.ok else "FAIL")
        return rep.ok

    upserted = check_structure(root, pinned["layout"], pinned["pinecone_index"], rep)

    if check_pinecone:
        from pinecone import Pinecone

        from src.config import PINECONE_API_KEY

        index = pinned["pinecone_index"]
        total = Pinecone(api_key=PINECONE_API_KEY).Index(index).describe_index_stats().total_vector_count
        expected = sum(upserted.values())
        rep.check(total == expected, f"Pinecone '{index}' holds {total} vectors (upsert log: {expected})")

    print("VERIFY:", "PASS" if rep.ok else "FAIL")
    return rep.ok


def _verify_pinecone_v2(root: Path, pinned: dict, expected: int, rep: _Report, client, encoder,
                        verify_options: dict | None) -> None:
    """The upload's own remote checks (plan 2.2), against the pinned files. The recorded
    embeddings are used when present and unmodified; otherwise the records checked are
    embedded afresh (cosine >= 0.9999 across machines, D3)."""
    import numpy as np

    from src.retrieval import embedder, pinecone_store

    layout = pinned["layout"]
    load = lambda role: json.loads((root / layout[role]).read_text(encoding="utf-8"))   # noqa: E731
    chunks = {"child": load("child_chunks"), "abstract": load("abstract_chunks")}
    records = pinecone_store.corpus_records(chunks, (root / layout["enriched"]).read_bytes())
    build = load("build_manifest")
    dim = build["stages"]["embeddings"]["inputs"]["encoder"]["dim"]

    excluded = pinned.get("excluded", {})
    present = bool(excluded) and all((root / rel).is_file() and _sha256_file(root / rel) == meta["sha256"]
                                     for rel, meta in excluded.items())
    embed = None
    if present:
        folder = build["stages"]["embeddings"]["folder"]
        vectors = {}
        for kind in embedder.KINDS:
            base = root / V2_INDEX_DIR / folder
            ids = json.loads((base / embedder.ids_name(kind)).read_text(encoding="utf-8"))
            vectors.update(zip(ids, np.load(base / embedder.vectors_name(kind), allow_pickle=False)))
        records = [pinecone_store.replace(r, vector=vectors[r.id]) for r in records]
        print("  [INFO] using the recorded embeddings (their SHA-256 matches the pinned one)")
    else:
        text_of = {c["chunk_id"]: c["text"] for kind in embedder.KINDS for c in chunks[kind]}
        state = {"encoder": encoder}

        def embed(recs):
            if state["encoder"] is None:
                state["encoder"] = embedder.BGEEncoder()
            return embedder.encode_block(state["encoder"], [text_of[r.id] for r in recs])
        print("  [INFO] no recorded embeddings here: the records checked are embedded afresh")

    pc = client if client is not None else pinecone_store._real_client()
    name = pinned["pinecone_index"]
    description = pinecone_store.describe(pc, name)
    if not rep.check(description is not None, f"Pinecone index '{name}' exists"):
        return
    problems = pinecone_store.settings_problems(description, dim)
    rep.check(not problems, f"'{name}' has the v2 settings{': ' + '; '.join(problems) if problems else ''}")
    passed, _ = pinecone_store.verify_remote(pc.Index(host=description["host"]), records, embed=embed,
                                             **(verify_options or {}))
    rep.check(passed, f"Pinecone '{name}': the full ID set ({expected}), the sample and the self-queries pass")


# ----------------------------------------------------------------------------- snapshot
def _write_zip(path: Path, root: Path, manifest: dict) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in manifest["files"]:
            zf.write(root / rel, rel)
        zf.writestr(MANIFEST_NAME, json.dumps(manifest, indent=2))


def _check_zip(path: Path, files: dict) -> None:
    with zipfile.ZipFile(path) as zf:
        if zf.testzip() is not None:
            raise ArtifactError("Freshly written bundle is corrupt")
        for rel, meta in files.items():
            if _sha256_member(zf, rel) != meta["sha256"]:
                raise ArtifactError(f"Freshly written bundle has the wrong content for {rel}")


def lock_path(root: Path, version: str) -> Path:
    return root / "data" / "snapshots" / f".paperpilot-{version}.lock"


@contextmanager
def _version_lock(path: Path):
    """
    Exclusive, non-blocking, OS-level lock reserving one version for one writer.
    The OS releases it when the process exits, even after a crash, so it can't go stale.
    """
    with ExitStack() as stack:
        try:
            stack.enter_context(exclusive_lock(path))
        except LockHeld:
            raise ArtifactError(f"Another snapshot of this version is in progress (lock: {path.name}).") from None
        yield


def _adopt_unpinned(bundle: Path, version: str, files: dict):
    """
    Return the manifest of a bundle left by an interrupted publication (in place but never
    pinned) if it is complete and holds exactly `files`; otherwise None.
    """
    try:
        with zipfile.ZipFile(bundle) as zf:
            if zf.testzip() is not None:
                return None
            inner = json.loads(zf.read(MANIFEST_NAME))
            if inner.get("version") != version or inner.get("files") != files:
                return None
            if any(_sha256_member(zf, rel) != meta["sha256"] for rel, meta in files.items()):
                return None
        return inner
    except (zipfile.BadZipFile, KeyError, ValueError):
        return None


def _pin(bundle: Path, manifest: dict, pin_file: Path) -> None:
    """Write the pinned manifest: the commit point that publishes a version."""
    if pin_file.exists():
        raise ArtifactError(f"{pin_file.name} already exists; a published version is never overwritten.")
    pinned = {**manifest, "bundle": {"file": bundle.name, "sha256": _sha256_file(bundle),
                                     "bytes": bundle.stat().st_size}}
    _write_text_atomic(pin_file, json.dumps(pinned, indent=2) + "\n")


def snapshot(version: str, note: str = "", root: Path = BASE_DIR, layout: dict = V1_LAYOUT,
             pinecone_index: str = PINECONE_INDEX, discard_incomplete: bool = False, kind: str = "v1") -> Path:
    """Pack and pin a new version. kind "v2" takes its layout from the checkout (v2_layout),
    while holding the v2 build lock and the corpus publication lock, so nothing it reads changes."""
    if kind not in KINDS:
        raise ArtifactError(f"unknown layout {kind!r}; choose one of {KINDS}")
    if kind == "v1":
        return _snapshot(version, note, root, layout, pinecone_index, discard_incomplete, kind)
    with _v2_locks(root, create=False):
        layout = v2_layout(root)
        return _snapshot(version, note, root, layout, _read_build(root)[1]["pinecone_index"], discard_incomplete,
                         kind, extra={"generation": _read_build(root)[0], "excluded": v2_excluded(root)})


@contextmanager
def _v2_locks(root: Path, create: bool):
    """The v2 build lock, then the corpus publication lock (one order everywhere): no build,
    upload or publication can change the v2 files meanwhile. With create (a restore into a clean
    checkout), their folders are made first, through no link."""
    with ExitStack() as stack:
        for rel in V2_LOCKS:
            lock = root / rel
            if create:
                _destination(root, rel, "v2")
            elif not lock.parent.is_dir():
                raise ArtifactError(f"{lock.parent} doesn't exist; build v2 first")
            try:
                stack.enter_context(exclusive_lock(lock))
            except LockHeld:
                raise ArtifactError(f"a v2 build, upload or publication is running ({lock} is locked)") from None
        yield


def _snapshot(version: str, note: str, root: Path, layout: dict, pinecone_index: str, discard_incomplete: bool,
              kind: str, extra: dict | None = None) -> Path:
    bundle, pin_file = bundle_path(root, version), pinned_path(root, version)
    already = ArtifactError(f"Version '{version}' is already published ({pin_file.relative_to(root).as_posix()}). "
                            "Published versions are immutable; choose a new version name.")
    if pin_file.exists():
        raise already
    missing = [rel for rel in layout.values() if not (root / rel).exists()]
    if missing:
        raise ArtifactError(f"Cannot snapshot, missing: {missing}")

    with _version_lock(lock_path(root, version)):
        if pin_file.exists():  # re-check while holding the reservation
            raise already

        print("Checking artifacts before packing...")
        rep = _Report()
        if kind == "v2":
            check_structure_v2(root, layout, rep)
        else:
            check_structure(root, layout, pinecone_index, rep)
        if not rep.ok:
            raise ArtifactError("Refusing to snapshot artifacts that don't match each other.")
        files = {rel: {"sha256": _sha256_file(root / rel), "bytes": (root / rel).stat().st_size}
                 for rel in layout.values()}

        if bundle.exists():  # an earlier run published the bundle but never pinned it
            inner = _adopt_unpinned(bundle, version, files)
            if inner is not None:
                _pin(bundle, inner, pin_file)
                print(f"Recovered an interrupted publication: pinned the existing {bundle.name} "
                      "(it exactly matches the current artifacts).")
                print(f"Pinned {pin_file.relative_to(root).as_posix()}  <- commit this file to git")
                return bundle
            if not discard_incomplete:
                raise ArtifactError(
                    f"An unpinned bundle for '{version}' exists ({bundle.name}) but doesn't match the current "
                    "artifacts. It was never pinned, so nothing can restore from it. Rerun with "
                    "--discard-incomplete to move it aside, or choose a new version name.")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            aside = bundle.with_name(f"{bundle.stem}.unpinned-{stamp}{bundle.suffix}")
            os.replace(bundle, aside)
            print(f"Moved the unpinned bundle aside: {aside.name}")

        manifest = {
            "version": version,
            "kind": kind,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pinecone_index": pinecone_index,
            "note": note,
            "layout": layout,
            "files": files,
            **(extra or {}),
        }
        partial = _unique_partial(bundle)
        try:
            _write_zip(partial, root, manifest)
            _check_zip(partial, files)
            os.replace(partial, bundle)  # move into place only a complete, re-checked bundle
        finally:
            if partial.exists():
                partial.unlink()
        _pin(bundle, manifest, pin_file)  # commit point

    print(f"Wrote {bundle.relative_to(root).as_posix()} ({bundle.stat().st_size / 1e6:.0f} MB)")
    print(f"Pinned {pin_file.relative_to(root).as_posix()}  <- commit this file to git")
    return bundle


# ----------------------------------------------------------------------------- restore
def _destination(root: Path, rel: str, kind: str) -> Path:
    """
    Where `rel` is restored: exactly root/rel, reached through no link (review of Stage D: a
    junction inside data/ resolves inside the checkout yet redirects the write, e.g. a v2 BM25
    folder linked to v1's index). Every level that exists must resolve to itself. For v2, only
    the v2 areas are accepted, never a v1 file or folder.
    """
    parts = Path(rel).parts
    if not rel.startswith("data/") or Path(rel).is_absolute() or ".." in parts:
        raise ArtifactError(f"Refusing unsafe path in bundle: {rel}")
    if kind == "v2":
        in_v2 = rel == V2_ENRICHED or rel.startswith((V2_CORPUS_DIR + "/", V2_INDEX_DIR + "/"))
        in_v1 = any(rel == v1 or rel.startswith(v1 + "/") for v1 in V1_PATHS)
        if not in_v2 or in_v1:
            raise ArtifactError(f"Refusing {rel}: not a v2 path")
    level = root.resolve()
    for part in parts:
        level = level / part
        if os.path.lexists(level) and (os.path.islink(level) or
                                       os.path.normcase(str(level.resolve())) != os.path.normcase(str(level))):
            raise ArtifactError(f"Refusing to restore {rel}: {level} is a link (it would redirect the write)")
    return level


def restore(bundle: Path, root: Path = BASE_DIR, force: bool = False) -> None:
    with zipfile.ZipFile(bundle) as zf:
        inner = json.loads(zf.read(MANIFEST_NAME))
    version = inner["version"]
    pin_file = pinned_path(root, version)
    if not pin_file.exists():
        raise ArtifactError(f"No pinned manifest for '{version}' at {pin_file}; can't confirm this bundle's identity.")
    pinned = json.loads(pin_file.read_text(encoding="utf-8"))
    if _sha256_file(bundle) != pinned["bundle"]["sha256"]:
        raise ArtifactError(f"Bundle doesn't match the pinned identity of '{version}' (SHA-256 differs).")
    if inner["files"] != pinned["files"]:
        raise ArtifactError("Bundle manifest disagrees with the pinned manifest.")
    kind = pinned.get("kind", "v1")
    print(f"Bundle '{version}' matches its pinned identity (Pinecone index '{pinned['pinecone_index']}')")
    configured = V2_INDEX.pinecone_index if kind == "v2" else PINECONE_INDEX
    if pinned["pinecone_index"] != configured:
        print(f"  WARNING: this checkout is configured for Pinecone index '{configured}'")
    last = {pinned["layout"][role] for role in POINTER_ROLES if role in pinned["layout"]}
    order = sorted(pinned["files"].items(), key=lambda item: item[0] in last)   # the pointers last

    with ExitStack() as stack:
        if kind == "v2":                          # as the snapshot: no build or publication meanwhile
            stack.enter_context(_v2_locks(root, create=True))
        _restore_files(bundle, root, pinned, order, kind, force)
        if kind == "v2":   # CURRENT must now resolve to the bundled generation, every hash matching
            try:
                current = corpus.resolve_corpus(root / V2_CORPUS_DIR, root / "data" / "chunks", verify_hashes=True)
            except corpus.CorpusError as e:
                raise ArtifactError(f"after the restore, CURRENT doesn't resolve: {e}") from None
            if current.generation != pinned["generation"]:
                raise ArtifactError(f"after the restore, CURRENT names {current.generation!r}, not the bundled "
                                    f"{pinned['generation']!r}")
            print(f"  CURRENT resolves to the bundled generation {current.generation}, every hash matching")
    print(f"Restore complete. Next: python -m scripts.artifacts verify --version {version} --pinecone")


def _restore_files(bundle: Path, root: Path, pinned: dict, order: list, kind: str, force: bool) -> None:
    with zipfile.ZipFile(bundle) as zf, tempfile.TemporaryDirectory() as tmp:
        staged = []
        for rel, meta in order:
            target = _destination(root, rel, kind)
            if target.exists() and _sha256_file(target) == meta["sha256"]:
                print(f"  [same] {rel}")
                continue
            if target.exists() and not force:
                raise ArtifactError(f"{rel} exists with different content; use --force to replace it")
            tmp_path = Path(tmp) / rel.replace("/", "__")
            with zf.open(rel) as src, open(tmp_path, "wb") as dst:
                while block := src.read(1 << 20):
                    dst.write(block)
            if _sha256_file(tmp_path) != meta["sha256"]:
                raise ArtifactError(f"Checksum mismatch for {rel}")
            staged.append((tmp_path, target, rel))
        for tmp_path, target, rel in staged:  # write only after every file has verified
            target.parent.mkdir(parents=True, exist_ok=True)
            target = _destination(root, rel, kind)        # checked again, just before the write
            os.replace(tmp_path, target)
            print(f"  [restored] {rel}")


# ----------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=BASE_DIR, help="repo root (default: this checkout)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="pack and pin a new, immutable version")
    s.add_argument("--version", required=True)
    s.add_argument("--note", default="")
    s.add_argument("--layout", choices=KINDS, help="which files (default: v2 for a version named v2..., else v1)")
    s.add_argument("--discard-incomplete", action="store_true",
                   help="move aside an unpinned bundle left by an interrupted run that no longer matches")
    r = sub.add_parser("restore", help="unpack a bundle after checking its pinned identity")
    r.add_argument("--bundle", required=True, type=Path)
    r.add_argument("--force", action="store_true", help="replace files whose content differs")
    v = sub.add_parser("verify", help="check presence, digests and consistency")
    v.add_argument("--version", required=True)
    v.add_argument("--pinecone", action="store_true",
                   help="also check Pinecone (v1: the vector count; v2: the ID set, a sample and self-queries)")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "snapshot":
            kind = args.layout or ("v2" if args.version.startswith("v2") else "v1")
            snapshot(args.version, args.note, root=args.root, discard_incomplete=args.discard_incomplete, kind=kind)
        elif args.cmd == "restore":
            restore(args.bundle, root=args.root, force=args.force)
        else:
            return 0 if verify(args.version, root=args.root, check_pinecone=args.pinecone) else 1
    except ArtifactError as exc:
        print(f"ERROR: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
