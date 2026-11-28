"""Tests for the curated seed list and its title checks (plan item 1.2). No network."""
import json
import re
from types import SimpleNamespace

import pytest

from src.config import SEED_YEAR_BAND
from src.ingestion import fetch_seed_papers as fsp


def _seed_records():
    return [{"arxiv_id": s["id"], "title": s["title"], "published": "2017-06-12 00:00:00+00:00",
             "year_band": SEED_YEAR_BAND, "is_seed": True} for s in fsp.SEED_PAPERS]


def _by_id(records, arxiv_id):
    return next(r for r in records if r["arxiv_id"] == arxiv_id)


# --- the list itself ---------------------------------------------------------------

def test_seed_list_is_complete_and_unique():
    ids = [s["id"] for s in fsp.SEED_PAPERS]
    assert len(ids) == 24
    assert len(set(ids)) == 24
    for s in fsp.SEED_PAPERS:
        assert s["label"].strip() and s["title"].strip()
        assert re.fullmatch(r"\d{4}\.\d{4,5}", s["id"]), s["id"]  # clean IDs, no version suffix


@pytest.mark.parametrize("arxiv_id,label,title_start", [
    ("2005.00796", "SimpleTOD", "A Simple Language Model for Task-Oriented Dialogue"),
    ("2112.09332", "WebGPT", "WebGPT: Browser-assisted"),
    ("1906.00300", "ORQA", "Latent Retrieval for Weakly Supervised"),
])
def test_three_mislabelled_seeds_are_corrected(arxiv_id, label, title_start):
    s = next(s for s in fsp.SEED_PAPERS if s["id"] == arxiv_id)
    assert s["label"] == label
    assert s["title"].startswith(title_start)


def test_title_match_ignores_case_and_line_wrapping():
    assert fsp.title_matches("Attention Is All You Need", "Attention is all\n  you need")
    assert not fsp.title_matches("Attention Is All You Need", "Attention Is Not All You Need")


# --- checking local data -------------------------------------------------------------------

def test_check_seeds_passes_on_correct_records():
    assert fsp.check_seeds(_seed_records() + [{"arxiv_id": "2401.00001", "title": "x"}]) == []


def test_check_seeds_flags_each_problem():
    records = _seed_records()
    _by_id(records, "2005.00796")["title"] = "Dense Passage Retrieval for Open-Domain Question Answering"
    del _by_id(records, "1810.04805")["is_seed"]
    _by_id(records, "1706.03762")["year_band"] = "2019-2020-foundational"
    records.append({"arxiv_id": "2401.00001", "title": "x", "is_seed": True})

    problems = fsp.check_seeds(records)

    assert len(problems) == 4
    for needle in ["2005.00796", "1810.04805", "1706.03762", "2401.00001"]:
        assert any(needle in p for p in problems)


def test_check_seeds_missing_seed_only_matters_when_required():
    records = [r for r in _seed_records() if r["arxiv_id"] != "1512.03385"]
    assert any("1512.03385" in p for p in fsp.check_seeds(records))
    assert fsp.check_seeds(records, require_all=False) == []


def test_check_local_files_counts_problems(tmp_path):
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps(_seed_records()), encoding="utf-8")
    records = _seed_records()
    _by_id(records, "2112.09332")["title"] = "Training language models to follow instructions"
    bad.write_text(json.dumps(records), encoding="utf-8")

    assert fsp.check_local_files([good]) == 0
    assert fsp.check_local_files([good, bad]) == 1
    assert fsp.check_local_files([good, bad, tmp_path / "missing.json"]) == 2  # missing counts


