"""
The v2 corpus: staging, published generations, the CURRENT pointer, coverage and
approved exclusions (plan item 1.5).

Layout:
    data/staging/<run_id>/        every run builds here: chunk files, the source-section record
                                  (plan 1.6) and the reports
    data/corpus/<generation>/     a published generation (a staging folder moved in whole)
    data/corpus/CURRENT           the name of the current generation
    data/corpus/.publish.lock     one lock shared by every writer of CURRENT
    data/corpus_exclusions.json   approved exclusions (committed, reviewed like code)

Publishing, all while holding the lock:
1. the generation that was current when the run began must still be current. Otherwise
   a newer generation was published meanwhile and this run must be redone on top of it
   (an older run could otherwise replace newer content with the same coverage);
2. check the candidate: a full run, complete inputs, one outcome per target, not empty,
   validated (with the validator's fingerprints of the exact bytes it inspected, which the
   files must still match), and no coverage lost without an approved exclusion;
3. write generation.json, move the folder into data/corpus/ (one rename), re-check the
   moved files against the validated fingerprints (moving them back to staging if any
   changed), then switch CURRENT (one atomic write).
A crash at any point leaves CURRENT naming a complete generation.

Coverage is tracked per kind, "body" (child chunks) and "abstract", independently: an
abstract never excuses a lost body. An approved exclusion matches a paper ID, the reason
recorded in the run and the missing kind, and has a scope:
- "missing": the paper may stay without that kind, as long as the current corpus doesn't
  have it either. Once a generation gains that coverage, this entry no longer applies;
- "loss": the paper may lose that kind, which the current corpus has. It names the exact
  "baseline" generation (or "v1") it was approved against, so every loss is a fresh decision.
"""
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from src.config import CHUNKS_DIR, CORPUS_DIR, CORPUS_EXCLUSIONS_FILE
from src.fileutils import LockHeld, exclusive_lock, write_text_atomic
from src.ingestion.ids import clean_id

CHUNK_FILES = {"abstract": "chunks_abstract.json", "parent": "chunks_parent.json", "child": "chunks_child.json"}
SOURCE_FILE = "source_sections.json"   # every section each paper's extraction found (plan 1.6)
REPORT_FILE = "ingestion_report.json"
VALIDATION_FILE = "validation_report.json"
GENERATION_FILE = "generation.json"
POINTER_NAME = "CURRENT"
LOCK_NAME = ".publish.lock"
V1 = "v1"  # the name used for the frozen v1 files when no generation has been published
VALIDATED_FILES = [*CHUNK_FILES.values(), SOURCE_FILE, REPORT_FILE]   # what a validation result is bound to
PUBLISHED_FILES = [*VALIDATED_FILES, VALIDATION_FILE]
COVERAGE_KINDS = ("body", "abstract")
EXCLUSION_SCOPES = ("missing", "loss")


