"""
Tests for paper IDs and filesystem-safe names (plan item 1.3).

The main tests write the raw ID, version suffix included, into the metadata
file, exactly as a fetcher could, and check that one clean ID comes out
everywhere: PDF storage -> GROBID extraction -> the cached extraction -> chunk
creation, and the PyMuPDF fallback, through the pipeline itself (one run, no PDFs on
disk beforehand). All offline: arXiv and GROBID are faked, in temp folders.
"""
import json
from pathlib import Path

import pytest

from src.ingestion import grobid_chunker as gc
from src.ingestion import grobid_extractor as ge
from src.ingestion import pymupdf_fallback as pf
from tests.pipeline_fixtures import FakeServices, PDF_BYTES, make_paths, record, run, staged, write_metadata
from src.ingestion.ids import (
    clean_id, filename_to_id, get_parent_id_from_child, id_to_filename, is_clean_id, parse_chunk_id,
    require_clean_id,
)
from src.ingestion.metadata import load_metadata

# Old-style IDs (with "/"; "solv-int" contains a "v", which broke v1), new-style, versioned.
RAW_IDS = ["solv-int/9901001v2", "hep-th/9901001", "cs/0112017v1", "2401.12345v3", "2401.12345"]


# --- the three functions -------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("2401.12345v2", "2401.12345"),
    ("2401.12345", "2401.12345"),
    ("2401.12345v12", "2401.12345"),
    ("solv-int/9901001v1", "solv-int/9901001"),
    ("solv-int/9901001", "solv-int/9901001"),
    ("hep-th/9901001v3", "hep-th/9901001"),
    ("  1706.03762v7\n", "1706.03762"),
])
def test_clean_id_strips_only_a_trailing_version(raw, expected):
    assert clean_id(raw) == expected


def test_clean_id_fixes_the_v1_bug():
    assert "solv-int/9901001v1".split("v")[0] == "sol"  # what v1 did
    assert clean_id("solv-int/9901001v1") == "solv-int/9901001"


@pytest.mark.parametrize("raw", ["", "   ", "v2"])
def test_clean_id_rejects_empty(raw):
    with pytest.raises(ValueError):
        clean_id(raw)


@pytest.mark.parametrize("paper_id,name", [
    ("2401.12345", "2401.12345"),
    ("solv-int/9901001", "solv-int_9901001"),
    ("cs/0112017", "cs_0112017"),
])
def test_id_to_filename_and_back(paper_id, name):
    assert id_to_filename(paper_id) == name
    assert filename_to_id(name) == paper_id


@pytest.mark.parametrize("raw", RAW_IDS)
def test_round_trip_through_a_real_file_name(raw):
    """Path(...).stem of '<name>.pdf' is safe, even for new-style IDs with a dot."""
    paper_id = clean_id(raw)
    assert filename_to_id(Path(f"{id_to_filename(paper_id)}.pdf").stem) == paper_id
    assert "/" not in id_to_filename(paper_id)


@pytest.mark.parametrize("bad", ["", " 2401.12345", "has_underscore", "a:b", "a\\b", 'a"b', "a*b"])
def test_id_to_filename_refuses_ids_that_could_not_be_reversed(bad):
    with pytest.raises(ValueError):
        id_to_filename(bad)


@pytest.mark.parametrize("versioned", ["2401.12345v2", "solv-int/9901001v1"])
def test_files_are_only_named_for_clean_ids(versioned):
    assert not is_clean_id(versioned)
    with pytest.raises(ValueError):
        require_clean_id(versioned)
    with pytest.raises(ValueError):
        id_to_filename(versioned)
    with pytest.raises(ValueError):  # a stray versioned file name is not decoded into an ID
        filename_to_id(versioned.replace("/", "_"))


@pytest.mark.parametrize("bad", ["a/b", "a\\b", "x:y"])
def test_filename_to_id_refuses_names_it_did_not_make(bad):
    with pytest.raises(ValueError):
        filename_to_id(bad)


# --- the metadata boundary -------------------------------------------------------------

def test_load_metadata_cleans_ids_and_keeps_everything_else(tmp_path):
    records = [{"arxiv_id": "solv-int/9901001v2", "pdf_url": "http://arxiv.org/pdf/solv-int/9901001v2",
                "title": "T"}, {"arxiv_id": "2401.12345", "pdf_url": "u", "title": "U"}]
    f = tmp_path / "papers_metadata.json"
    f.write_text(json.dumps(records), encoding="utf-8")
    before = f.read_bytes()

    loaded = load_metadata(f)

    assert [p["arxiv_id"] for p in loaded] == ["solv-int/9901001", "2401.12345"]
    assert loaded[0]["pdf_url"] == "http://arxiv.org/pdf/solv-int/9901001v2"  # download URL keeps its version
    assert loaded[0]["title"] == "T"
    assert f.read_bytes() == before  # the file is only read


