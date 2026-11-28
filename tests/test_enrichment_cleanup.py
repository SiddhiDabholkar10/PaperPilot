"""
Enrichment cleanup (plan Stage D: items 1.7 and 1.9). No network: S2 is faked.

1.7: `s2_topics` is gone. It read `topics`, a field the enricher never requests, so it was
     empty for every paper, and nothing reads it. The enricher must not write it, even if
     S2 sends a `topics` field, and everything else it writes must stay the same.
1.9: the OpenAlex enricher is deleted. It wrote to the same files as the S2 enricher, so
     running it would have wiped the S2 data.
"""
import importlib.util
import json

import pytest

from src import config
from src.ingestion import semantic_scholar as s2

RECORD = {"arxiv_id": "2401.12345v2", "title": "A paper", "published": "2024-01-01 00:00:00+00:00",
          "abstract": "An abstract.", "year_band": "2023-2024-llm-rag"}
CLEAN_RECORD = {**RECORD, "arxiv_id": "2401.12345"}
S2_FOUND = {
    "citationCount": 12,
    "influentialCitationCount": 2,
    "tldr": {"text": "A short summary."},
    "topics": [{"topic": {"name": "Natural language processing"}}],  # never requested; ignored
    "references": [
        {"externalIds": {"ArXiv": "1706.03762v5"}, "title": "Attention", "year": 2017, "citationCount": 100},
        {"externalIds": None, "title": "Not on arXiv", "year": 2010, "citationCount": 5},
    ],
}


def _enrich(tmp_path, monkeypatch, answer):
    calls = []
    monkeypatch.setattr(s2, "get_s2_data", lambda arxiv_id, retries=3: calls.append(arxiv_id) or answer)
    monkeypatch.setattr(s2.time, "sleep", lambda s: None)
    meta, enriched, refs = (tmp_path / n for n in ("papers_metadata.json", "papers_enriched.json",
                                                    "paper_references.json"))
    meta.write_text(json.dumps([RECORD]), encoding="utf-8")
    s2.enrich_corpus(meta, enriched, refs)
    return (calls, json.loads(enriched.read_text(encoding="utf-8")),
            json.loads(refs.read_text(encoding="utf-8")))


# --- 1.7 -----------------------------------------------------------------------------------

def test_a_found_paper_gets_no_s2_topics_and_keeps_every_other_field(tmp_path, monkeypatch):
    calls, enriched, refs = _enrich(tmp_path, monkeypatch, S2_FOUND)

    assert calls == ["2401.12345"]
    assert enriched == [{**CLEAN_RECORD, "citation_count": 12, "influential_citation_count": 2,
                         "s2_status": "found", "s2_tldr": "A short summary.", "arxiv_reference_count": 1}]
    assert refs == {"2401.12345": {
        "arxiv_id": "2401.12345", "title": "A paper", "citation_count": 12, "influential_citation_count": 2,
        "references": [{"arxiv_id": "1706.03762", "title": "Attention", "year": 2017, "citation_count": 100}]}}


def test_a_paper_s2_does_not_know_gets_no_s2_topics_either(tmp_path, monkeypatch):
    _, enriched, refs = _enrich(tmp_path, monkeypatch, {"error": "not_found"})

    assert enriched == [{**CLEAN_RECORD, "citation_count": 0, "influential_citation_count": 0,
                         "s2_status": "not_found", "s2_tldr": "", "arxiv_reference_count": 0}]
    assert refs == {}


def test_the_enricher_does_not_ask_s2_for_topics():
    # If topics are ever wanted, plan 1.7 says: request s2FieldsOfStudy and store it under
    # an accurate name (s2_fields_of_study), with a backfill that keeps the found records.
    assert "topics" not in s2.FIELDS.lower()
    assert "fieldsofstudy" not in s2.FIELDS.lower()


# --- 1.9 -----------------------------------------------------------------------------------

def test_the_openalex_enricher_is_gone():
    assert importlib.util.find_spec("src.ingestion.openalex_enricher") is None
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("src.ingestion.openalex_enricher")


def test_config_has_no_openalex_settings():
    assert [name for name in vars(config) if "OPENALEX" in name.upper()] == []