def test_check_command_fails_when_the_files_are_missing(tmp_path, monkeypatch):
    """A fresh checkout has no data files (git-ignored); --check must not report success."""
    monkeypatch.setattr(fsp, "METADATA_FILE", tmp_path / "papers_metadata.json")
    monkeypatch.setattr(fsp, "ENRICHED_FILE", tmp_path / "papers_enriched.json")
    assert fsp.check_local_files([fsp.METADATA_FILE, fsp.ENRICHED_FILE]) == 2
    assert fsp.main(["--check"]) == 1

    for f in (fsp.METADATA_FILE, fsp.ENRICHED_FILE):
        f.write_text(json.dumps(_seed_records()), encoding="utf-8")
    assert fsp.main(["--check"]) == 0


def test_check_seeds_recognizes_a_seed_stored_with_a_version_suffix():
    records = _seed_records()
    _by_id(records, "1706.03762")["arxiv_id"] = "1706.03762v5"
    assert fsp.check_seeds(records) == []


# --- fetching -----------------------------------------------------------------------------------

def _fake_result(arxiv_id, title):
    return SimpleNamespace(
        entry_id=f"http://arxiv.org/abs/{arxiv_id}v1", title=title,
        authors=[SimpleNamespace(name="A. Author")], published="2017-06-12 00:00:00+00:00",
        updated="2017-06-12 00:00:00+00:00", categories=["cs.CL"], primary_category="cs.CL",
        pdf_url=f"http://arxiv.org/pdf/{arxiv_id}v1", summary="An abstract.", comment=None,
    )


@pytest.fixture
def fake_arxiv(monkeypatch):
    """Replace the arXiv client; `answers` maps ID -> title the fake arXiv returns."""
    answers = {}
    calls = []

    class Client:
        def __init__(self, *a, **k):
            pass

        def results(self, search):
            (arxiv_id,) = search.id_list
            calls.append(arxiv_id)
            return iter([_fake_result(arxiv_id, answers[arxiv_id])])

    monkeypatch.setattr(fsp.arxiv, "Client", Client)
    monkeypatch.setattr(fsp.arxiv, "Search", lambda id_list: SimpleNamespace(id_list=id_list))
    monkeypatch.setattr(fsp.time, "sleep", lambda s: None)
    return SimpleNamespace(answers=answers, calls=calls)


def test_fetch_adds_a_missing_seed_with_the_right_title(tmp_path, fake_arxiv):
    meta = tmp_path / "papers_metadata.json"
    meta.write_text(json.dumps([r for r in _seed_records() if r["arxiv_id"] != "1512.03385"]), encoding="utf-8")
    fake_arxiv.answers["1512.03385"] = "Deep Residual Learning for Image Recognition"

    added = fsp.fetch_seed_papers(meta)

    assert [p["arxiv_id"] for p in added] == ["1512.03385"]
    assert added[0]["is_seed"] is True and added[0]["year_band"] == SEED_YEAR_BAND
    assert fake_arxiv.calls == ["1512.03385"]  # seeds already present are not re-fetched
    assert fsp.check_seeds(json.loads(meta.read_text(encoding="utf-8"))) == []


def test_fetch_refuses_a_paper_with_the_wrong_title(tmp_path, fake_arxiv):
    meta = tmp_path / "papers_metadata.json"
    meta.write_text(json.dumps([r for r in _seed_records() if r["arxiv_id"] != "2005.00796"]), encoding="utf-8")
    before = meta.read_bytes()
    fake_arxiv.answers["2005.00796"] = "A Simple Language Model for Task-Oriented Dialogue (wrong edition)"

    added = fsp.fetch_seed_papers(meta)

    assert added == []
    assert meta.read_bytes() == before


def test_fetch_stops_before_any_network_call_if_local_seeds_disagree(tmp_path, fake_arxiv):
    records = _seed_records()
    _by_id(records, "1906.00300")["title"] = "Natural Questions: a Benchmark for Question Answering Research"
    meta = tmp_path / "papers_metadata.json"
    meta.write_text(json.dumps(records), encoding="utf-8")
    before = meta.read_bytes()

    with pytest.raises(fsp.SeedCheckError, match="1906.00300"):
        fsp.fetch_seed_papers(meta)

    assert fake_arxiv.calls == []
    assert meta.read_bytes() == before
