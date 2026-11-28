"""
Tests for paper IDs and filesystem-safe names (plan item 1.3).

The main tests write the raw ID, version suffix included, into the metadata
file, exactly as a fetcher could, and check that one clean ID comes out
everywhere: PDF storage -> GROBID extraction -> the cached extraction -> chunk
creation, the PyMuPDF fallback, and the pipeline function itself. All offline:
the arXiv download and the GROBID server are faked, in temp folders.
"""
import json
import time
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest

from src.ingestion import grobid_chunker as gc
from src.ingestion import grobid_extractor as ge
from src.ingestion import pdf_downloader as dl
from src.ingestion import pipeline as pl
from src.ingestion import pymupdf_fallback as pf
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


# --- end to end -----------------------------------------------------------------------------

PARA1 = "Solitons are localized waves that keep their shape while they travel. " * 4
PARA2 = "Integrable lattice equations admit infinitely many conserved quantities. " * 4
TEI = f"""<TEI xmlns="http://www.tei-c.org/ns/1.0"><teiHeader><fileDesc><titleStmt>
<title level="a" type="main">Discrete solitons</title></titleStmt></fileDesc>
<profileDesc><abstract><p>We study discrete soliton equations and their conserved quantities.</p></abstract>
</profileDesc></teiHeader><text><body><div><head n="1">Introduction</head>
<p>{PARA1}</p><p>{PARA2}</p></div></body></text></TEI>"""


def _tiny_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    lines = ["Discrete solitons", "1 Introduction"] + [
        "Solitons are localized waves that keep their shape while they travel",
        "through a medium. Integrable lattice equations admit infinitely many",
        "conserved quantities, which explains why such waves are so stable and",
        "why they can pass through each other without losing their identity.",
        "We describe the discrete case and compare it with the continuous one.",
    ]
    page.insert_text((72, 72), "\n".join(lines), fontsize=10)
    data = doc.tobytes()
    doc.close()
    return data


def _metadata(raw_id: str) -> dict:
    """A metadata record holding the RAW ID, version suffix included (not pre-cleaned)."""
    return {
        "arxiv_id": raw_id, "title": "Discrete solitons (metadata title)", "authors": ["A. Author"],
        "published": "1999-01-05 00:00:00+00:00", "categories": ["solv-int"], "primary_category": "solv-int",
        "pdf_url": f"http://arxiv.org/pdf/{raw_id}", "abstract": "Metadata abstract about discrete solitons.",
    }


def _assert_chunks_carry(paper_id, abstract, parents, children):
    assert [c["chunk_id"] for c in abstract] == [f"{paper_id}::abstract"]
    assert parents and children
    for c in abstract + parents + children:
        assert c["arxiv_id"] == paper_id
        assert parse_chunk_id(c["chunk_id"])["paper_id"] == paper_id
    parent_ids = {p["chunk_id"] for p in parents}
    for c in children:
        assert get_parent_id_from_child(c["chunk_id"]) == c["parent_chunk_id"]
        assert c["parent_chunk_id"] in parent_ids


@pytest.fixture
def fake_grobid(monkeypatch):
    posts = []

    def post(url, files=None, data=None, timeout=None):
        posts.append(url)
        return SimpleNamespace(status_code=200, text=TEI)

    monkeypatch.setattr(ge, "check_grobid_alive", lambda: True)
    monkeypatch.setattr(ge.requests, "post", post)
    return posts


@pytest.fixture
def fake_download(monkeypatch):
    urls = []
    pdf_bytes = _tiny_pdf()

    def get(url, **kw):
        urls.append(url)
        return SimpleNamespace(content=pdf_bytes, raise_for_status=lambda: None)

    monkeypatch.setattr(dl.requests, "get", get)
    return urls


