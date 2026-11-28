"""
The target-list pipeline (plan item 1.5): one ordered target list, one outcome per
target, staging only. Offline, in temp folders (see tests/pipeline_fixtures.py).
"""
import json

import pytest

from src import fileutils
from src.ingestion import corpus, pipeline
from tests.pipeline_fixtures import (
    CORRUPT_PDF, FakeServices, make_paths, put_pdf, record, run, staged, write_metadata,
)


@pytest.fixture
def services(monkeypatch):
    return FakeServices(monkeypatch)


@pytest.fixture
def paths(tmp_path):
    return make_paths(tmp_path)


def _ids(chunks):
    out = []
    for c in chunks:
        if not out or out[-1] != c["arxiv_id"]:
            out.append(c["arxiv_id"])
    return out


def test_a_single_run_downloads_and_processes_new_papers(paths, services):
    """v1 chose its targets from PDFs already on disk, before downloading, so new papers were skipped."""
    write_metadata(paths, [record("2401.00001"), record("2401.00002"), record("2401.00003")])

    result = run(paths)

    assert result["report"]["summary"]["pdf"] == {"downloaded": 3}
    assert result["report"]["summary"]["papers_with_body"] == 3
    assert _ids(staged(result)["child"]) == ["2401.00001", "2401.00002", "2401.00003"]


def test_targets_follow_the_metadata_order_and_max_papers_is_a_prefix(paths, services):
    ids = ["2403.00003", "2401.00001", "2402.00002", "2404.00004"]
    write_metadata(paths, [record(i) for i in ids])

    result = run(paths, max_papers=2)

    r = result["report"]
    assert (r["run_kind"], r["targets"], r["metadata_records"]) == ("partial", ids[:2], 4)
    assert [o["arxiv_id"] for o in r["outcomes"]] == ids[:2]
    assert services.downloads == [f"http://arxiv.org/pdf/{i}" for i in ids[:2]]  # every step uses the list
    assert _ids(staged(result)["child"]) == ids[:2]  # chunks in target order, not file-name order


def test_every_target_gets_exactly_one_outcome(paths, services):
    write_metadata(paths, [record(i) for i in ["2401.00001", "2401.00002", "2401.00003", "2401.00004"]])
    put_pdf(paths, "2401.00001")              # already on disk
    services.grobid("2401.00003", 500)         # GROBID fails: fallback
    services.missing_download("2401.00004")    # arXiv has no PDF (404)

    result = run(paths)

    by_id = {o["arxiv_id"]: o for o in result["report"]["outcomes"]}
    assert len(by_id) == len(result["report"]["outcomes"]) == 4
    assert (by_id["2401.00001"]["pdf"], by_id["2401.00001"]["extraction"]) == ("cached", "grobid")
    assert (by_id["2401.00002"]["pdf"], by_id["2401.00002"]["extraction"]) == ("downloaded", "grobid")
    assert by_id["2401.00003"]["extraction"] == "pymupdf_fallback"
    assert by_id["2401.00003"]["grobid"]["fallback_reason"] == "grobid_failed"
    assert by_id["2401.00003"]["abstract_source"] == "metadata"
    assert by_id["2401.00004"]["pdf"] == "not_found"
    assert by_id["2401.00004"]["missing"] == {"body": "pdf_not_found", "abstract": "pdf_not_found"}
    s = result["report"]["summary"]
    assert s["papers_without_chunks"] == ["2401.00004"]
    assert (s["papers_with_body"], s["papers_with_abstract"]) == (3, 3)
    assert result["report"]["inputs_complete"] is True  # a confirmed 404 is an outcome, not a gap


def test_grobid_down_reuses_cached_successes_and_marks_inputs_incomplete(paths, services):
    """v1 sent every paper to the fallback when GROBID was down, ignoring the cache."""
    write_metadata(paths, [record("2401.00001"), record("2401.00002")])
    run(paths, max_papers=1)  # caches a GROBID extraction for 2401.00001
    calls_before = len(services.grobid_calls)

    result = run(paths, grobid_available=False, publish=True, validator=lambda d: {"passed": True})

    by_id = {o["arxiv_id"]: o for o in result["report"]["outcomes"]}
    assert by_id["2401.00001"]["extraction"] == "grobid_cache"
    assert by_id["2401.00001"]["inputs_complete"] is True
    assert by_id["2401.00002"]["extraction"] == "pymupdf_fallback"
    assert by_id["2401.00002"]["grobid"]["fallback_reason"] == "grobid_unavailable"
    assert by_id["2401.00002"]["inputs_complete"] is False
    assert len(services.grobid_calls) == calls_before  # GROBID was never called
    assert result["report"]["inputs_complete"] is False
    assert not result["publication"].published
    assert any("inputs incomplete" in p for p in result["publication"].problems)
    assert result["staging_dir"].exists()


