"""
Publishing a staged run as the current generation (plan item 1.5): the CURRENT pointer,
coverage protection, approved exclusions, the shared lock and interrupted publication.
Offline, in temp folders (see tests/pipeline_fixtures.py).
"""
import json
import os
from pathlib import Path

import pytest

from src import fileutils
from src.config import CORPUS_EXCLUSIONS_FILE
from src.ingestion import corpus, manifest, pipeline
from tests.pipeline_fixtures import (
    CORRUPT_PDF, FakeServices, exclusion, make_paths, passing_validator, put_pdf, record, run,
    write_exclusions, write_metadata, write_v1,
)

IDS = ["2401.00001", "2401.00002", "2401.00003"]


@pytest.fixture
def services(monkeypatch):
    return FakeServices(monkeypatch)


@pytest.fixture
def paths(tmp_path):
    p = make_paths(tmp_path)
    write_metadata(p, [record(i) for i in IDS])
    write_v1(p, IDS)  # v1 covers every paper (body and abstract)
    return p


def publish_run(paths, **kw):
    return run(paths, publish=True, validator=passing_validator, **kw)


def lose_body_of(monkeypatch, arxiv_id, keep_abstract=True):
    """Simulate a chunker bug on identical inputs: one paper's body chunks vanish."""
    real = pipeline.chunk_paper

    def chunk(paper, meta):
        r = real(paper, meta)
        if paper["arxiv_id"] == arxiv_id:
            r = {**r, "child_chunks": [], "parent_chunks": [],
                 "abstract_chunks": r["abstract_chunks"] if keep_abstract else []}
        return r
    monkeypatch.setattr(pipeline, "chunk_paper", chunk)


def current(paths):
    return corpus.resolve_corpus(paths.corpus_dir, paths.v1_chunks_dir)


# --- reading -------------------------------------------------------------------------------

def test_without_current_readers_get_the_v1_files(paths):
    files = current(paths)
    assert files.generation is None
    assert files.child == paths.v1_chunks_dir / "chunks_child.json"


def test_publishing_a_valid_full_run(paths, services):
    result = publish_run(paths)

    pub = result["publication"]
    assert pub.published and pub.baseline == "v1" and pub.problems == []
    files = current(paths)
    assert files.generation == result["run_id"] == pub.generation
    assert not result["staging_dir"].exists()  # moved in whole
    gen = corpus.check_generation(files.root, verify_hashes=True)
    assert gen["previous"] == "v1" and gen["coverage"] == {"body": 3, "abstract": 3}
    report = json.loads(files.report.read_text(encoding="utf-8"))
    assert report["run_id"] == files.generation  # chunk files and report come from the same run
    validation = json.loads((files.root / corpus.VALIDATION_FILE).read_text(encoding="utf-8"))
    assert validation["validated_files"] == corpus.file_hashes(files.root)


@pytest.mark.parametrize("damage", ["missing_folder", "no_generation_file", "missing_file", "wrong_size",
                                    "bad_pointer"])
def test_a_broken_current_is_an_error_never_a_silent_fallback(paths, services, damage):
    gen = publish_run(paths)["run_id"]
    root = paths.corpus_dir / gen
    if damage == "missing_folder":
        os.rename(root, root.with_name("elsewhere"))
    elif damage == "no_generation_file":
        (root / corpus.GENERATION_FILE).unlink()
    elif damage == "missing_file":
        (root / "chunks_child.json").unlink()
    elif damage == "wrong_size":
        (root / "chunks_parent.json").write_text("[]", encoding="utf-8")
    else:
        (paths.corpus_dir / corpus.POINTER_NAME).write_text("../v1", encoding="utf-8")

    with pytest.raises(corpus.CorpusError):
        current(paths)


def test_manifest_reads_the_current_generation(paths, services, monkeypatch, tmp_path):
    publish_run(paths)
    out = tmp_path / "manifest.json"
    monkeypatch.setattr(manifest, "METADATA_FILE", paths.metadata_file)
    monkeypatch.setattr(manifest, "MANIFEST_FILE", out)
    monkeypatch.setattr(manifest, "resolve_corpus", lambda: current(paths))

    m = manifest.generate_manifest()

    assert m["chunks"]["child_chunks"] == len(json.loads(current(paths).child.read_text(encoding="utf-8")))
    assert m["chunks"]["chunk_files"]["child"] == str(current(paths).child)


