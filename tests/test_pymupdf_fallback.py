"""
The PyMuPDF fallback (plan items 1.4-1.6): extraction only, then the shared chunker.
It must not delete text before the chunker and the source-section record see it.
"""
import json
from pathlib import Path

import fitz
import pytest

from src.ingestion import pymupdf_fallback as pf
from src.ingestion import validator
from src.ingestion.chunker import chunk_paper, normalize
from tests.pipeline_fixtures import FakeServices, make_paths, record, run, write_metadata

SPECIAL_LINES = [
    "Tokens such as <EOS> and the comparison x < y > z appear here.",
    "E = m c 2 (1)",              # an equation line: v1 dropped it (40% letters or fewer)
    "16.308 100.00 5.624",        # a numeric table row: v1 dropped it
    "42",                         # a line holding only a number: v1 dropped it
    "Model performance improves with scale.",          # a sentence, not a heading
    "model with the same tokenizer as the policy",     # v1 turned this into a heading
    "References to prior work show the same trend.",   # v1 skipped this as a reference list
]


REFERENCES = [f"[{i}] A. Author and B. Author. A paper title number {i}. In Proceedings, 20{10 + i}."
              for i in range(1, 7)]


def make_pdf(path, lines):
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "\n".join(lines), fontsize=9)
    doc.save(path)
    doc.close()


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "2401.00001.pdf"
    make_pdf(path, ["A tiny paper", "1 Introduction", *SPECIAL_LINES, "", "2 References", *REFERENCES])
    return path


def test_the_fallback_keeps_equations_numbers_and_angle_brackets(pdf):
    r = pf.extract_and_chunk(pdf, {"title": "T", "abstract": "Metadata abstract."}, "2401.00001")
    entries = r["source"]["sections"]
    assert [(e["heading"], e["section_num"], e["status"], e["reason"]) for e in entries] == [
        ("HEADER", "", "retained", None),
        ("Introduction", "1", "retained", None),
        ("References", "2", "skipped", "reference_list"),
    ]
    intro = " ".join(normalize(c["text"]) for c in r["parent_chunks"] if c["section_index"] == 1)
    for line in SPECIAL_LINES:
        assert line in intro
    assert entries[2]["reference_entries"] == 6
    assert "A paper title" not in " ".join(c["text"] for c in r["parent_chunks"])  # the reference list
    assert r["abstract_chunks"][0]["abstract_source"] == "metadata"
    f = validator.Findings()
    validator.check_chunks(r["abstract_chunks"], r["parent_chunks"], r["child_chunks"], f)
    validator.check_text([r["source"]], r["abstract_chunks"], r["parent_chunks"], r["child_chunks"], f)
    assert sum(f.counts.values()) == 0, dict(f.samples)


def test_a_heading_must_be_the_whole_line():
    text = "\n".join(["Title", "1 Introduction", "Model performance improves.", "Methods rather than scaling.",
                      "3.2 Experimental Setup", "We train.", "Bibliography", "[1] X.", "Appendix", "More results."])
    sections = pf.detect_sections(text)
    assert [(s["heading"], s["section_num"]) for s in sections] == [
        ("HEADER", ""), ("Introduction", "1"), ("Experimental Setup", "3.2"), ("Bibliography", ""), ("Appendix", "")]
    assert "Model performance improves." in sections[1]["text"]
    assert "Methods rather than scaling." in sections[1]["text"]


def test_a_heading_with_no_text_is_kept_as_an_empty_section():
    sections = pf.detect_sections("1 Introduction\n2 Method\nWe do it.")
    assert [(s["heading"], s["text"]) for s in sections] == [("Introduction", ""), ("Method", "We do it.")]


