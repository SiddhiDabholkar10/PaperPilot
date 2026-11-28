"""
GROBID cache and retry policy (plan item 1.4). Offline: GROBID is a scripted fake that
returns a planned sequence of responses per PDF.
"""
import json
from types import SimpleNamespace

import pytest
import requests

from src import fileutils
from src.ingestion import grobid_extractor as ge
from src.ingestion.grobid_chunker import chunk_paper
from src.ingestion.pymupdf_fallback import extract_and_chunk
from tests.pipeline_fixtures import TEI, _tiny_pdf


class FakeGrobid:
    """Responses per PDF name: 200 / 503 / 500 / an exception class, used in order."""

    def __init__(self, monkeypatch):
        self.script, self.calls = {}, []
        monkeypatch.setattr(ge.requests, "post", self.post)

    def plan(self, arxiv_id, *responses):
        self.script[f"{ge.id_to_filename(arxiv_id)}.pdf"] = list(responses)

    def post(self, url, files=None, data=None, timeout=None):
        name = files["input"][0]
        self.calls.append(name)
        response = self.script[name].pop(0)
        if isinstance(response, type) and issubclass(response, Exception):
            raise response("simulated")
        return SimpleNamespace(status_code=response, text=TEI if response == 200 else "")

    def requests_for(self, arxiv_id):
        return self.calls.count(f"{ge.id_to_filename(arxiv_id)}.pdf")


@pytest.fixture
def grobid(monkeypatch):
    return FakeGrobid(monkeypatch)


@pytest.fixture
def dirs(tmp_path):
    pdfs, cache = tmp_path / "pdfs", tmp_path / "grobid"
    pdfs.mkdir()
    cache.mkdir()
    return SimpleNamespace(pdfs=pdfs, cache=cache)


def _pdf(dirs, arxiv_id):
    path = dirs.pdfs / f"{ge.id_to_filename(arxiv_id)}.pdf"
    path.write_bytes(_tiny_pdf())
    return path


def _cache(dirs, arxiv_id, status="success"):
    record = ge.parse_tei_xml(TEI, arxiv_id) if status == "success" else \
        {"arxiv_id": arxiv_id, "extraction_status": status, "extraction_method": "grobid"}
    ge.cache_file(dirs.cache, arxiv_id).write_text(json.dumps(record), encoding="utf-8")


def _extract(dirs, arxiv_id, waits=None, **kw):
    waits = [] if waits is None else waits
    return ge.extract_with_grobid(dirs.pdfs / f"{ge.id_to_filename(arxiv_id)}.pdf", arxiv_id, dirs.cache,
                                  sleep=waits.append, **kw)


# --- the cache -----------------------------------------------------------------------------

def test_cached_success_is_reused_without_a_request(dirs, grobid):
    _pdf(dirs, "2401.00001")
    _cache(dirs, "2401.00001")

    o = _extract(dirs, "2401.00001")

    assert (o.source, o.status, o.attempts) == ("grobid_cache", "success", [])
    assert grobid.calls == []


def test_cached_failure_is_retried_in_every_run(dirs, grobid):
    """v1 loaded any cached file, failures included, and never asked GROBID again."""
    _pdf(dirs, "2401.00002")
    _cache(dirs, "2401.00002", "http_error_500")
    grobid.plan("2401.00002", 500, 500)

    first, second = _extract(dirs, "2401.00002"), _extract(dirs, "2401.00002")

    for o in (first, second):
        assert (o.source, o.status, o.attempts) == (None, "http_error_500", ["http_error_500"])
        assert (o.cached_status, o.fallback_reason, o.inputs_complete) == ("http_error_500", "grobid_failed", True)
    assert grobid.requests_for("2401.00002") == 2  # one try per run


def test_cached_failure_that_now_succeeds_replaces_the_cache(dirs, grobid):
    _pdf(dirs, "2401.00003")
    _cache(dirs, "2401.00003", "http_error_500")
    grobid.plan("2401.00003", 200)

    o = _extract(dirs, "2401.00003")

    assert (o.source, o.cached_status, o.attempts) == ("grobid_after_retry", "http_error_500", ["success"])
    assert ge.load_cached(dirs.cache, "2401.00003")["extraction_status"] == "success"
    assert _extract(dirs, "2401.00003").source == "grobid_cache"  # and the next run reuses it
    assert grobid.requests_for("2401.00003") == 1