@pytest.mark.parametrize("raw_id", RAW_IDS)
def test_id_survives_storage_extraction_cache_and_chunking(raw_id, tmp_path, fake_download, fake_grobid):
    paper_id, stored = clean_id(raw_id), id_to_filename(clean_id(raw_id))
    pdf_dir, grobid_dir, chunks_dir = tmp_path / "pdfs", tmp_path / "grobid", tmp_path / "chunks"
    meta_file = tmp_path / "papers_metadata.json"
    meta_file.write_text(json.dumps([_metadata(raw_id)]), encoding="utf-8")

    # 1. PDF storage: one flat file named for the clean ID; the versioned URL is what's downloaded
    assert dl.download_pdfs(meta_file, pdf_dir, delay=0) == {"success": [paper_id], "failed": []}
    assert fake_download == [f"http://arxiv.org/pdf/{raw_id}"]
    assert sorted(p.name for p in pdf_dir.iterdir()) == sorted([f"{stored}.pdf", "download_results.json"])

    # 2. extraction, saved under the safe name, holding the full ID
    first = ge.extract_all_with_grobid(pdf_dir, grobid_dir, delay=0)
    assert [r["arxiv_id"] for r in first] == [paper_id]
    assert sorted(p.name for p in grobid_dir.iterdir()) == [f"{stored}.json"]
    assert json.loads((grobid_dir / f"{stored}.json").read_text(encoding="utf-8"))["arxiv_id"] == paper_id

    # 3. a second run is served from the cache, unchanged
    again = ge.extract_all_with_grobid(pdf_dir, grobid_dir, delay=0)
    assert len(fake_grobid) == 1
    assert again == first

    # 4. chunk creation from the cache: chunk fields and chunk IDs use the same clean ID,
    #    and the metadata is found by it
    chunks = gc.chunk_all(grobid_dir, chunks_dir, meta_file)
    _assert_chunks_carry(paper_id, chunks["abstract_chunks"], chunks["parent_chunks"], chunks["child_chunks"])
    assert len(chunks["child_chunks"]) == 2
    assert chunks["abstract_chunks"][0]["title"] == "Discrete solitons (metadata title)"


@pytest.mark.parametrize("raw_id", RAW_IDS)
def test_id_survives_the_pymupdf_fallback(raw_id, tmp_path):
    paper_id = clean_id(raw_id)
    pdf_dir = tmp_path / "pdfs"
    pdf_dir.mkdir()
    (pdf_dir / f"{id_to_filename(paper_id)}.pdf").write_bytes(_tiny_pdf())
    meta_file = tmp_path / "papers_metadata.json"
    meta_file.write_text(json.dumps([_metadata(raw_id)]), encoding="utf-8")
    metadata_map = {p["arxiv_id"]: p for p in load_metadata(meta_file)}  # as the pipeline builds it

    abstract, parents, children = pf.run_pymupdf_fallback([paper_id], metadata_map, pdf_dir)

    _assert_chunks_carry(paper_id, abstract, parents, children)
    assert abstract[0]["title"] == "Discrete solitons (metadata title)"


def test_extractors_and_chunkers_refuse_a_versioned_id(tmp_path):
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(_tiny_pdf())
    with pytest.raises(ValueError):
        ge.process_pdf_with_grobid(pdf, "2401.12345v2")
    with pytest.raises(ValueError):
        pf.extract_and_chunk(pdf, {}, "2401.12345v2")
    with pytest.raises(ValueError):
        gc.chunk_paper({"arxiv_id": "2401.12345v2", "sections": []}, {})