# --- what may be published -----------------------------------------------------------------------

def test_a_partial_run_never_publishes(paths, services):
    result = publish_run(paths, max_papers=2)
    assert not result["publication"].published
    assert any("partial run" in p for p in result["publication"].problems)
    assert not (paths.corpus_dir / corpus.POINTER_NAME).exists()


def test_a_previously_covered_paper_losing_its_body_refuses_to_publish(paths, services, monkeypatch):
    """Identical inputs; the paper keeps its abstract, which must not excuse the lost body."""
    lose_body_of(monkeypatch, "2401.00002")

    result = publish_run(paths)

    o = {o["arxiv_id"]: o for o in result["report"]["outcomes"]}["2401.00002"]
    assert o["missing"] == {"body": "no_body_chunks", "abstract": None}  # the reason is recorded
    pub = result["publication"]
    assert not pub.published
    assert pub.problems == ["2401.00002: had body chunks in the current corpus (v1) and would lose them "
                            "(no_body_chunks); no approved 'loss' exclusion for baseline v1"]
    assert result["staging_dir"].exists() and not (paths.corpus_dir / corpus.POINTER_NAME).exists()


def test_an_exclusion_must_match_the_id_the_reason_the_kind_the_scope_and_the_baseline(paths, services,
                                                                                    monkeypatch):
    lose_body_of(monkeypatch, "2401.00002")
    right = dict(arxiv_id="2401.00002", reason="no_body_chunks", covers=["body"], scope="loss", baseline="v1")
    for change in [{"arxiv_id": "2401.00003"},         # another paper
                   {"reason": "pdf_not_found"},        # another reason
                   {"covers": ["abstract"]},           # another kind
                   {"scope": "missing", "baseline": None},  # "may stay missing" doesn't permit a loss
                   {"baseline": "20260101T000000Z-aaaaaa"}]:  # approved against another generation
        write_exclusions(paths, [exclusion(**{**right, **change})])
        assert not publish_run(paths)["publication"].published, change

    write_exclusions(paths, [exclusion(**right)])
    assert publish_run(paths)["publication"].published


def test_a_paper_with_no_chunks_needs_an_approved_exclusion(paths, services):
    write_v1(paths, IDS[:2])  # the third paper was never covered
    services.missing_download("2401.00003")  # arXiv: 404, a confirmed answer

    refused = publish_run(paths)["publication"]
    assert not refused.published
    assert refused.problems == [
        f"2401.00003: no chunks at all (pdf_not_found) and no approved 'missing' exclusion for its {kind}"
        for kind in ("body", "abstract")]

    write_exclusions(paths, [exclusion("2401.00003", "pdf_not_found", ["body"])])  # half approved
    assert not publish_run(paths)["publication"].published

    write_exclusions(paths, [exclusion("2401.00003")])  # body and abstract, matching reason, scope "missing"
    assert publish_run(paths)["publication"].published


def test_the_download_exclusion_does_not_cover_a_different_failure(paths, services):
    """The two pre-approved entries apply only if the download itself fails."""
    write_v1(paths, IDS[:2])
    write_exclusions(paths, [exclusion("2401.00003")])  # reason: pdf_download_failed
    put_pdf(paths, "2401.00003", CORRUPT_PDF)            # downloaded fine, but unreadable
    services.grobid("2401.00003", 500)

    pub = publish_run(paths)["publication"]

    assert not pub.published
    assert "fallback_failed" in pub.problems[0]


def test_coverage_gained_in_a_published_generation_is_protected(paths, services, monkeypatch):
    write_v1(paths, IDS[:2])  # v1 never had the third paper
    assert publish_run(paths)["publication"].published  # generation 1 gains it

    lose_body_of(monkeypatch, "2401.00003")
    pub = publish_run(paths)["publication"]

    assert not pub.published and pub.baseline != "v1"
    assert "2401.00003: had body chunks in the current corpus" in pub.problems[0]