@pytest.mark.parametrize("raw,clean", [
    ("multi-\nagent systems", "multi-agent systems"),   # v1: "multiagent"
    ("7B-\nBase model", "7B-Base model"),               # v1: "7BBase"
    ("inher-\nent", "inher-ent"),                       # keeps the hyphen: nothing is deleted
    ("a - b\nc", "a - b\nc"),
])
def test_a_line_end_hyphen_loses_only_the_line_break(raw, clean):
    assert pf.clean_text(raw) == clean


def test_an_unreadable_pdf_is_a_recorded_failure(tmp_path):
    bad = tmp_path / "x.pdf"
    bad.write_bytes(b"%PDF-1.4 not really")
    r = pf.extract_and_chunk(bad, {}, "2401.00001")
    assert r["status"].startswith("extraction_failed") and r["child_chunks"] == []
    assert r["source"] == {"arxiv_id": "2401.00001", "extraction_method": "pymupdf_fallback", "abstract": None,
                           "sections": []}


def test_the_special_lines_survive_the_whole_pipeline_on_the_fallback_path(tmp_path, monkeypatch):
    services = FakeServices(monkeypatch)
    make_pdf(tmp_path / "special.pdf", ["A tiny paper", "1 Introduction", *SPECIAL_LINES])
    paths = make_paths(tmp_path / "run")
    write_metadata(paths, [record("2401.00001")])
    services.pdf_content["2401.00001"] = (tmp_path / "special.pdf").read_bytes()
    services.grobid("2401.00001", 500)  # GROBID fails: the fallback

    result = run(paths)

    assert result["report"]["outcomes"][0]["extraction"] == "pymupdf_fallback"
    assert result["validation"]["passed"], result["validation"]["problems"]
    parents = " ".join(normalize(c["text"]) for c in staged_parents(result))
    for line in SPECIAL_LINES:
        assert line in parents


def staged_parents(result):
    return json.loads((result["staging_dir"] / "chunks_parent.json").read_text(encoding="utf-8"))


# --- where a reference list ends (Stage C review) --------------------------------------------------

def _split(*lines):
    return pf.split_reference_lists(pf.detect_sections("\n".join(lines)))


def _numbered(n):
    """Numbered entries over three lines, each ending in '(year).', as in 2605.22748."""
    out = []
    for i in range(1, n + 1):
        out += [f"{i}.", f"A. Author, B. Author, Learning robust skill number {i},", f"Science Robotics p. {i} (20{10 + i})."]
    return out


def _author_year(n, start=1):
    """Author-year entries ending in ', year.', as in 2502.01456."""
    return [f"Author{i} Name and Other Person. Paper title {i}. arXiv preprint, 20{10 + i}." for i in range(start, start + n)]


def chunk_extraction(sections):
    return chunk_paper({"arxiv_id": "2401.00001", "extraction_method": "pymupdf_fallback", "abstract": "",
                        "sections": sections}, {"abstract": "Metadata abstract."})


def test_supplementary_results_after_the_references_are_kept():
    """2605.22748: the list ends; SUPPLEMENTARY MATERIAL with Figure S3 follows without a known heading."""
    sections = _split("1 Introduction", "Text.", "REFERENCES", *_numbered(8), "", "Research Article: Preprint 2026",
                      "13", "SUPPLEMETARY MATERIAL", "Reward coefficients",
                      "Figure S3: measured flight behaviour across 15 flights, with and without downwash modelling.")
    assert [(s["heading"], s.get("reference_entries")) for s in sections] == [
        ("Introduction", None), ("REFERENCES", 8), ("", None)]
    assert sections[1]["text"].endswith("Science Robotics p. 8 (2018).")  # the last entry, and nothing more
    assert "Figure S3: measured flight behaviour across 15 flights" in sections[2]["text"]
    assert sections[2]["text"].startswith("Research Article: Preprint 2026")  # uncertain lines are kept
    r = chunk_extraction(sections)
    assert [e["status"] for e in r["source"]["sections"]] == ["retained", "skipped", "retained"]
    assert any("Figure S3" in c["text"] for c in r["child_chunks"])