# --- retries within a run ----------------------------------------------------------------------

def test_transient_errors_are_retried_with_growing_waits(dirs, grobid):
    _pdf(dirs, "2401.00004")
    grobid.plan("2401.00004", 503, requests.Timeout, 200)
    waits = []

    o = _extract(dirs, "2401.00004", waits)

    assert o.attempts == ["grobid_busy", "timeout", "success"]
    assert waits == list(ge.RETRY_WAITS)
    assert (o.source, o.inputs_complete) == ("grobid_after_retry", True)


def test_transient_errors_stop_after_max_attempts_and_are_not_cached(dirs, grobid):
    _pdf(dirs, "2401.00005")
    grobid.plan("2401.00005", *([503] * ge.MAX_ATTEMPTS))

    o = _extract(dirs, "2401.00005")

    assert grobid.requests_for("2401.00005") == ge.MAX_ATTEMPTS
    assert (o.fallback_reason, o.inputs_complete) == ("grobid_transient", False)
    assert not ge.cache_file(dirs.cache, "2401.00005").exists()


def test_http_500_gets_one_try_and_is_cached_as_a_failure(dirs, grobid):
    _pdf(dirs, "2401.00006")
    grobid.plan("2401.00006", 500)
    waits = []

    o = _extract(dirs, "2401.00006", waits)

    assert (o.attempts, waits) == (["http_error_500"], [])
    assert (o.fallback_reason, o.inputs_complete) == ("grobid_failed", True)
    assert ge.load_cached(dirs.cache, "2401.00006")["extraction_status"] == "http_error_500"


def test_connection_errors_mean_grobid_is_unavailable(dirs, grobid):
    _pdf(dirs, "2401.00007")
    grobid.plan("2401.00007", *([requests.ConnectionError] * ge.MAX_ATTEMPTS))

    o = _extract(dirs, "2401.00007")

    assert o.attempts == ["connection_error"] * ge.MAX_ATTEMPTS
    assert (o.fallback_reason, o.inputs_complete) == ("grobid_unavailable", False)


def test_grobid_down_still_uses_cached_successes_and_flags_the_rest(dirs, grobid):
    for pid in ["2401.00008", "2401.00009", "2401.00010"]:
        _pdf(dirs, pid)
    _cache(dirs, "2401.00008")
    _cache(dirs, "2401.00010", "http_error_500")
    before = sorted(p.name for p in dirs.cache.iterdir())

    cached, uncached, failed = (_extract(dirs, pid, grobid_available=False)
                                for pid in ["2401.00008", "2401.00009", "2401.00010"])

    assert (cached.source, cached.inputs_complete) == ("grobid_cache", True)
    for o in (uncached, failed):
        assert (o.source, o.status, o.fallback_reason) == (None, "not_attempted", "grobid_unavailable")
        assert not o.inputs_complete
    assert failed.cached_status == "http_error_500"
    assert grobid.calls == []
    assert sorted(p.name for p in dirs.cache.iterdir()) == before  # nothing written


def test_a_crash_while_saving_leaves_the_old_cache_intact(dirs, grobid, monkeypatch):
    _pdf(dirs, "2401.00011")
    _cache(dirs, "2401.00011", "http_error_500")
    before = ge.cache_file(dirs.cache, "2401.00011").read_bytes()
    grobid.plan("2401.00011", 200)

    def crash(*a, **k):
        raise OSError("simulated crash during the swap")
    monkeypatch.setattr(fileutils.os, "replace", crash)

    with pytest.raises(OSError):
        _extract(dirs, "2401.00011")

    assert ge.cache_file(dirs.cache, "2401.00011").read_bytes() == before
    assert sorted(p.name for p in dirs.cache.iterdir()) == ["2401.00011.json"]  # no partial file left


# --- statistics ------------------------------------------------------------------------------

