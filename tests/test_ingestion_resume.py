"""
Resuming from files that already contain versioned IDs (plan item 1.3, review round 2).

The S2 enricher and the diverse fetcher both resume from files they wrote before.
They must match those rows by the same clean ID as the metadata, so a stored
"2401.12345v2" is recognized as paper 2401.12345. No network: S2 and arXiv are faked.
"""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.ingestion import diverse_fetcher as df
from src.ingestion import semantic_scholar as s2
from src.ingestion.metadata import load_metadata

RECORD = {"arxiv_id": "2401.12345v2", "title": "Cached paper", "published": "2024-01-01 00:00:00+00:00",
          "abstract": "An abstract.", "year_band": "2023-2024-llm-rag"}
CACHED_FOUND = {**RECORD, "citation_count": 37, "influential_citation_count": 3, "s2_status": "found",
                "s2_tldr": "tl;dr", "arxiv_reference_count": 1}
CACHED_REFS = {"2401.12345v2": {"arxiv_id": "2401.12345v2", "title": "Cached paper", "citation_count": 37,
                                "influential_citation_count": 3, "references": [{"arxiv_id": "1706.03762"}]}}


# --- Semantic Scholar enrichment ---------------------------------------------------------

@pytest.fixture
def s2_files(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(s2, "get_s2_data", lambda arxiv_id, retries=3: calls.append(arxiv_id) or {"error": "not_found"})
    monkeypatch.setattr(s2.time, "sleep", lambda s: None)
    files = SimpleNamespace(meta=tmp_path / "papers_metadata.json", enriched=tmp_path / "papers_enriched.json",
                            refs=tmp_path / "paper_references.json", calls=calls)
    files.meta.write_text(json.dumps([RECORD]), encoding="utf-8")
    files.enriched.write_text(json.dumps([CACHED_FOUND]), encoding="utf-8")
    files.refs.write_text(json.dumps(CACHED_REFS), encoding="utf-8")
    return files


def _run(f):
    s2.enrich_corpus(f.meta, f.enriched, f.refs)
    return (json.loads(f.enriched.read_text(encoding="utf-8")), json.loads(f.refs.read_text(encoding="utf-8")))


def test_s2_resume_keeps_a_cached_versioned_result_with_zero_api_calls(s2_files):
    enriched, refs = _run(s2_files)

    assert s2_files.calls == []
    assert [(r["arxiv_id"], r["s2_status"], r["citation_count"], r["s2_tldr"]) for r in enriched] == \
           [("2401.12345", "found", 37, "tl;dr")]
    assert list(refs) == ["2401.12345"]
    assert refs["2401.12345"]["arxiv_id"] == "2401.12345"
    assert refs["2401.12345"]["citation_count"] == 37
    assert refs["2401.12345"]["references"] == [{"arxiv_id": "1706.03762"}]


def test_s2_still_fetches_a_paper_that_is_not_cached(s2_files):
    s2_files.meta.write_text(json.dumps([RECORD, {**RECORD, "arxiv_id": "2402.00001v1", "title": "New"}]),
                             encoding="utf-8")

    enriched, refs = _run(s2_files)

    assert s2_files.calls == ["2402.00001"]  # only the uncached paper, by its clean ID
    assert [r["arxiv_id"] for r in enriched] == ["2401.12345", "2402.00001"]
    assert enriched[0]["citation_count"] == 37


def test_s2_refuses_two_cached_rows_for_one_paper(s2_files):
    s2_files.enriched.write_text(json.dumps([CACHED_FOUND, {**CACHED_FOUND, "arxiv_id": "2401.12345v1"}]),
                                 encoding="utf-8")
    with pytest.raises(ValueError, match="2401.12345"):
        _run(s2_files)
    assert s2_files.calls == []


def test_s2_refuses_two_reference_entries_for_one_paper(s2_files):
    refs = {**CACHED_REFS, "2401.12345v1": CACHED_REFS["2401.12345v2"]}
    s2_files.refs.write_text(json.dumps(refs), encoding="utf-8")
    with pytest.raises(ValueError, match="2401.12345"):
        _run(s2_files)


# --- diverse corpus fetcher ---------------------------------------------------------------

def _arxiv_result(entry_id):
    when = datetime(2024, 3, 1, tzinfo=timezone.utc)
    return SimpleNamespace(
        entry_id=f"http://arxiv.org/abs/{entry_id}", title=f"Paper {entry_id}", authors=[SimpleNamespace(name="A")],
        published=when, updated=when, categories=["cs.CL"], primary_category="cs.CL",
        pdf_url=f"http://arxiv.org/pdf/{entry_id}", summary="An abstract long enough to pass the filter. " * 4,
        comment=None,
    )


def test_fetching_another_version_of_a_paper_keeps_one_row(tmp_path, monkeypatch):
    meta = tmp_path / "papers_metadata.json"
    meta.write_text(json.dumps([RECORD]), encoding="utf-8")
    results = [_arxiv_result("2401.12345v3"), _arxiv_result("2402.00001v1")]

    class Client:
        def __init__(self, *a, **k):
            pass

        def results(self, search):
            return iter(results)
    monkeypatch.setattr(df.arxiv, "Client", Client)
    monkeypatch.setattr(df.time, "sleep", lambda s: None)

    df.fetch_diverse_corpus(tmp_path, [{"start": "2024", "end": "2024", "target": 5, "label": "2023-2024-llm-rag"}])

    rows = json.loads(meta.read_text(encoding="utf-8"))
    assert [r["arxiv_id"] for r in rows] == ["2401.12345v2", "2402.00001"]  # v3 not added again
    assert rows[0] == RECORD  # the existing row is written back unchanged
    assert [p["arxiv_id"] for p in load_metadata(meta)] == ["2401.12345", "2402.00001"]  # and the file loads