def test_appendix_headings_split_over_two_lines_end_the_list():
    """2502.01456: author-year entries, then 'A' / 'LIMITATIONS' and 'B' / 'ADDITIONAL RESULTS'."""
    sections = _split("REFERENCES", *_author_year(7), "15", "", "Preprint", "A", "LIMITATIONS",
                      "Due to resource constraints, we only ran models up to 32B.", "B", "ADDITIONAL RESULTS",
                      "Figure 11: single versus double forward. Table 4: training results.")
    assert [(s["heading"], s.get("reference_entries")) for s in sections] == [("REFERENCES", 7), ("", None)]
    assert "Figure 11: single versus double forward" in sections[1]["text"]
    assert "LIMITATIONS" in sections[1]["text"] and "Table 4" in sections[1]["text"]
    assert sections[0]["text"].endswith("arXiv preprint, 2017.")  # the last entry, and nothing more


def test_a_standalone_bibliography_is_skipped_whole():
    sections = _split("1 Introduction", "Text.", "References", *_author_year(9))
    assert [(s["heading"], s.get("reference_entries")) for s in sections] == [("Introduction", None),
                                                                               ("References", 9)]
    r = chunk_extraction(sections)
    assert [(e["status"], e["reason"]) for e in r["source"]["sections"]] == [("retained", None),
                                                                            ("skipped", "reference_list")]


def test_too_few_entries_is_too_little_evidence_and_nothing_is_skipped():
    sections = _split("References", "We thank the reviewers.", *_author_year(3))
    assert [(s["heading"], s.get("reference_entries")) for s in sections] == [("References", 3)]
    assert chunk_extraction(sections)["source"]["sections"][0]["status"] == "retained"


def test_a_very_long_author_list_stays_inside_the_list():
    """DeepSeek-R1 in 2502.01456: about 200 authors, 30 lines without a year."""
    authors = [f"Name{i} Surname{i}, Other{i} Person{i}, Third{i} Author{i}," for i in range(32)]
    sections = _split("References", *_author_year(3), *authors, "and Last Person. A long paper. arXiv, 2025.",
                      *_author_year(3, start=4))
    assert [(s["heading"], s.get("reference_entries")) for s in sections] == [("References", 7)]


def test_a_figure_or_table_line_ends_the_list_even_among_years():
    sections = _split("References", *_author_year(6), "Table S1: results for 2019, 2020 and 2021.",
                      "Model 2019 2020.")
    assert [s["heading"] for s in sections] == ["References", ""]
    assert sections[1]["text"].startswith("Table S1: results for 2019")


REAL = Path(__file__).resolve().parents[1] / "data" / "raw" / "pdfs"


@pytest.mark.skipif(not (REAL / "2605.22748.pdf").exists() or not (REAL / "2502.01456.pdf").exists(),
                    reason="the real fallback PDFs are only on the development machine")
@pytest.mark.parametrize("pid,kept,last_reference", [
    ("2605.22748", ["Figure S3", "15 flights", "downwash"], "Journal of Machine Learning Research 1–8 (2021)."),
    ("2502.01456", ["Figure 11", "Table 4", "single forward", "LIMITATIONS"], "AAAI/2008/aaai08-227.php."),
])
def test_the_real_fallback_papers_keep_their_supplementary_results(pid, kept, last_reference):
    extraction = pf.extract_sections(REAL / f"{pid}.pdf", pid)
    r = chunk_extraction(extraction["sections"])
    [skipped] = [s for s, e in zip(extraction["sections"], r["source"]["sections"]) if e["status"] == "skipped"]
    assert skipped["heading"] == "REFERENCES" and skipped["reference_entries"] >= 40
    assert skipped["text"].endswith(last_reference)
    children = " ".join(normalize(c["text"]) for c in r["child_chunks"])
    for phrase in kept:
        assert phrase in children and phrase not in skipped["text"]
