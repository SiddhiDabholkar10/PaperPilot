"""
Building an index version from the published corpus (plan 2.0).

Every v2 builder (embeddings, BM25, the database, the Pinecone upload) starts here:

    with open_build() as build:              # the v2 layout by default
        children = build.read_corpus("child")
        ...
        with build.new_version("bm25", layout.bm25_dir) as folder:
            ...                              # write the stage's files into `folder`
            build.record("bm25", inputs, folder, [folder / "bm25_index.pkl", ...])

open_build() checks, before it writes anything at all:
1. the layout: every output lies inside the layout's own build folder, no two outputs
   overlap (one rebuild must never erase another output, e.g. the upload log), the folder
   doesn't overlap any protected path (the frozen v1 outputs, the corpus, the raw data), and
   the Pinecone index isn't the v1 index;
2. the corpus: data/corpus/CURRENT must exist and name a published generation whose files
   match its generation.json. Without CURRENT, corpus.resolve_corpus() returns the frozen v1
   chunks on purpose (the ingestion readers need that), so a builder that relied on it
   could build a "v2" index from v1 chunks while every output guard passed.
Only then does it create the build folder, take the build lock and open the build manifest.
preflight() runs checks 1 and 2 alone, writing nothing: a builder whose v2 version is a
later plan item runs it and then stops (NotRebuiltYet).

The build manifest (build.json) records what the build read and wrote:
- the corpus: the generation and the SHA-256 of each chunk file. One build folder belongs to
  one generation; a different one needs a new folder;
- per stage: the stage's inputs (whatever the stage depends on, e.g. the encoder identity or
  the enriched file's SHA-256) and the SHA-256 of each file it wrote. A stage's result counts
  only while its inputs are unchanged and its files still match, so a corrected citation
  count redoes the stages that use it, and only those.
Before a stage is recorded, CURRENT is checked again, while holding the corpus publication
lock, so a corpus published at any point during the build stops it; require() checks CURRENT
too before handing a stage's outputs to the next stage.

Versions (review of Stage B). Each run of a stage writes into a new folder, `v-<id>`, inside
the stage's folder, and recording it in build.json is what makes it count: one manifest
write switches all of a stage's files at once. A run that stops before recording leaves the
previous version recorded, valid and untouched (its unrecorded folder is removed), and the
readers (the next stage, the checks, the v2 retriever) open only recorded versions. Once a
new version is recorded, the older ones are deleted.

Every folder a stage writes into is made with make_dir(), one level at a time, each level
resolved and checked: a link (e.g. a Windows junction) that leads out of the build folder or
into a protected path is refused before anything is written through it.

open_build(read_only=True), for the checks, writes nothing at all: no folder, no lock, no
manifest. It reads the manifest once and checks everything against that snapshot; recorded
versions are never changed, only deleted once replaced.
"""
import hashlib
import json
import os
import shutil
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

from src.config import (
    CHUNKS_DIR, CORPUS_DIR, DATA_DIR, DB_PATH, EMBED_DIM, EMBED_MAX_SEQ_LENGTH, EMBED_MODEL, EMBED_MODEL_REVISION,
    EMBEDDINGS_DIR, INDEX_DIR, PROCESSED_DIR, RAW_DIR, STAGING_DIR, V1_INDEX, V1_PINECONE_INDEX, V2_INDEX,
    IndexLayout,
)
from src.fileutils import LockHeld, exclusive_lock, write_text_atomic
from src.ingestion import corpus

MANIFEST_FORMAT = 1
LOCK_NAME = ".build.lock"
VERSION_PREFIX = "v-"
# Never written by a build: the frozen v1 outputs (plan 0.6), the published and staged
# corpus (plan 1.5), the raw and processed inputs, and the artifact bundles and their pins.
PROTECTED_PATHS = (CHUNKS_DIR, INDEX_DIR, EMBEDDINGS_DIR, DB_PATH, CORPUS_DIR, STAGING_DIR, RAW_DIR,
                   PROCESSED_DIR, DATA_DIR / "snapshots", DATA_DIR / "manifests")