class CorpusError(RuntimeError):
    """The published corpus is broken, e.g. CURRENT names a missing or incomplete generation."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def file_hashes(folder: Path, names: list[str] = VALIDATED_FILES) -> dict[str, str]:
    return {name: sha256_file(folder / name) for name in names}


# --- reading -------------------------------------------------------------------------------

@dataclass(frozen=True)
class CorpusFiles:
    """The files of one corpus. Resolve once per read, then take every file from here."""
    generation: str | None   # None means the frozen v1 files in data/chunks
    root: Path

    @property
    def name(self) -> str:
        return self.generation or V1

    @property
    def abstract(self) -> Path:
        return self.root / CHUNK_FILES["abstract"]

    @property
    def parent(self) -> Path:
        return self.root / CHUNK_FILES["parent"]

    @property
    def child(self) -> Path:
        return self.root / CHUNK_FILES["child"]

    @property
    def report(self) -> Path | None:
        return self.root / REPORT_FILE if self.generation else None

    @property
    def source(self) -> Path | None:
        """The source-section record (v1 has none)."""
        return self.root / SOURCE_FILE if self.generation else None


def check_generation(root: Path, verify_hashes: bool = False) -> dict:
    """Raise CorpusError unless `root` is a complete published generation. Returns its manifest."""
    if not root.is_dir():
        raise CorpusError(f"generation {root.name!r} doesn't exist ({root})")
    manifest_path = root / GENERATION_FILE
    if not manifest_path.exists():
        raise CorpusError(f"generation {root.name!r} is incomplete: no {GENERATION_FILE}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("generation") != root.name:
        raise CorpusError(f"{manifest_path} describes {manifest.get('generation')!r}, not {root.name!r}")
    for name in PUBLISHED_FILES:
        entry = manifest.get("files", {}).get(name)
        path = root / name
        if entry is None or not path.exists():
            raise CorpusError(f"generation {root.name!r} is incomplete: {name} is missing")
        if path.stat().st_size != entry["bytes"] or (verify_hashes and sha256_file(path) != entry["sha256"]):
            raise CorpusError(f"generation {root.name!r} is damaged: {name} doesn't match {GENERATION_FILE}")
    return manifest


def resolve_corpus(corpus_dir: Path = CORPUS_DIR, v1_dir: Path = CHUNKS_DIR,
                   verify_hashes: bool = False) -> CorpusFiles:
    """
    The current corpus. Without CURRENT, the v1 files. With CURRENT, the generation it
    names, which must be complete; otherwise CorpusError (never a silent fallback to v1).
    """
    pointer = corpus_dir / POINTER_NAME
    if not pointer.exists():
        return CorpusFiles(None, v1_dir)
    generation = pointer.read_text(encoding="utf-8").strip()
    if not generation or generation != Path(generation).name or generation == V1:
        raise CorpusError(f"{pointer} holds {generation!r}, which is not a generation name")
    check_generation(corpus_dir / generation, verify_hashes)
    return CorpusFiles(generation, corpus_dir / generation)


def current_generation_name(corpus_dir: Path = CORPUS_DIR, v1_dir: Path = CHUNKS_DIR) -> tuple[str | None, str | None]:
    """(name, None) of the current corpus ("v1" if none is published), or (None, error) if broken."""
    try:
        return resolve_corpus(corpus_dir, v1_dir).name, None
    except CorpusError as e:
        return None, str(e)


def _load(path: Path) -> list:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def coverage_of(abstract_chunks: list, child_chunks: list) -> dict[str, set]:
    return {"body": {clean_id(c["arxiv_id"]) for c in child_chunks},
            "abstract": {clean_id(c["arxiv_id"]) for c in abstract_chunks}}


def load_coverage(files: CorpusFiles) -> dict[str, set]:
    return coverage_of(_load(files.abstract), _load(files.child))


@dataclass(frozen=True)
class Candidate:
    """A staged run as a validator sees it: each file read once, hashed and parsed from the same bytes."""
    data: dict      # file name -> parsed JSON
    hashes: dict    # file name -> SHA-256 of exactly the bytes that were parsed


def read_candidate(staging_dir: Path) -> Candidate:
    """
    Validators must inspect the candidate through this and return `hashes` as their
    "validated_files", so the stamp describes exactly the bytes they checked.
    """
    data, hashes = {}, {}
    for name in VALIDATED_FILES:
        raw = (staging_dir / name).read_bytes()
        hashes[name] = sha256_bytes(raw)
        data[name] = json.loads(raw.decode("utf-8"))
    return Candidate(data, hashes)


# --- approved exclusions --------------------------------------------------------------------

def load_exclusions(path: Path = CORPUS_EXCLUSIONS_FILE) -> list[dict]:
    """The approved exclusions. A missing file means nothing is approved."""
    if not path.exists():
        return []
    entries = json.loads(path.read_text(encoding="utf-8"))["exclusions"]
    for e in entries:
        ok = (e.get("arxiv_id") and e.get("reason") and e.get("approved")
              and e.get("covers") and set(e["covers"]) <= set(COVERAGE_KINDS)
              and e.get("scope") in EXCLUSION_SCOPES
              and (e["scope"] != "loss" or e.get("baseline")))
        if not ok:
            raise ValueError(f"{path}: malformed exclusion entry {e}")
    return entries


def approved(exclusions: list[dict], arxiv_id: str, reason: str | None, kind: str,
             baseline_has_it: bool, baseline_name: str) -> bool:
    """Is a missing `kind` for this paper covered by an entry of the right scope?"""
    for e in exclusions:
        if clean_id(e["arxiv_id"]) != arxiv_id or e["reason"] != reason or kind not in e["covers"]:
            continue
        if baseline_has_it and e["scope"] == "loss" and e["baseline"] == baseline_name:
            return True
        if not baseline_has_it and e["scope"] == "missing":
            return True
    return False


# --- the publication rules ---------------------------------------------------------------------

def publication_problems(report: dict, validation: dict, staged_hashes: dict, staged: dict,
                         baseline: dict, exclusions: list[dict], baseline_name: str = V1) -> list[str]:
    """Every reason this staged run may not be published. Empty means it may."""
    problems = []
    if report.get("base_generation") != baseline_name:
        began = report.get("base_generation") or f"a broken corpus ({report.get('base_error')})"
        problems.append(f"the corpus changed since this run began (it began on {began}, the current "
                        f"generation is {baseline_name}); re-run on top of the current corpus")
    if report.get("run_kind") != "full":
        problems.append(f"partial run (max_papers={report.get('max_papers')}): only a full run publishes")
    if report.get("metadata_records") != len(report.get("targets", [])) and report.get("run_kind") == "full":
        problems.append("a full run must target every metadata record")
    incomplete = [o["arxiv_id"] for o in report["outcomes"] if not o["inputs_complete"]]
    if incomplete:
        problems.append(f"inputs incomplete for {len(incomplete)} papers (e.g. {incomplete[:3]}): "
                        f"GROBID unavailable, a temporary error, or a PDF that couldn't be fetched")
    outcome_ids = [o["arxiv_id"] for o in report["outcomes"]]
    if sorted(outcome_ids) != sorted(report["targets"]) or len(set(outcome_ids)) != len(outcome_ids):
        problems.append("the outcomes don't match the target list one to one")
    if not staged["body"] and not staged["abstract"]:
        problems.append("the corpus is empty")

    by_id = {o["arxiv_id"]: o for o in report["outcomes"]}
    targets = set(report["targets"])
    for pid in report["targets"]:
        has_none = pid not in staged["body"] and pid not in staged["abstract"]
        missing = by_id.get(pid, {}).get("missing", {})
        for kind in COVERAGE_KINDS:
            if pid in staged[kind]:
                continue
            in_baseline = pid in baseline[kind]
            if not (in_baseline or has_none):
                continue  # never had this kind and still has the other one: nothing lost
            if not approved(exclusions, pid, missing.get(kind), kind, in_baseline, baseline_name):
                if in_baseline:
                    problems.append(f"{pid}: had {kind} chunks in the current corpus ({baseline_name}) and "
                                    f"would lose them ({missing.get(kind)}); no approved 'loss' exclusion "
                                    f"for baseline {baseline_name}")
                else:
                    problems.append(f"{pid}: no chunks at all ({missing.get(kind)}) and no approved "
                                    f"'missing' exclusion for its {kind}")
    for kind in COVERAGE_KINDS:  # papers the current corpus has but this run doesn't target
        for pid in sorted(baseline[kind] - targets):
            if not approved(exclusions, pid, "not_a_target", kind, True, baseline_name):
                problems.append(f"{pid}: had {kind} chunks in the current corpus ({baseline_name}) but is "
                                f"not a target of this run; no approved 'loss' exclusion")

    validated = validation.get("validated_files") or {}
    if not validation.get("passed"):
        problems.append("validation did not pass: " + "; ".join(validation.get("problems") or ["no result"]))
    elif sorted(validated) != sorted(VALIDATED_FILES):
        problems.append(f"the validation result doesn't name the files it inspected "
                        f"(it covers {sorted(validated)}, needs {sorted(VALIDATED_FILES)})")
    elif validated != staged_hashes:
        problems.append("the staged files differ from the bytes the validator inspected")
    return problems


@dataclass
class PublishResult:
    published: bool
    generation: str | None = None
    problems: list = field(default_factory=list)
    baseline: str | None = None   # the generation checked against ("v1" when none was published)


def publish(staging_dir: Path, corpus_dir: Path = CORPUS_DIR, v1_dir: Path = CHUNKS_DIR,
            exclusions_file: Path = CORPUS_EXCLUSIONS_FILE, now: datetime | None = None) -> PublishResult:
    """Publish one staged run as the current generation, if every rule holds. See the module doc."""
    try:
        with exclusive_lock(corpus_dir / LOCK_NAME):
            # Read every candidate file exactly once, under the lock. The decision (report,
            # validation result, coverage) and the recorded checksums and sizes all come from
            # these same bytes, so a file replaced at any point can't be judged from one
            # version and recorded as another. A replacement after this read is caught by
            # the check after the move.
            raw = {name: (staging_dir / name).read_bytes() for name in PUBLISHED_FILES}
            hashes = {name: sha256_bytes(data) for name, data in raw.items()}
            report = json.loads(raw[REPORT_FILE].decode("utf-8"))
            validation = json.loads(raw[VALIDATION_FILE].decode("utf-8"))
            generation = report["run_id"]
            try:
                current = resolve_corpus(corpus_dir, v1_dir)
            except CorpusError as e:
                return PublishResult(False, problems=[f"the current corpus is broken: {e}"])
            staged = coverage_of(json.loads(raw[CHUNK_FILES["abstract"]].decode("utf-8")),
                                 json.loads(raw[CHUNK_FILES["child"]].decode("utf-8")))
            problems = publication_problems(report, validation,
                                            {name: hashes[name] for name in VALIDATED_FILES}, staged,
                                            load_coverage(current), load_exclusions(exclusions_file),
                                            current.name)
            target = corpus_dir / generation
            if target.exists():
                problems.append(f"generation {generation!r} already exists")
            if problems:
                return PublishResult(False, problems=problems, baseline=current.name)

            files = {name: {"sha256": hashes[name], "bytes": len(raw[name])} for name in PUBLISHED_FILES}
            manifest = {
                "generation": generation,
                "published_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
                "previous": current.name,
                "files": files,
                "coverage": {k: len(staged[k]) for k in COVERAGE_KINDS},
            }
            write_text_atomic(staging_dir / GENERATION_FILE, json.dumps(manifest, indent=2))
            os.replace(staging_dir, target)                                     # 1. the generation appears whole
            expected = {name: entry["sha256"] for name, entry in files.items()}
            if file_hashes(target, PUBLISHED_FILES) != expected:               # 2. still the validated bytes?
                os.replace(target, staging_dir)                                 #    no: back to staging
                return PublishResult(False, problems=["files changed during publication; CURRENT was not "
                                                      "switched and the run is back in staging"],
                                     baseline=current.name)
            write_text_atomic(corpus_dir / POINTER_NAME, generation + "\n")    # 3. readers switch to it
            return PublishResult(True, generation, baseline=current.name)
    except LockHeld:
        return PublishResult(False, problems=["another publication holds the lock; try again when it finishes"])