def test_replaying_identical_cached_inputs_gives_identical_chunk_files(paths, services):
    write_metadata(paths, [record("2401.00001"), record("solv-int/9901001v2"), record("2401.00003")])
    services.grobid("2401.00003", 500, 500)  # fallback both times

    first, second = run(paths), run(paths)

    for name in corpus.CHUNK_FILES.values():
        assert (first["staging_dir"] / name).read_bytes() == (second["staging_dir"] / name).read_bytes()
    assert second["report"]["summary"]["extraction"] == {"grobid_cache": 2, "pymupdf_fallback": 1}


def test_a_successful_retry_changes_only_that_papers_chunks(paths, services):
    write_metadata(paths, [record("2401.00001"), record("2401.00002"), record("2401.00003")])
    services.grobid("2401.00002", 500, 200)

    before, after = staged(run(paths)), staged(run(paths))

    for kind in before:
        for pid in ("2401.00001", "2401.00003"):
            assert [c for c in after[kind] if c["arxiv_id"] == pid] == \
                   [c for c in before[kind] if c["arxiv_id"] == pid]
    assert {c["extraction_method"] for c in before["child"] if c["arxiv_id"] == "2401.00002"} == {"pymupdf_fallback"}
    assert {c["extraction_method"] for c in after["child"] if c["arxiv_id"] == "2401.00002"} == {"grobid"}


def test_skip_download_leaves_missing_pdfs_as_incomplete_inputs(paths, services):
    write_metadata(paths, [record("2401.00001"), record("2401.00002")])
    put_pdf(paths, "2401.00001")

    result = run(paths, skip_download=True)

    by_id = {o["arxiv_id"]: o for o in result["report"]["outcomes"]}
    assert by_id["2401.00002"]["pdf"] == "not_fetched"
    assert by_id["2401.00002"]["inputs_complete"] is False
    assert services.downloads == []


def test_a_run_writes_only_to_its_staging_folder(paths, services):
    write_metadata(paths, [record("2401.00001")])
    v1_before = {p.name: p.read_bytes() for p in paths.v1_chunks_dir.iterdir()}

    result = run(paths)

    assert {p.name: p.read_bytes() for p in paths.v1_chunks_dir.iterdir()} == v1_before
    assert not paths.corpus_dir.exists()
    assert sorted(p.name for p in result["staging_dir"].iterdir()) == sorted(
        [*corpus.CHUNK_FILES.values(), corpus.SOURCE_FILE, corpus.REPORT_FILE, corpus.VALIDATION_FILE])


def test_the_real_validator_is_the_default_and_a_valid_full_run_publishes(paths, services):
    """Stage C: the stand-in that never passed is gone; the plan 1.8 validator decides."""
    write_metadata(paths, [record("2401.00001")])

    result = pipeline.run_ingestion(paths=paths, sleep=lambda s: None, grobid_available=True)

    assert result["validation"]["validator"] == "stage_c_v1" and result["validation"]["passed"]
    assert result["publication"].published
    files = corpus.resolve_corpus(paths.corpus_dir, paths.v1_chunks_dir)
    # the stamp covers the source-section record too, byte for byte
    assert result["validation"]["validated_files"] == corpus.file_hashes(files.root)
    assert corpus.SOURCE_FILE in result["validation"]["validated_files"]


def test_a_full_run_that_fails_the_real_validator_stays_staged(paths, services, monkeypatch):
    write_metadata(paths, [record("2401.00001")])
    real = pipeline.chunk_paper

    def lose_a_child(paper, meta):  # a chunker bug: one child goes missing
        r = real(paper, meta)
        return {**r, "child_chunks": r["child_chunks"][1:]}
    monkeypatch.setattr(pipeline, "chunk_paper", lose_a_child)

    result = pipeline.run_ingestion(paths=paths, sleep=lambda s: None, grobid_available=True)

    assert result["report"]["run_kind"] == "full" and result["report"]["inputs_complete"]
    assert not result["validation"]["passed"] and result["validation"]["critical"]["parent_not_covered"] == 1
    assert not result["publication"].published
    assert any(p.startswith("validation did not pass: parent_not_covered") for p in result["publication"].problems)
    assert not (paths.corpus_dir / corpus.POINTER_NAME).exists()
    assert result["staging_dir"].exists()


def test_a_response_that_is_not_a_pdf_is_refused(paths, services):
    write_metadata(paths, [record("2401.00001")])
    services.pdf_content["2401.00001"] = b"<html>Too many requests</html>"

    result = run(paths)

    o = result["report"]["outcomes"][0]
    assert o["pdf"] == "unavailable" and "not a PDF" in o["pdf_error"]
    assert o["inputs_complete"] is False  # an error page says nothing about the paper
    assert not list(paths.pdf_dir.glob("*.pdf"))