def test_pipeline_with_versioned_ids_in_metadata(tmp_path, monkeypatch, fake_download):
    """The pipeline function itself, one paper via GROBID and one via the PyMuPDF fallback."""
    raw_ids = ["solv-int/9901001v2", "2401.12345v3"]
    clean = {clean_id(r) for r in raw_ids}
    meta_file, pdf_dir = tmp_path / "papers_metadata.json", tmp_path / "pdfs"
    grobid_dir, chunks_dir = tmp_path / "grobid", tmp_path / "chunks"
    meta_file.write_text(json.dumps([_metadata(r) for r in raw_ids]), encoding="utf-8")
    for name, value in [("METADATA_FILE", meta_file), ("PDF_DIR", pdf_dir),
                        ("GROBID_DIR", grobid_dir), ("CHUNKS_DIR", chunks_dir)]:
        monkeypatch.setattr(pl, name, value)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def post(url, files=None, data=None, timeout=None):  # GROBID fails on the new-style paper
        if files["input"][0].startswith("2401"):
            return SimpleNamespace(status_code=500, text="")
        return SimpleNamespace(status_code=200, text=TEI)
    monkeypatch.setattr(pl, "check_grobid_alive", lambda: True)
    monkeypatch.setattr(ge, "check_grobid_alive", lambda: True)
    monkeypatch.setattr(ge.requests, "post", post)

    # WORKAROUND, remove in plan 1.5 (Stage B): v1 picks targets from PDFs already on
    # disk before its download step, so a single run would process nothing. Download
    # first, then run. Once 1.5 lands, this becomes one run_full_pipeline() call.
    dl.download_pdfs(meta_file, pdf_dir, delay=0)
    result = pl.run_full_pipeline(skip_download=True)

    assert sorted(fake_download) == sorted(f"http://arxiv.org/pdf/{r}" for r in raw_ids)
    assert (result["stats"]["total_papers"], result["stats"]["grobid_papers"],
            result["stats"]["fallback_papers"]) == (2, 1, 1)
    saved = {t: json.loads((chunks_dir / f"chunks_{t}.json").read_text(encoding="utf-8"))
             for t in ("abstract", "parent", "child")}
    for paper_id in clean:
        _assert_chunks_carry(paper_id, *[[c for c in saved[t] if c["arxiv_id"] == paper_id]
                                         for t in ("abstract", "parent", "child")])
    assert {c["arxiv_id"] for t in saved for c in saved[t]} == clean
    methods = {c["arxiv_id"]: c["extraction_method"] for c in saved["child"]}
    assert methods == {"solv-int/9901001": "grobid", "2401.12345": "pymupdf_fallback"}
    for f in list(pdf_dir.glob("*.pdf")) + list(grobid_dir.glob("*.json")):
        assert filename_to_id(f.stem) in clean  # every stored name is a clean ID


def test_cache_file_holding_another_paper_is_rejected(tmp_path, fake_grobid):
    """A cached extraction must belong to the paper its name says."""
    pdf_dir, grobid_dir = tmp_path / "pdfs", tmp_path / "grobid"
    pdf_dir.mkdir()
    grobid_dir.mkdir()
    (pdf_dir / "solv-int_9901001.pdf").write_bytes(_tiny_pdf())
    (grobid_dir / "solv-int_9901001.json").write_text(
        json.dumps({"arxiv_id": "9901001", "extraction_status": "success", "sections": []}), encoding="utf-8")
    meta_file = tmp_path / "papers_metadata.json"
    meta_file.write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="9901001"):
        ge.extract_all_with_grobid(pdf_dir, grobid_dir, delay=0)
    with pytest.raises(ValueError, match="9901001"):
        gc.chunk_all(grobid_dir, tmp_path / "chunks", meta_file)
    assert fake_grobid == []


def test_stray_versioned_cache_name_stops_the_chunker(tmp_path):
    grobid_dir = tmp_path / "grobid"
    grobid_dir.mkdir()
    (grobid_dir / "solv-int_9901001v2.json").write_text(
        json.dumps({"arxiv_id": "solv-int/9901001v2", "extraction_status": "success", "sections": []}),
        encoding="utf-8")
    meta_file = tmp_path / "papers_metadata.json"
    meta_file.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        gc.chunk_all(grobid_dir, tmp_path / "chunks", meta_file)