def test_statistics_count_real_outcomes(dirs, grobid):
    """v1 counted every cached file as a success, including cached failures."""
    ids = ["2401.00021", "2401.00022", "2401.00023", "2401.00024", "2401.00025"]
    for pid in ids:
        _pdf(dirs, pid)
    _cache(dirs, "2401.00021")
    _cache(dirs, "2401.00022")
    _cache(dirs, "2401.00023", "http_error_500")
    grobid.plan("2401.00023", 500)
    grobid.plan("2401.00024", 200)
    grobid.plan("2401.00025", *([503] * ge.MAX_ATTEMPTS))

    stats = ge.summarize([_extract(dirs, pid) for pid in ids])

    assert stats["by_source"] == {"grobid_cache": 2, "needs_fallback": 2, "grobid": 1}
    assert stats["fallback_reasons"] == {"grobid_failed": 1, "grobid_transient": 1}
    assert stats["requests"] == 1 + 1 + ge.MAX_ATTEMPTS
    assert stats["inputs_complete"] is False  # the transient failure


# --- effect on chunks ------------------------------------------------------------------------------

META = {pid: {"arxiv_id": pid, "title": f"Paper {pid}", "authors": ["A"], "published": "2024-01-01",
              "abstract": "Metadata abstract for this paper."}
        for pid in ["2401.00031", "2401.00032", "2401.00033"]}


def _chunks_by_paper(dirs):
    """Extract (with the policy) and chunk each paper; GROBID failures go to the fallback."""
    out = {}
    for pid, meta in META.items():
        o = _extract(dirs, pid)
        if o.result:
            r = chunk_paper(o.result, meta)
        else:
            r = extract_and_chunk(dirs.pdfs / f"{pid}.pdf", meta, pid)
        out[pid] = [(c["chunk_id"], c["text"], c["extraction_method"])
                    for c in r["abstract_chunks"] + r["parent_chunks"] + r["child_chunks"]]
    return out


def test_a_successful_retry_changes_only_that_papers_chunks(dirs, grobid):
    for pid in META:
        _pdf(dirs, pid)
    _cache(dirs, "2401.00031")
    _cache(dirs, "2401.00032")
    _cache(dirs, "2401.00033", "http_error_500")
    grobid.plan("2401.00033", 500, 500, 200)

    first = _chunks_by_paper(dirs)       # GROBID still fails on 00033: fallback
    replay = _chunks_by_paper(dirs)      # identical inputs
    after_retry = _chunks_by_paper(dirs)  # GROBID now succeeds on 00033

    assert replay == first  # same inputs, same chunks (IDs, text and order)
    assert {m for *_, m in first["2401.00033"]} == {"pymupdf_fallback"}
    assert {m for *_, m in after_retry["2401.00033"]} == {"grobid"}
    assert after_retry["2401.00031"] == first["2401.00031"]
    assert after_retry["2401.00032"] == first["2401.00032"]
    assert after_retry["2401.00033"] != first["2401.00033"]


# --- Stage B review, round 1 ---------------------------------------------------------------------

@pytest.mark.parametrize("code", [429, 502, 503, 504])
def test_gateway_and_throttling_errors_are_temporary(dirs, grobid, code):
    """They say nothing about whether GROBID can read the PDF."""
    _pdf(dirs, "2401.00041")
    grobid.plan("2401.00041", *([code] * ge.MAX_ATTEMPTS))

    o = _extract(dirs, "2401.00041")

    assert grobid.requests_for("2401.00041") == ge.MAX_ATTEMPTS
    assert (o.fallback_reason, o.inputs_complete) == ("grobid_transient", False)
    assert not ge.cache_file(dirs.cache, "2401.00041").exists()


def test_a_gateway_timeout_then_success_is_a_retry(dirs, grobid):
    _pdf(dirs, "2401.00042")
    grobid.plan("2401.00042", 504, 200)

    o = _extract(dirs, "2401.00042")

    assert (o.source, o.attempts) == ("grobid_after_retry", ["http_error_504", "success"])


def test_http_500_still_gets_a_single_try():
    """The two real PDF-specific failures (GROBID bug, pdfalto crash) keep the one-try policy."""
    assert "http_error_500" not in ge.TRANSIENT_STATUSES