def test_load_metadata_refuses_two_versions_of_one_paper(tmp_path):
    f = tmp_path / "papers_metadata.json"
    f.write_text(json.dumps([{"arxiv_id": "2401.12345v1"}, {"arxiv_id": "2401.12345v2"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="2401.12345"):
        load_metadata(f)


# --- end to end, through the pipeline --------------------------------------------------------

@pytest.fixture
def services(monkeypatch):
    return FakeServices(monkeypatch)


def _assert_chunks_carry(paper_id, chunks):
    abstract, parents, children = chunks["abstract"], chunks["parent"], chunks["child"]
    assert [c["chunk_id"] for c in abstract] == [f"{paper_id}::abstract"]
    assert parents and children
    for c in abstract + parents + children:
        assert c["arxiv_id"] == paper_id
        assert parse_chunk_id(c["chunk_id"])["paper_id"] == paper_id
    parent_ids = {p["chunk_id"] for p in parents}
    for c in children:
        assert get_parent_id_from_child(c["chunk_id"]) == c["parent_chunk_id"]
        assert c["parent_chunk_id"] in parent_ids


@pytest.mark.parametrize("raw_id", RAW_IDS)
def test_id_survives_download_extraction_cache_and_chunking(raw_id, tmp_path, services):
    paper_id, stored = clean_id(raw_id), id_to_filename(clean_id(raw_id))
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(raw_id)])

    first = run(paths)  # one run, no PDF on disk beforehand

    # PDF storage: one flat file named for the clean ID; the versioned URL is what's downloaded
    assert services.downloads == [f"http://arxiv.org/pdf/{raw_id}"]
    assert sorted(p.name for p in paths.pdf_dir.iterdir()) == [f"{stored}.pdf"]
    # extraction cached under the safe name, holding the full clean ID
    assert sorted(p.name for p in paths.grobid_dir.iterdir()) == [f"{stored}.json"]
    assert ge.load_cached(paths.grobid_dir, paper_id)["arxiv_id"] == paper_id
    # chunk fields and chunk IDs use the same clean ID, and the metadata is found by it
    chunks = staged(first)
    _assert_chunks_carry(paper_id, chunks)
    assert chunks["abstract"][0]["title"] == f"Title of {raw_id}"
    assert first["report"]["targets"] == [paper_id]
    assert first["report"]["outcomes"][0]["extraction"] == "grobid"

    # a second run is served from the cache, unchanged
    second = run(paths)
    assert len(services.grobid_calls) == 1 and len(services.downloads) == 1
    assert second["report"]["outcomes"][0]["extraction"] == "grobid_cache"
    assert staged(second) == chunks


@pytest.mark.parametrize("raw_id", RAW_IDS)
def test_id_survives_the_pymupdf_fallback(raw_id, tmp_path, services):
    paper_id = clean_id(raw_id)
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(raw_id)])
    services.grobid(raw_id, 500)

    result = run(paths)

    assert result["report"]["outcomes"][0]["extraction"] == "pymupdf_fallback"
    chunks = staged(result)
    _assert_chunks_carry(paper_id, chunks)
    assert chunks["abstract"][0]["title"] == f"Title of {raw_id}"


def test_extractors_and_chunkers_refuse_a_versioned_id(tmp_path):
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(PDF_BYTES)
    with pytest.raises(ValueError):
        ge.process_pdf_with_grobid(pdf, "2401.12345v2")
    with pytest.raises(ValueError):
        pf.extract_and_chunk(pdf, {}, "2401.12345v2")
    with pytest.raises(ValueError):
        gc.chunk_paper({"arxiv_id": "2401.12345v2", "sections": []}, {})


def test_pipeline_with_versioned_ids_in_metadata(tmp_path, services):
    """One run, no PDFs on disk: one paper via GROBID, one via the fallback. This replaces
    the Stage A download-first workaround (plan 1.5)."""
    raw_ids = ["solv-int/9901001v2", "2401.12345v3"]
    clean = [clean_id(r) for r in raw_ids]
    paths = make_paths(tmp_path)
    write_metadata(paths, [record(r) for r in raw_ids])
    services.grobid("2401.12345", 500)  # GROBID fails on the new-style paper

    result = run(paths)

    assert services.downloads == [f"http://arxiv.org/pdf/{r}" for r in raw_ids]
    s = result["report"]["summary"]
    assert (s["pdf"], s["extraction"]) == ({"downloaded": 2}, {"grobid": 1, "pymupdf_fallback": 1})
    chunks = staged(result)
    for paper_id in clean:
        _assert_chunks_carry(paper_id, {k: [c for c in v if c["arxiv_id"] == paper_id] for k, v in chunks.items()})
    assert {c["arxiv_id"]: c["extraction_method"] for c in chunks["child"]} == \
           {"solv-int/9901001": "grobid", "2401.12345": "pymupdf_fallback"}
    for f in list(paths.pdf_dir.glob("*.pdf")) + list(paths.grobid_dir.glob("*.json")):
        assert filename_to_id(f.stem) in clean  # every stored name is a clean ID


def test_cache_file_holding_another_paper_is_rejected(tmp_path, services):
    paths = make_paths(tmp_path)
    write_metadata(paths, [record("solv-int/9901001")])
    paths.grobid_dir.mkdir()
    (paths.grobid_dir / "solv-int_9901001.json").write_text(
        json.dumps({"arxiv_id": "9901001", "extraction_status": "success", "sections": []}), encoding="utf-8")

    with pytest.raises(ValueError, match="9901001"):
        run(paths)
    assert services.grobid_calls == []


def test_a_stray_versioned_cache_file_is_never_read(tmp_path, services):
    """Caches are found by the clean ID's name, so a stray versioned file can't be picked up."""
    paths = make_paths(tmp_path)
    write_metadata(paths, [record("solv-int/9901001v2")])
    paths.grobid_dir.mkdir()
    (paths.grobid_dir / "solv-int_9901001v2.json").write_text("not even JSON", encoding="utf-8")

    result = run(paths)

    assert result["report"]["outcomes"][0]["extraction"] == "grobid"
    assert (paths.grobid_dir / "solv-int_9901001.json").exists()
