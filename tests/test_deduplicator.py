"""Tests for the report-only duplicate check (plan item 1.1). Synthetic data only."""
import copy
import hashlib
import json

import pytest

from src.ingestion import deduplicator as dd


def _paper(arxiv_id, title, abstract):
    return {"arxiv_id": arxiv_id, "title": title, "abstract": abstract}


ATTENTION = _paper(
    "1706.03762", "Attention Is All You Need",
    "The dominant sequence transduction models are based on complex recurrent or "
    "convolutional neural networks that include an encoder and a decoder.",
)
ATTENTION_REPOST = _paper(  # same paper posted again under a new ID, title punctuation changed
    "2401.00001", "Attention is all you need!",
    "The dominant sequence transduction models are based on complex recurrent or "
    "convolutional neural networks that include an encoder and a decoder.",
)
BERT = _paper(
    "1810.04805", "BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding",
    "We introduce a new language representation model called BERT, which stands for "
    "Bidirectional Encoder Representations from Transformers.",
)
SAME_TITLE_OTHER_PAPER = _paper(  # identical title, unrelated abstract: must NOT be flagged
    "2402.00002", "Attention Is All You Need",
    "A survey of crop rotation schedules in temperate climates and their effect on soil nitrogen.",
)


def test_distinct_papers_have_no_candidates():
    r = dd.find_duplicates([ATTENTION, BERT])
    assert r["record_count"] == 2
    assert r["unique_count"] == 2
    assert r["exact_duplicate_candidates"] == []
    assert r["near_duplicate_candidates"] == []


def test_exact_duplicate_id_is_reported():
    r = dd.find_duplicates([ATTENTION, BERT, copy.deepcopy(ATTENTION)])
    assert r["exact_duplicate_candidates"] == [
        {"candidate_position": 2, "original_position": 0, "arxiv_id": "1706.03762",
         "stored_ids": ["1706.03762", "1706.03762"]}
    ]
    assert r["unique_id_count"] == 2
    assert r["unique_count"] == 2


def test_two_versions_of_one_paper_are_an_exact_duplicate():
    v1 = _paper("2401.00001v1", "Alpha beta gamma", "First abstract about one thing.")
    v2 = _paper("2401.00001v2", "A completely different title", "Another abstract entirely.")
    r = dd.find_duplicates([v1, v2])
    assert r["exact_duplicate_candidates"] == [
        {"candidate_position": 1, "original_position": 0, "arxiv_id": "2401.00001",
         "stored_ids": ["2401.00001v1", "2401.00001v2"]}
    ]


def test_near_duplicate_is_reported():
    r = dd.find_duplicates([ATTENTION, BERT, ATTENTION_REPOST])
    assert len(r["near_duplicate_candidates"]) == 1
    c = r["near_duplicate_candidates"][0]
    assert (c["candidate"], c["matches"]) == ("2401.00001", "1706.03762")
    assert c["title_sim"] > dd.TITLE_THRESHOLD and c["abstract_sim"] > dd.ABSTRACT_THRESHOLD
    assert r["unique_count"] == 2


def test_similar_title_alone_is_not_a_duplicate():
    """Both the title AND the abstract must match."""
    r = dd.find_duplicates([ATTENTION, SAME_TITLE_OTHER_PAPER])
    assert r["near_duplicate_candidates"] == []
    assert r["unique_count"] == 2


def test_find_duplicates_does_not_modify_input():
    papers = [ATTENTION, BERT, ATTENTION_REPOST, copy.deepcopy(ATTENTION)]
    before = copy.deepcopy(papers)
    dd.find_duplicates(papers)
    assert papers == before


def _write_metadata(path, papers):
    # Written the way the fetchers write it (non-ASCII kept as-is). The v1 dedup
    # re-saved without ensure_ascii=False, which changed the bytes even with 0 removals.
    path.write_text(json.dumps(papers, ensure_ascii=False, indent=2), encoding="utf-8")


def test_metadata_file_is_byte_identical_after_report(tmp_path):
    """The acceptance rule for 1.1: duplicates are reported, never removed."""
    papers = [
        ATTENTION,
        _paper("2403.00003", "Über Gödel-style résumé models", "Ein Modell für Übersetzung — naïve café."),
        ATTENTION_REPOST,
        copy.deepcopy(ATTENTION),
    ]
    meta = tmp_path / "papers_metadata.json"
    _write_metadata(meta, papers)
    before = meta.read_bytes()

    report = dd.write_dedup_report(meta, tmp_path / "dedup_report.json")

    assert meta.read_bytes() == before
    assert report["input_sha256"] == hashlib.sha256(before).hexdigest()
    assert len(report["exact_duplicate_candidates"]) == 1
    assert len(report["near_duplicate_candidates"]) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dedup_report.json", "papers_metadata.json"]


def test_report_file_contents(tmp_path):
    meta = tmp_path / "papers_metadata.json"
    _write_metadata(meta, [ATTENTION, BERT])
    report_file = tmp_path / "dedup_report.json"

    dd.write_dedup_report(meta, report_file)

    saved = json.loads(report_file.read_text(encoding="utf-8"))
    assert saved["mode"] == "report_only"
    assert saved["input_file"] == "papers_metadata.json"
    assert saved["input_sha256"] == hashlib.sha256(meta.read_bytes()).hexdigest()
    assert saved["record_count"] == 2
    assert saved["unique_count"] == 2
    assert saved["title_threshold"] == dd.TITLE_THRESHOLD
    assert saved["abstract_threshold"] == dd.ABSTRACT_THRESHOLD
    assert saved["exact_duplicate_candidates"] == []
    assert saved["near_duplicate_candidates"] == []


def test_report_defaults_to_beside_the_metadata_file(tmp_path):
    """Checking a scratch copy must never replace the corpus's own report."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    meta = scratch / "papers_metadata.json"
    _write_metadata(meta, [ATTENTION, BERT])

    dd.write_dedup_report(meta)

    assert (scratch / "dedup_report.json").exists()
    assert sorted(p.name for p in scratch.iterdir()) == ["dedup_report.json", "papers_metadata.json"]


def test_cli_report_defaults_to_beside_the_metadata_file(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(dd, "write_dedup_report", lambda m, r: seen.update(metadata=m, report=r))
    dd.main(["--metadata", str(tmp_path / "papers_metadata.json")])
    assert seen["report"] is None  # resolved to beside the metadata inside write_dedup_report

    dd.main(["--metadata", str(tmp_path / "m.json"), "--report", str(tmp_path / "elsewhere.json")])
    assert seen["report"] == tmp_path / "elsewhere.json"


def test_cli_run_on_a_scratch_file_writes_only_beside_it(tmp_path):
    meta = tmp_path / "papers_metadata.json"
    _write_metadata(meta, [ATTENTION, BERT])
    assert dd.main(["--metadata", str(meta)]) == 0
    saved = json.loads((tmp_path / "dedup_report.json").read_text(encoding="utf-8"))
    assert saved["input_sha256"] == hashlib.sha256(meta.read_bytes()).hexdigest()


def test_refuses_to_write_report_over_metadata(tmp_path):
    meta = tmp_path / "papers_metadata.json"
    _write_metadata(meta, [ATTENTION, copy.deepcopy(ATTENTION)])
    before = meta.read_bytes()
    with pytest.raises(ValueError):
        dd.write_dedup_report(meta, meta)
    assert meta.read_bytes() == before