PROTECTED_INDEXES = tuple(sorted({V1_PINECONE_INDEX, V1_INDEX.pinecone_index}))
CORPUS_INPUTS = ("child", "parent", "abstract")  # the chunk files the builders read


class BuildRefused(RuntimeError):
    """A build that must not go ahead (nothing was written for it)."""


class NotRebuiltYet(BuildRefused):
    """A builder whose v2 version is a later plan item, so it doesn't run yet."""

    def __init__(self, what: str, item: str, stage: str):
        super().__init__(f"not rebuilt for v2 yet: {what} (plan {item}, {stage}). Until then it stops here, "
                         f"so no v2 output can come from the v1 code it replaces")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _within(path: Path, folder: Path) -> bool:
    """Is `path` the folder itself or anything inside it (after resolving)?"""
    return Path(path).resolve().is_relative_to(Path(folder).resolve())


# --- 1. the layout ---------------------------------------------------------------------------

def check_layout(layout: IndexLayout, protected_paths=PROTECTED_PATHS,
                 protected_indexes=PROTECTED_INDEXES) -> None:
    """Raise BuildRefused unless `layout` can be built without touching anything protected."""
    if layout.root is None:
        raise BuildRefused(f"the {layout.name} index is frozen: it has no build folder and is only restored "
                           f"from its artifact bundle")
    problems = []
    if not layout.pinecone_index:
        problems.append("no Pinecone index name")
    elif layout.pinecone_index in protected_indexes:
        problems.append(f"Pinecone index {layout.pinecone_index!r} is the frozen v1 index")
    root = Path(layout.root)
    for p in protected_paths:
        if _within(root, p) or _within(p, root):
            problems.append(f"the build folder {root} overlaps the protected path {p}")
    outputs = {"database folder": Path(layout.db_path).parent, "BM25 folder": layout.bm25_dir,
               "parent BM25 folder": layout.bm25_parent_dir, "embeddings folder": layout.embeddings_dir, "build manifest": layout.build_manifest,
               "upload log": layout.upload_log, "Pinecone report folder": layout.pinecone_dir,
               "build lock": root / LOCK_NAME}
    for label, path in outputs.items():
        if not _within(path, root) or Path(path).resolve() == root.resolve():
            problems.append(f"the {label} {path} is not inside the build folder {root}")
        for p in protected_paths:
            if _within(path, p) or _within(p, path):
                problems.append(f"the {label} {path} would write the protected path {p}")
    # Outputs must not overlap each other either (review of Stage A): rebuilding one would
    # erase the other, e.g. a database rebuild (2.3) erasing the upload log (2.2).
    items = list(outputs.items())
    for i, (label_a, a) in enumerate(items):
        for label_b, b in items[i + 1:]:
            if _within(a, b) or _within(b, a):
                problems.append(f"the {label_a} {a} and the {label_b} {b} overlap, so rebuilding one "
                                f"would erase the other")
    if problems:
        raise BuildRefused(f"layout {layout.name!r} refused: " + "; ".join(problems))


# --- 2. the corpus ---------------------------------------------------------------------------

def require_published_corpus(corpus_dir: Path = CORPUS_DIR, v1_dir: Path = CHUNKS_DIR) -> corpus.CorpusFiles:
    """The published generation CURRENT names, with every file matching its generation.json."""
    pointer = corpus_dir / corpus.POINTER_NAME
    if not pointer.exists():
        raise BuildRefused(f"no published v2 corpus: {pointer} is missing. Without it the corpus readers fall "
                           f"back to the frozen v1 chunks, and a v2 index must never be built from those. "
                           f"Publish a validated full run first (plan 1.5)")
    try:
        files = corpus.resolve_corpus(corpus_dir, v1_dir, verify_hashes=True)
    except corpus.CorpusError as e:
        raise BuildRefused(f"the published corpus can't be used: {e}") from None
    if files.generation is None:  # resolve_corpus never does this with CURRENT present; be explicit anyway
        raise BuildRefused("CURRENT resolved to the v1 files")
    return files


