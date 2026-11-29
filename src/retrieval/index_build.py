"""
Building an index version from the published corpus (plan 2.0).

Every v2 builder (embeddings, BM25, the database, the Pinecone upload) starts here:

    with open_build() as build:              # the v2 layout by default
        children = build.read_corpus("child")
        ...
        build.record("bm25", inputs, [build.output("bm25", "bm25_index.pkl"), ...])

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
"""
import hashlib
import json
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

from src.config import (
    CHUNKS_DIR, CORPUS_DIR, DATA_DIR, DB_PATH, EMBED_MAX_SEQ_LENGTH, EMBED_MODEL, EMBED_MODEL_REVISION,
    EMBEDDINGS_DIR, INDEX_DIR, PROCESSED_DIR, RAW_DIR, STAGING_DIR, V1_INDEX, V1_PINECONE_INDEX, V2_INDEX,
    IndexLayout,
)
from src.fileutils import LockHeld, exclusive_lock, write_text_atomic
from src.ingestion import corpus

MANIFEST_FORMAT = 1
LOCK_NAME = ".build.lock"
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
    outputs = {"database": layout.db_path, "BM25 folder": layout.bm25_dir,
               "embeddings folder": layout.embeddings_dir, "build manifest": layout.build_manifest,
               "upload log": layout.upload_log, "build lock": root / LOCK_NAME}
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
            "max_seq_length": EMBED_MAX_SEQ_LENGTH, "normalize": True,
            "libraries": {p: _version(p) for p in ("sentence-transformers", "transformers", "tokenizers", "torch")}}


# --- 3. the build ----------------------------------------------------------------------------

def _canonical(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


class Build:
    """One open build: its layout, its corpus and its manifest. Made only by open_build()."""

    def __init__(self, layout: IndexLayout, files: corpus.CorpusFiles, corpus_dir: Path, v1_dir: Path,
                 manifest: dict):
        self.layout, self.files, self.manifest = layout, files, manifest
        self._corpus_dir, self._v1_dir = corpus_dir, v1_dir

    @property
    def generation(self) -> str:
        return self.manifest["corpus"]["generation"]

    @property
    def build_id(self) -> str:
        return self.manifest["build_id"]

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
        root = Path(self.layout.root).resolve()
        path = root.joinpath(*parts).resolve()
        if not path.is_relative_to(root) or path == root:
            raise BuildRefused(f"{path} is not inside the build folder {root}")
        return path

    def completed(self, stage: str, inputs: dict) -> dict | None:
        """The stage's recorded outputs if it ran on exactly these inputs and they still match; else None."""
        record = self.manifest["stages"].get(stage)
        if record is None or _canonical(record["inputs"]) != _canonical(inputs):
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

    def record(self, stage: str, inputs: dict, outputs: list[Path]) -> None:
        """
        Record a finished stage. Refused if an output is outside the folder or missing, if the
        corpus changed, or while a publication is in progress.

        The outputs are hashed first (that can take a while). The final corpus check and the
        manifest write then happen while holding the corpus publication lock (review of Stage A),
        so no generation can be published between that check and the write.
        """
        root = Path(self.layout.root).resolve()
        digests = {}
        for path in outputs:
            path = Path(path).resolve()
            if not path.is_relative_to(root) or path == root:
                raise BuildRefused(f"{path} is not inside the build folder {root}")
            if not path.is_file():
                raise BuildRefused(f"stage {stage!r} lists {path}, which doesn't exist")
            digests[path.relative_to(root).as_posix()] = sha256_file(path)
        stages = {**self.manifest["stages"], stage: {
            "inputs": json.loads(_canonical(inputs)), "outputs": digests,
            "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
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


def _new_build_id(now: datetime) -> str:
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"


def preflight(layout: IndexLayout = V2_INDEX, corpus_dir: Path = CORPUS_DIR, v1_dir: Path = CHUNKS_DIR,
              protected_paths=PROTECTED_PATHS, protected_indexes=PROTECTED_INDEXES) -> corpus.CorpusFiles:
    """Checks 1 and 2 of the module doc. Writes nothing; raises BuildRefused on any problem."""
    check_layout(layout, protected_paths, protected_indexes)
    return require_published_corpus(corpus_dir, v1_dir)


@contextmanager
def open_build(layout: IndexLayout = V2_INDEX, corpus_dir: Path = CORPUS_DIR, v1_dir: Path = CHUNKS_DIR,
               protected_paths=PROTECTED_PATHS, protected_indexes=PROTECTED_INDEXES,
               now: datetime | None = None):
    """Check the layout and the corpus, then (and only then) open the build. See the module doc."""
    files = preflight(layout, corpus_dir, v1_dir, protected_paths, protected_indexes)  # nothing written yet
    inputs = corpus_inputs(files)
    root = Path(layout.root)
    with ExitStack() as stack:
        root.mkdir(parents=True, exist_ok=True)                   # 3. the first write
        try:
            stack.enter_context(exclusive_lock(root / LOCK_NAME))
        except LockHeld:
            raise BuildRefused(f"another build of {layout.name} is running ({root / LOCK_NAME} is locked)") from None
        manifest_path = layout.build_manifest
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            expected = {"format": MANIFEST_FORMAT, "layout": layout.name, "pinecone_index": layout.pinecone_index}
            found = {key: manifest.get(key) for key in expected}
            if found != expected:
                raise BuildRefused(f"{manifest_path} belongs to another build ({found}); expected {expected}")
            if manifest.get("corpus") != inputs:
                raise BuildRefused(
                    f"{root} holds a build of generation {manifest.get('corpus', {}).get('generation')}, but the "
                    f"published corpus is {inputs['generation']}. Move that folder aside to start a new build")
        else:
            now = now or datetime.now(timezone.utc)
            manifest = {"format": MANIFEST_FORMAT, "build_id": _new_build_id(now),
                        "created_at": now.isoformat(timespec="seconds"), "layout": layout.name,
                        "pinecone_index": layout.pinecone_index, "corpus": inputs, "stages": {}}
            write_text_atomic(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False))
        yield Build(layout, files, corpus_dir, v1_dir, manifest)


def main_for(run, **kw) -> int:
    """Command-line wrapper for a builder: a refusal is printed, not a traceback."""
    try:
        run(**kw)
    except BuildRefused as e:
        print(f"Refused: {e}")
        return 1
    return 0
