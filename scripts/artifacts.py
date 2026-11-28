"""
Data artifact snapshots: freeze, restore and verify the files the retriever needs.

Git doesn't track the large generated files (BM25 index, chunks). This script:
  snapshot  packs one index version into a checksummed zip and pins its identity in git
  restore   unpacks a bundle into a checkout, after checking it against the pinned identity
  verify    proves a checkout's artifacts are complete, unmodified and consistent with each other

    python -m scripts.artifacts snapshot --version v1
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
"""
import argparse
import hashlib
import json
import os
import pickle
import sqlite3
import sys
import tempfile
import uuid
import zipfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.config import BASE_DIR, PINECONE_INDEX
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


class ArtifactError(Exception):
    """A snapshot or restore that must not go ahead."""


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


def _unique_partial(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}-{uuid.uuid4().hex}.partial")


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_partial(path)
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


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

    ids = json.loads(p["bm25_ids"].read_text(encoding="utf-8"))
    rep.check(len(ids) == len(set(ids)), f"BM25 ids are unique ({len(ids)})")

    children = json.loads(p["child_chunks"].read_text(encoding="utf-8"))
    rep.check([c["chunk_id"] for c in children] == ids,
              "BM25 id list equals the child chunk ids, in the same order")

    with open(p["bm25_index"], "rb") as f:
        bm25 = pickle.load(f)  # noqa: S301 - only reached for trusted, digest-checked files
    doc_freqs = list(getattr(bm25, "doc_freqs", []))
    corpus_size = getattr(bm25, "corpus_size", None)
    sizes_ok = rep.check(corpus_size == len(ids) == len(doc_freqs),
                         f"BM25 index holds {corpus_size} documents (id list: {len(ids)})")
    if sizes_ok and len(children) == len(doc_freqs):
        # BM25 stores each document's term frequencies. They must equal the tokenized text of
        # the child chunk at the same position: same words with the same counts, not just
        # the same number of tokens.
        mismatched = sum(1 for c, freqs in zip(children, doc_freqs) if Counter(tokenize(c["text"])) != freqs)
        rep.check(mismatched == 0,
                  f"BM25 document i has exactly the terms of child chunk i (mismatches: {mismatched})")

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


# ----------------------------------------------------------------------------- verify
def verify(version: str, root: Path = BASE_DIR, check_pinecone: bool = False) -> bool:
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
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    locked = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            raise ArtifactError(f"Another snapshot of this version is in progress (lock: {path.name}).") from None
        yield
    finally:
        if locked:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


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
             pinecone_index: str = PINECONE_INDEX, discard_incomplete: bool = False) -> Path:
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
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pinecone_index": pinecone_index,
            "note": note,
            "layout": layout,
            "files": files,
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
    print(f"Bundle '{version}' matches its pinned identity (Pinecone index '{pinned['pinecone_index']}')")
    if pinned["pinecone_index"] != PINECONE_INDEX:
        print(f"  WARNING: this checkout is configured for Pinecone index '{PINECONE_INDEX}'")

    root_resolved = root.resolve()
    with zipfile.ZipFile(bundle) as zf, tempfile.TemporaryDirectory() as tmp:
        staged = []
        for rel, meta in pinned["files"].items():
            target = (root / rel).resolve()
            if not rel.startswith("data/") or root_resolved not in target.parents:
                raise ArtifactError(f"Refusing unsafe path in bundle: {rel}")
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
            os.replace(tmp_path, target)
            print(f"  [restored] {rel}")
    print(f"Restore complete. Next: python -m scripts.artifacts verify --version {version} --pinecone")


# ----------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=BASE_DIR, help="repo root (default: this checkout)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="pack and pin a new, immutable version")
    s.add_argument("--version", required=True)
    s.add_argument("--note", default="")
    s.add_argument("--discard-incomplete", action="store_true",
                   help="move aside an unpinned bundle left by an interrupted run that no longer matches")
    r = sub.add_parser("restore", help="unpack a bundle after checking its pinned identity")
    r.add_argument("--bundle", required=True, type=Path)
    r.add_argument("--force", action="store_true", help="replace files whose content differs")
    v = sub.add_parser("verify", help="check presence, digests and consistency")
    v.add_argument("--version", required=True)
    v.add_argument("--pinecone", action="store_true", help="also compare Pinecone's vector count")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "snapshot":
            snapshot(args.version, args.note, root=args.root, discard_incomplete=args.discard_incomplete)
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