def corpus_inputs(files: corpus.CorpusFiles) -> dict:
    """The generation and the SHA-256 of each chunk file, as its generation.json records them."""
    published = corpus.check_generation(files.root, verify_hashes=True)["files"]
    return {"generation": files.generation,
            "files": {corpus.CHUNK_FILES[kind]: published[corpus.CHUNK_FILES[kind]]["sha256"]
                      for kind in CORPUS_INPUTS}}


# --- the encoder ---------------------------------------------------------------------------

def _version(package: str) -> str | None:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


def encoder_identity() -> dict:
    """Everything that decides an embedding besides its text (plan 2.1). Any change re-embeds."""
    return {"model": EMBED_MODEL, "revision": EMBED_MODEL_REVISION,
            "tokenizer_revision": EMBED_MODEL_REVISION,  # same repository, same commit
            "max_seq_length": EMBED_MAX_SEQ_LENGTH, "dim": EMBED_DIM, "normalize": True,
            "libraries": {p: _version(p) for p in ("sentence-transformers", "transformers", "tokenizers", "torch")}}


# --- 3. the build ----------------------------------------------------------------------------

def _canonical(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def read_manifest(layout: IndexLayout) -> dict:
    """The layout's build manifest, checked to belong to it. Reads only; BuildRefused if there is none."""
    path = layout.build_manifest
    if path is None or not path.is_file():
        raise BuildRefused(f"nothing has been built in {layout.root} yet (no build.json)")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    expected = {"format": MANIFEST_FORMAT, "layout": layout.name, "pinecone_index": layout.pinecone_index}
    found = {key: manifest.get(key) for key in expected}
    if found != expected:
        raise BuildRefused(f"{path} belongs to another build ({found}); expected {expected}")
    return manifest


def committed_file(layout: IndexLayout, manifest: dict, stage: str, name: str, verify: bool = True) -> Path:
    """
    The file `name` of the version of `stage` that `manifest` records. With verify, its
    SHA-256 must be the recorded one. This is how anything outside a build (the v2
    retriever) opens a build's files: never a version that wasn't recorded.
    """
    record = manifest["stages"].get(stage)
    if record is None:
        raise BuildRefused(f"stage {stage!r} hasn't completed in build {manifest['build_id']}")
    if "folder" not in record:
        raise BuildRefused(f"stage {stage!r} was recorded before stages had versions; build it again")
    rel = f"{record['folder']}/{name}"
    if rel not in record["outputs"]:
        raise BuildRefused(f"stage {stage!r} recorded no file {name!r}")
    path = Path(layout.root) / rel
    if verify and (not path.is_file() or sha256_file(path) != record["outputs"][rel]):
        raise BuildRefused(f"{rel} changed since stage {stage!r} recorded it")
    return path


class Build:
    """One open build: its layout, its corpus and its manifest. Made only by open_build()."""

    def __init__(self, layout: IndexLayout, files: corpus.CorpusFiles, corpus_dir: Path, v1_dir: Path,
                 manifest: dict, protected_paths=PROTECTED_PATHS, writable: bool = True):
        self.layout, self.files, self.manifest, self.writable = layout, files, manifest, writable
        self._corpus_dir, self._v1_dir, self._protected = corpus_dir, v1_dir, tuple(protected_paths)

    @property
    def generation(self) -> str:
        return self.manifest["corpus"]["generation"]

    @property
    def build_id(self) -> str:
        return self.manifest["build_id"]

    @property
    def _root(self) -> Path:
        return Path(self.layout.root).resolve()

    def _require_writable(self) -> None:
        if not self.writable:
            raise BuildRefused("this build was opened read-only (for a check), so it writes nothing")

    def check_current(self) -> None:
        """Raise BuildRefused if the published corpus is no longer the one this build read."""
        now = corpus_inputs(require_published_corpus(self._corpus_dir, self._v1_dir))
        if now != self.manifest["corpus"]:
            raise BuildRefused(f"the published corpus changed during the build: it was {self.generation}, "
                               f"CURRENT is now {now['generation']}. Start a new build for it")

    def read_corpus(self, kind: str) -> list:
        """One chunk file, parsed from bytes whose SHA-256 is the one this build recorded."""
        name = corpus.CHUNK_FILES[kind]
        raw = (self.files.root / name).read_bytes()
        if sha256_bytes(raw) != self.manifest["corpus"]["files"][name]:
            raise BuildRefused(f"{name} of generation {self.generation} changed since the build started")
        return json.loads(raw.decode("utf-8"))

    def output(self, *parts: str) -> Path:
        """A path inside this build's folder (never anywhere else, e.g. not via '..')."""
        root = self._root
        path = root.joinpath(*parts).resolve()
        if not path.is_relative_to(root) or path == root:
            raise BuildRefused(f"{path} is not inside the build folder {root}")
        return path

    # --- writing -------------------------------------------------------------------------------

    def _check_resolved(self, real: Path, what: str) -> None:
        root = self._root
        if not real.is_relative_to(root) or real == root:
            raise BuildRefused(f"{what} leads to {real}, outside the build folder {root} (through a link?)")
        for p in self._protected:
            if _within(real, p) or _within(p, real):
                raise BuildRefused(f"{what} leads to {real}, which overlaps the protected path {p}")

    def make_dir(self, path) -> Path:
        """
        Create the folder `path` (inside the build folder) one level at a time, resolving and
        checking each level before anything is created in it (review of Stage B: a junction
        under embeddings/shards redirected the shards into a protected folder). Returns the
        resolved folder; write there, not through `path`.
        """
        self._require_writable()
        try:
            parts = Path(path).relative_to(self.layout.root).parts
        except ValueError:
            raise BuildRefused(f"{path} is not inside the build folder {self.layout.root}") from None
        if not parts or any(part in (".", "..") for part in parts):
            raise BuildRefused(f"{path} is not a folder inside the build folder {self.layout.root}")
        current = self._root
        for part in parts:
            step = current / part
            if not os.path.lexists(step):
                step.mkdir()
            real = step.resolve()
            self._check_resolved(real, f"the folder {step}")
            if not real.is_dir():
                raise BuildRefused(f"{step} is not a folder")
            current = real
        return current

    def _folder_of(self, stage: str) -> str | None:
        return self.manifest["stages"].get(stage, {}).get("folder")

    @contextmanager
    def new_version(self, stage: str, stage_dir):
        """
        A new, empty version folder for one run of `stage`, inside `stage_dir`. The stage
        writes its files there and records them with record(stage, inputs, folder, files).
        If the block ends without that record, the folder is removed and the previously
        recorded version stays as it was.

        Whether it was recorded is decided by build.json on disk, not only by self.manifest
        (review of Stage B, round 2): record() replaces the file first and updates
        self.manifest after it, so a Ctrl+C in between left the folder looking unrecorded,
        and it was deleted while build.json named it. A writable build holds the build lock
        (open_build), so nothing else changes build.json meanwhile.
        """
        parent = self.make_dir(stage_dir)
        folder = parent / f"{VERSION_PREFIX}{_new_build_id(datetime.now(timezone.utc))}"
        folder.mkdir()
        try:
            yield folder
        finally:
            rel = folder.relative_to(self._root).as_posix()
            if self._folder_of(stage) != rel and self._recorded_on_disk(stage, rel) is False:
                shutil.rmtree(folder, ignore_errors=True)

    def _recorded_on_disk(self, stage: str, rel: str) -> bool | None:
        """
        Whether build.json on disk records `rel` as the version of `stage`: True (then
        self.manifest is brought up to date with the file), False, or None when that can't
        be told (the file is unreadable or not this build's). None keeps the folder: an
        unrecorded folder left behind is removed by the stage's next recorded run, while a
        recorded one, once deleted, is lost.
        """
        try:
            on_disk = json.loads(self.layout.build_manifest.read_text(encoding="utf-8"))
            if on_disk.get("build_id") != self.build_id:
                return None
            folder = on_disk["stages"].get(stage, {}).get("folder")
        except Exception:  # unreadable or malformed: uncertain, so keep the folder
            return None
        if folder != rel:
            return False
        self.manifest = on_disk
        return True

    def _remove_old_versions(self, kept: Path) -> None:
        """Delete the stage's other version folders (no longer recorded). Links are left alone;
        a file another process holds open stays until a later run."""
        for entry in kept.parent.iterdir():
            if (entry != kept and entry.name.startswith(VERSION_PREFIX) and not entry.is_symlink()
                    and entry.is_dir() and entry.resolve() == entry):
                shutil.rmtree(entry, ignore_errors=True)

    def completed(self, stage: str, inputs: dict) -> dict | None:
        """The stage's recorded outputs if it ran on exactly these inputs and they still match; else None."""
        record = self.manifest["stages"].get(stage)
        if record is None or "folder" not in record or _canonical(record["inputs"]) != _canonical(inputs):
            return None
        for rel, digest in record["outputs"].items():
            path = Path(self.layout.root) / rel
            if not path.exists() or sha256_file(path) != digest:
                return None
        return record["outputs"]

    def require(self, stage: str) -> dict:
        """A finished stage another stage builds on: its outputs, checked byte for byte, on the current corpus."""
        self.check_current()
        record = self.manifest["stages"].get(stage)
        if record is None:
            raise BuildRefused(f"stage {stage!r} hasn't completed in build {self.build_id}")
        if self.completed(stage, record["inputs"]) is None:
            raise BuildRefused(f"the outputs of stage {stage!r} changed since it was recorded")
        return record["outputs"]

    def stage_file(self, stage: str, name: str) -> Path:
        """The file `name` of the recorded version of `stage` (not hashed again: see read_output)."""
        return committed_file(self.layout, self.manifest, stage, name, verify=False)

    def read_output(self, stage: str, name: str) -> bytes:
        """The bytes of a recorded file, refused unless their SHA-256 is the recorded one."""
        path = self.stage_file(stage, name)
        raw = path.read_bytes()
        rel = path.relative_to(self.layout.root).as_posix()
        if sha256_bytes(raw) != self.manifest["stages"][stage]["outputs"][rel]:
            raise BuildRefused(f"{rel} changed since stage {stage!r} recorded it")
        return raw

    def record(self, stage: str, inputs: dict, folder: Path, outputs: list[Path]) -> None:
        """
        Record a finished stage: its version `folder` (from new_version) and the files in it.
        This one manifest write is what switches the stage to the new version. Refused if an
        output is outside the folder or missing, if the corpus changed, or while a publication
        is in progress.

        The outputs are hashed first (that can take a while). The final corpus check and the
        manifest write then happen while holding the corpus publication lock (review of Stage A),
        so no generation can be published between that check and the write.
        """
        self._require_writable()
        root = self._root
        folder = Path(folder).resolve()
        if not folder.is_relative_to(root) or not folder.name.startswith(VERSION_PREFIX) or not folder.is_dir():
            raise BuildRefused(f"{folder} is not a version folder of this build (see new_version)")
        digests = {}
        for path in outputs:
            path = Path(path).resolve()
            if not path.is_relative_to(root) or path == root:
                raise BuildRefused(f"{path} is not inside the build folder {root}")
            if path.parent != folder:
                raise BuildRefused(f"{path} is not in the version folder {folder}")
            if not path.is_file():
                raise BuildRefused(f"stage {stage!r} lists {path}, which doesn't exist")
            digests[path.relative_to(root).as_posix()] = sha256_file(path)
        stages = {**self.manifest["stages"], stage: {
            "inputs": json.loads(_canonical(inputs)), "folder": folder.relative_to(root).as_posix(),
            "outputs": digests, "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
        manifest = {**self.manifest, "stages": stages}
        with ExitStack() as stack:
            try:
                stack.enter_context(exclusive_lock(self._corpus_dir / corpus.LOCK_NAME))
            except LockHeld:
                raise BuildRefused(f"a corpus publication is in progress, so stage {stage!r} was not recorded. "
                                   f"Run the stage again once it has finished (the corpus may have changed)") from None
            self.check_current()
            write_text_atomic(self.layout.build_manifest, json.dumps(manifest, indent=2, ensure_ascii=False))
        self.manifest = manifest
        self._remove_old_versions(folder)


    def unrecord(self, stage: str) -> None:
        """
        Remove a stage's record from build.json, so nothing counts it as current any more
        (review of Stage C: a partial re-upload left the previous verified upload recorded
        while the remote index held a mix of old and new records). The stage's folder stays
        until the stage's next recorded run deletes it; nothing reads it meanwhile.
        """
        self._require_writable()
        if stage not in self.manifest["stages"]:
            return
        manifest = {**self.manifest, "stages": {k: v for k, v in self.manifest["stages"].items() if k != stage}}
        write_text_atomic(self.layout.build_manifest, json.dumps(manifest, indent=2, ensure_ascii=False))
        self.manifest = manifest


def _new_build_id(now: datetime) -> str:
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"


def preflight(layout: IndexLayout = V2_INDEX, corpus_dir: Path = CORPUS_DIR, v1_dir: Path = CHUNKS_DIR,
              protected_paths=PROTECTED_PATHS, protected_indexes=PROTECTED_INDEXES) -> corpus.CorpusFiles:
    """Checks 1 and 2 of the module doc. Writes nothing; raises BuildRefused on any problem."""
    check_layout(layout, protected_paths, protected_indexes)
    return require_published_corpus(corpus_dir, v1_dir)


def _check_generation(manifest: dict, inputs: dict, root: Path) -> None:
    if manifest.get("corpus") != inputs:
        raise BuildRefused(
            f"{root} holds a build of generation {manifest.get('corpus', {}).get('generation')}, but the "
            f"published corpus is {inputs['generation']}. Move that folder aside to start a new build")


@contextmanager
def open_build(layout: IndexLayout = V2_INDEX, corpus_dir: Path = CORPUS_DIR, v1_dir: Path = CHUNKS_DIR,
               protected_paths=PROTECTED_PATHS, protected_indexes=PROTECTED_INDEXES,
               now: datetime | None = None, read_only: bool = False):
    """
    Check the layout and the corpus, then (and only then) open the build. See the module doc.
    With read_only (a check), an existing build is opened without writing anything (no lock
    either, review of Stage B); without one, it is refused.
    """
    files = preflight(layout, corpus_dir, v1_dir, protected_paths, protected_indexes)  # nothing written yet
    inputs = corpus_inputs(files)
    root = Path(layout.root)
    if read_only:
        manifest = read_manifest(layout)
        _check_generation(manifest, inputs, root)
        yield Build(layout, files, corpus_dir, v1_dir, manifest, protected_paths, writable=False)
        return
    with ExitStack() as stack:
        root.mkdir(parents=True, exist_ok=True)                   # 3. the first write
        try:
            stack.enter_context(exclusive_lock(root / LOCK_NAME))
        except LockHeld:
            raise BuildRefused(f"another build of {layout.name} is running ({root / LOCK_NAME} is locked)") from None
        manifest_path = layout.build_manifest
        if manifest_path.exists():
            manifest = read_manifest(layout)
            _check_generation(manifest, inputs, root)
        else:
            now = now or datetime.now(timezone.utc)
            manifest = {"format": MANIFEST_FORMAT, "build_id": _new_build_id(now),
                        "created_at": now.isoformat(timespec="seconds"), "layout": layout.name,
                        "pinecone_index": layout.pinecone_index, "corpus": inputs, "stages": {}}
            write_text_atomic(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False))
        yield Build(layout, files, corpus_dir, v1_dir, manifest, protected_paths)


def main_for(run, **kw) -> int:
    """Command-line wrapper for a builder: a refusal is printed, not a traceback."""
    try:
        run(**kw)
    except BuildRefused as e:
        print(f"Refused: {e}")
        return 1
    return 0