def test_an_interrupted_download_never_looks_cached(paths, services, monkeypatch):
    write_metadata(paths, [record("2401.00001")])
    real_replace = fileutils.os.replace

    def crash(src, dst):
        if str(dst).endswith(".pdf"):
            raise OSError("simulated crash while saving the PDF")
        return real_replace(src, dst)
    monkeypatch.setattr(fileutils.os, "replace", crash)

    with pytest.raises(OSError):
        run(paths)

    assert not paths.pdf_dir.exists() or not list(paths.pdf_dir.iterdir())  # no partial file left


def test_a_fallback_that_cannot_read_the_pdf_is_recorded(paths, services):
    write_metadata(paths, [record("2401.00001")])
    put_pdf(paths, "2401.00001", CORRUPT_PDF)
    services.grobid("2401.00001", 500)

    o = run(paths)["report"]["outcomes"][0]

    assert o["extraction"] == "pymupdf_fallback" and o["fallback_error"]
    assert o["missing"] == {"body": "fallback_failed", "abstract": "fallback_failed"}


def test_the_report_is_valid_json_with_the_metadata_fingerprint(paths, services):
    write_metadata(paths, [record("2401.00001")])
    result = run(paths)
    saved = json.loads((result["staging_dir"] / corpus.REPORT_FILE).read_text(encoding="utf-8"))
    import hashlib
    assert saved["metadata_sha256"] == hashlib.sha256(paths.metadata_file.read_bytes()).hexdigest()
    assert saved == result["report"]


# --- Stage B review, round 1 ---------------------------------------------------------------------

def test_http_404_is_a_confirmed_missing_pdf(paths, services):
    write_metadata(paths, [record("2401.00001")])
    services.missing_download("2401.00001")

    o = run(paths)["report"]["outcomes"][0]

    assert (o["pdf"], o["inputs_complete"]) == ("not_found", True)
    assert o["missing"] == {"body": "pdf_not_found", "abstract": "pdf_not_found"}


def test_a_connection_error_is_a_temporary_outage(paths, services):
    write_metadata(paths, [record("2401.00001")])
    services.fail_download("2401.00001")

    o = run(paths)["report"]["outcomes"][0]

    assert (o["pdf"], o["inputs_complete"]) == ("unavailable", False)
    assert o["missing"]["body"] == "pdf_unavailable"


@pytest.mark.parametrize("pdf_problem", ["outage", "not_found", "downloads_off"])
def test_a_missing_pdf_with_a_successful_cache_is_still_processed(paths, services, pdf_problem):
    write_metadata(paths, [record("2401.00001")])
    before = staged(run(paths))                      # downloads, extracts and caches
    (paths.pdf_dir / "2401.00001.pdf").unlink()      # then the PDF is gone
    if pdf_problem == "outage":
        services.fail_download("2401.00001")
    elif pdf_problem == "not_found":
        services.missing_download("2401.00001")

    result = run(paths, skip_download=(pdf_problem == "downloads_off"))

    o = result["report"]["outcomes"][0]
    assert (o["extraction"], o["inputs_complete"], o["missing"]) == \
           ("grobid_cache", True, {"body": None, "abstract": None})
    assert staged(result) == before


@pytest.mark.parametrize("bad", [0, -1, -5, True, 2.5])
def test_max_papers_must_be_positive(paths, services, monkeypatch, bad):
    write_metadata(paths, [record("2401.00001"), record("2401.00002")])
    checked = []
    monkeypatch.setattr(pipeline, "check_grobid_alive", lambda: checked.append(1) or True)

    with pytest.raises(ValueError):
        pipeline.run_ingestion(max_papers=bad, paths=paths, sleep=lambda s: None)
    with pytest.raises(ValueError):
        pipeline.preview(paths, max_papers=bad)

    assert checked == [] and services.downloads == [] and not paths.staging_dir.exists()


@pytest.mark.parametrize("bad", ["0", "-1"])
def test_the_command_line_rejects_nonpositive_max_papers(bad, capsys):
    with pytest.raises(SystemExit) as e:
        pipeline.main(["--max-papers", bad])
    assert e.value.code == 2 and "must be 1 or more" in capsys.readouterr().err


def test_preview_counts_a_cached_paper_without_its_pdf_as_reuse(paths, services):
    write_metadata(paths, [record("2401.00001")])
    run(paths)
    (paths.pdf_dir / "2401.00001.pdf").unlink()
    assert pipeline.preview(paths)["papers"] == {"2401.00001": "reuse the cached GROBID extraction"}