def test_coverage_is_checked_against_the_generation_current_at_publish_time(paths, services, monkeypatch):
    """Two candidates built against the same older baseline can't both publish in sequence."""
    write_v1(paths, IDS[:2])
    a = run(paths)                                  # covers all three papers
    lose_body_of(monkeypatch, "2401.00003")
    b = run(paths)                                  # third paper: abstract only
    for r in (a, b):  # give both candidates a passing validation of their exact files
        (r["staging_dir"] / corpus.VALIDATION_FILE).write_text(json.dumps(
            {"passed": True, "validated_files": corpus.file_hashes(r["staging_dir"])}), encoding="utf-8")
    b_report = json.loads((b["staging_dir"] / corpus.REPORT_FILE).read_text(encoding="utf-8"))
    b_validation = json.loads((b["staging_dir"] / corpus.VALIDATION_FILE).read_text(encoding="utf-8"))
    b_staged = corpus.coverage_of(*(json.loads((b["staging_dir"] / n).read_text(encoding="utf-8"))
                                    for n in ("chunks_abstract.json", "chunks_child.json")))
    against_v1 = corpus.publication_problems(b_report, b_validation, corpus.file_hashes(b["staging_dir"]),
                                             b_staged, corpus.load_coverage(current(paths)), [])
    assert against_v1 == []  # B was fine against the baseline it was built on

    assert corpus.publish(a["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file).published
    second = corpus.publish(b["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    assert not second.published and second.baseline == a["run_id"]
    assert second.problems[0].startswith("the corpus changed since this run began (it began on v1")
    assert any("2401.00003: had body chunks in the current corpus" in p for p in second.problems)


def test_one_lock_is_shared_by_every_publisher(paths, services):
    staged_run = run(paths, validator=passing_validator)
    with fileutils.exclusive_lock(paths.corpus_dir / corpus.LOCK_NAME):  # another publisher is mid-publish
        pub = corpus.publish(staged_run["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)
    assert not pub.published and "lock" in pub.problems[0]
    assert not (paths.corpus_dir / corpus.POINTER_NAME).exists()


def test_files_changed_after_validation_are_not_published(paths, services):
    staged_run = run(paths, validator=passing_validator)
    child = staged_run["staging_dir"] / "chunks_child.json"
    child.write_text(child.read_text(encoding="utf-8").replace("Solitons", "Edited"), encoding="utf-8")

    pub = corpus.publish(staged_run["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    assert not pub.published
    assert pub.problems == ["the staged files differ from the bytes the validator inspected"]


def test_validation_that_did_not_pass_is_reported(paths, services):
    result = run(paths, publish=True, validator=lambda d: {"passed": False, "problems": ["child p90 over 500"]})
    assert result["publication"].problems == ["validation did not pass: child p90 over 500"]


# --- interrupted publication ------------------------------------------------------------------------

def _crash_on(monkeypatch, should_crash):
    real = os.replace

    def replace(src, dst):
        if should_crash(Path(src), Path(dst)):
            raise OSError("simulated crash")
        return real(src, dst)
    monkeypatch.setattr(os, "replace", replace)


def _assert_current_is_complete(paths, expected_generation):
    files = current(paths)
    assert files.generation == expected_generation
    corpus.check_generation(files.root, verify_hashes=True)
    assert json.loads(files.report.read_text(encoding="utf-8"))["run_id"] == expected_generation


def test_a_crash_before_the_move_changes_nothing(paths, services, monkeypatch):
    first = publish_run(paths)["run_id"]
    candidate = run(paths, validator=passing_validator)
    _crash_on(monkeypatch, lambda src, dst: src == candidate["staging_dir"])

    with pytest.raises(OSError):
        corpus.publish(candidate["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    _assert_current_is_complete(paths, first)
    assert candidate["staging_dir"].exists()
    assert not (paths.corpus_dir / candidate["run_id"]).exists()


def test_a_crash_after_the_move_leaves_the_previous_generation_current(paths, services, monkeypatch):
    first = publish_run(paths)["run_id"]
    candidate = run(paths, validator=passing_validator)
    _crash_on(monkeypatch, lambda src, dst: dst.name == corpus.POINTER_NAME)

    with pytest.raises(OSError):
        corpus.publish(candidate["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    _assert_current_is_complete(paths, first)                         # readers still see generation 1, whole
    corpus.check_generation(paths.corpus_dir / candidate["run_id"])   # the new one is complete, just not current
    assert (paths.corpus_dir / corpus.POINTER_NAME).read_text(encoding="utf-8").strip() == first
    assert not [p for p in paths.corpus_dir.iterdir() if p.name.endswith(".partial")]


def test_a_crash_on_the_very_first_publication_leaves_readers_on_v1(paths, services, monkeypatch):
    candidate = run(paths, validator=passing_validator)
    _crash_on(monkeypatch, lambda src, dst: dst.name == corpus.POINTER_NAME)

    with pytest.raises(OSError):
        corpus.publish(candidate["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    assert current(paths).generation is None


# --- the committed exclusion list -----------------------------------------------------------------

def test_the_committed_exclusion_list_holds_only_the_two_withdrawn_papers():
    entries = corpus.load_exclusions(CORPUS_EXCLUSIONS_FILE)
    assert [(e["arxiv_id"], e["reason"], sorted(e["covers"]), e["scope"]) for e in entries] == [
        ("2505.15075", "pdf_not_found", ["abstract", "body"], "missing"),
        ("2508.06944", "pdf_not_found", ["abstract", "body"], "missing"),
    ]
    assert all("withdrawn" in e["evidence"] for e in entries)


@pytest.mark.parametrize("entry", [
    {"arxiv_id": "x", "reason": "r", "covers": ["body"], "approved": "t"},                       # no scope
    {"arxiv_id": "x", "reason": "r", "covers": ["body"], "approved": "t", "scope": "loss"},      # loss, no baseline
    {"arxiv_id": "x", "reason": "r", "covers": ["text"], "approved": "t", "scope": "missing"},   # unknown kind
])
def test_malformed_exclusions_are_rejected(tmp_path, entry):
    f = tmp_path / "exclusions.json"
    f.write_text(json.dumps({"exclusions": [entry]}), encoding="utf-8")
    with pytest.raises(ValueError):
        corpus.load_exclusions(f)


# --- Stage B review, round 1 ---------------------------------------------------------------------

def _title_in_current(paths, arxiv_id):
    return next(c["title"] for c in json.loads(current(paths).child.read_text(encoding="utf-8"))
                if c["arxiv_id"] == arxiv_id)


def test_a_run_records_the_generation_it_began_on(paths, services):
    first = publish_run(paths)
    assert first["report"]["base_generation"] == "v1"
    second = run(paths)
    assert second["report"]["base_generation"] == first["run_id"]


def test_an_older_run_cannot_replace_newer_content(paths, services):
    """Same papers, same coverage, different content: the older run must not win."""
    write_metadata(paths, [record("2401.00001", title="Old title"), record("2401.00002"), record("2401.00003")])
    older = run(paths, validator=passing_validator)
    write_metadata(paths, [record("2401.00001", title="Corrected title"), record("2401.00002"),
                           record("2401.00003")])
    newer = run(paths, validator=passing_validator)

    assert corpus.publish(newer["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file).published
    late = corpus.publish(older["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    assert not late.published
    assert late.problems == [f"the corpus changed since this run began (it began on v1, the current "
                             f"generation is {newer['run_id']}); re-run on top of the current corpus"]
    assert _title_in_current(paths, "2401.00001") == "Corrected title"


def test_a_run_begun_on_a_broken_corpus_cannot_publish(paths, services):
    first = publish_run(paths)["run_id"]
    (paths.corpus_dir / first / corpus.GENERATION_FILE).rename(paths.corpus_dir / "moved-away.json")
    broken = run(paths, validator=passing_validator)
    assert broken["report"]["base_generation"] is None and broken["report"]["base_error"]
    (paths.corpus_dir / "moved-away.json").rename(paths.corpus_dir / first / corpus.GENERATION_FILE)

    pub = corpus.publish(broken["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    assert not pub.published and "a broken corpus" in pub.problems[0]


def test_a_missing_exclusion_stops_applying_once_the_paper_gains_coverage(paths, services):
    """The two initial approvals cover a paper only while it has no coverage."""
    write_v1(paths, IDS[:2])
    write_exclusions(paths, [exclusion("2401.00003")])         # scope "missing", reason pdf_not_found
    gen1 = publish_run(paths)                                    # the paper recovers: gen1 covers it
    assert gen1["publication"].published

    (paths.pdf_dir / "2401.00003.pdf").unlink()                  # later its PDF is gone ...
    (paths.grobid_dir / "2401.00003.json").unlink()              # ... with no cache to fall back on
    services.missing_download("2401.00003")                      # ... and arXiv answers 404
    refused = publish_run(paths)["publication"]

    assert not refused.published
    assert refused.problems[0].startswith(f"2401.00003: had body chunks in the current corpus ({gen1['run_id']})")
    assert "2401.00003" in corpus.load_coverage(current(paths))["body"]  # still published

    # A loss needs a fresh approval, against that exact generation.
    write_exclusions(paths, [exclusion("2401.00003"),
                             exclusion("2401.00003", scope="loss", baseline=gen1["run_id"])])
    assert publish_run(paths)["publication"].published


def test_a_recovered_paper_keeps_its_coverage_when_its_pdf_disappears(paths, services):
    """The reviewer's case: PDF gone locally, download hits a connection error, but a
    successful GROBID extraction is cached. The paper must stay, from the cache."""
    write_v1(paths, IDS[:2])
    write_exclusions(paths, [exclusion("2401.00003")])
    assert publish_run(paths)["publication"].published

    (paths.pdf_dir / "2401.00003.pdf").unlink()
    services.fail_download("2401.00003")
    result = publish_run(paths)

    o = {x["arxiv_id"]: x for x in result["report"]["outcomes"]}["2401.00003"]
    assert (o["pdf"], o["extraction"], o["inputs_complete"]) == ("unavailable", "grobid_cache", True)
    assert result["publication"].published
    assert "2401.00003" in corpus.load_coverage(current(paths))["body"]


def test_a_temporary_download_outage_keeps_the_run_staged(paths, services):
    write_v1(paths, IDS[:2])
    write_exclusions(paths, [exclusion("2401.00003", reason="pdf_unavailable")])  # even if someone approved it
    services.fail_download("2401.00003")

    pub = publish_run(paths)["publication"]

    assert not pub.published
    assert any("inputs incomplete" in p for p in pub.problems)


def test_an_edit_between_inspection_and_stamping_is_not_published(paths, services):
    """The validator checked one version of the file; the file then changed before the stamp."""
    def validator_then_edit(staging):
        candidate = corpus.read_candidate(staging)            # what it actually inspected
        child = staging / "chunks_child.json"
        child.write_text(child.read_text(encoding="utf-8").replace("Solitons", "TAMPERED"), encoding="utf-8")
        return {"validator": "test", "passed": True, "problems": [], "validated_files": candidate.hashes}

    result = run(paths, publish=True, validator=validator_then_edit)

    saved = json.loads((result["staging_dir"] / corpus.VALIDATION_FILE).read_text(encoding="utf-8"))
    assert saved["validated_files"] != corpus.file_hashes(result["staging_dir"])  # the stamp was kept as returned
    assert result["publication"].problems == ["the staged files differ from the bytes the validator inspected"]
    assert not (paths.corpus_dir / corpus.POINTER_NAME).exists()


def test_a_validation_result_must_name_the_files_it_inspected(paths, services):
    result = run(paths, publish=True, validator=lambda d: {"passed": True, "problems": []})
    assert not result["publication"].published
    assert result["publication"].problems[0].startswith("the validation result doesn't name the files it inspected")

    partial = run(paths, publish=True, validator=lambda d: {
        "passed": True, "validated_files": {"chunks_child.json": corpus.sha256_file(d / "chunks_child.json")}})
    assert not partial["publication"].published


def test_an_edit_after_the_move_is_caught_before_current_switches(paths, services, monkeypatch):
    first = publish_run(paths)["run_id"]
    candidate = run(paths, validator=passing_validator)
    real = os.replace

    def move_then_edit(src, dst):
        real(src, dst)
        if Path(src) == candidate["staging_dir"]:  # the generation folder just moved in
            child = Path(dst) / "chunks_child.json"
            child.write_text(child.read_text(encoding="utf-8").replace("Solitons", "TAMPERED"), encoding="utf-8")
    monkeypatch.setattr(os, "replace", move_then_edit)

    pub = corpus.publish(candidate["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    assert not pub.published and "files changed during publication" in pub.problems[0]
    assert candidate["staging_dir"].exists() and not (paths.corpus_dir / candidate["run_id"]).exists()
    _assert_current_is_complete(paths, first)
    assert "TAMPERED" not in current(paths).child.read_text(encoding="utf-8")


def test_a_gateway_timeout_keeps_the_run_staged(paths, services):
    services.grobid("2401.00002", 504, 504, 504)

    result = publish_run(paths)

    o = {x["arxiv_id"]: x for x in result["report"]["outcomes"]}["2401.00002"]
    assert o["grobid"]["fallback_reason"] == "grobid_transient" and not o["inputs_complete"]
    assert not result["publication"].published
    assert not (paths.grobid_dir / "2401.00002.json").exists()  # a gateway error is not cached


# --- Stage B review, round 2 ---------------------------------------------------------------------

def _failing_copy(staging_dir):
    good = json.loads((staging_dir / corpus.VALIDATION_FILE).read_text(encoding="utf-8"))
    return json.dumps({**good, "passed": False, "problems": ["a second validation failed"]})


def test_a_validation_report_replaced_before_the_lock_is_judged_as_replaced(paths, services, monkeypatch):
    """The reviewer's case: a passing report is replaced by a failing one before the lock."""
    first = publish_run(paths)["run_id"]
    candidate = run(paths, validator=passing_validator)
    report = candidate["staging_dir"] / corpus.VALIDATION_FILE
    failing = _failing_copy(candidate["staging_dir"])
    real_lock = corpus.exclusive_lock

    def replace_then_lock(path):
        report.write_text(failing, encoding="utf-8")
        return real_lock(path)
    monkeypatch.setattr(corpus, "exclusive_lock", replace_then_lock)

    pub = corpus.publish(candidate["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    assert not pub.published
    assert pub.problems == ["validation did not pass: a second validation failed"]
    _assert_current_is_complete(paths, first)


def test_a_validation_report_replaced_after_it_was_read_is_caught_before_current_switches(
        paths, services, monkeypatch):
    """Decided from a passing report; a failing one replaces it before the move: the check
    after the move sees bytes that differ from the ones decided on."""
    first = publish_run(paths)["run_id"]
    candidate = run(paths, validator=passing_validator)
    report = candidate["staging_dir"] / corpus.VALIDATION_FILE
    failing = _failing_copy(candidate["staging_dir"])
    real_resolve = corpus.resolve_corpus

    def resolve_then_replace(*a, **k):  # runs under the lock, after the candidate was read
        report.write_text(failing, encoding="utf-8")
        return real_resolve(*a, **k)
    monkeypatch.setattr(corpus, "resolve_corpus", resolve_then_replace)

    pub = corpus.publish(candidate["staging_dir"], paths.corpus_dir, paths.v1_chunks_dir, paths.exclusions_file)

    assert not pub.published and "files changed during publication" in pub.problems[0]
    assert candidate["staging_dir"].exists() and not (paths.corpus_dir / candidate["run_id"]).exists()
    _assert_current_is_complete(paths, first)


def test_a_published_generation_records_the_validation_report_it_was_judged_on(paths, services):
    result = publish_run(paths)
    root = current(paths).root
    saved = (root / corpus.VALIDATION_FILE).read_bytes()
    manifest = json.loads((root / corpus.GENERATION_FILE).read_text(encoding="utf-8"))
    assert json.loads(saved)["passed"] is True
    assert manifest["files"][corpus.VALIDATION_FILE] == {"sha256": corpus.sha256_bytes(saved), "bytes": len(saved)}
    assert result["publication"].published
