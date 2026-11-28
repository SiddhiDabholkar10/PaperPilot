"""
PyMuPDF fallback extraction, for papers GROBID can't read (plan items 1.4-1.6).

It only extracts: PDF text -> sections, in the same shape as a GROBID extraction. The
shared chunker (src/ingestion/chunker.py) turns that into chunks and the source-section
record, exactly as for GROBID.

What changed from v1 (plan 1.6): the extraction no longer deletes text before the chunker
and the source-section record see it.
- v1 removed every line with 40% or fewer letters and every line holding only a number.
  That dropped equations, numeric table rows and equation numbers along with page numbers
  (536 and 319 lines in the two real fallback papers). Both rules are gone.
- v1 joined a word broken by a hyphen at a line end ("inher-\\nent" -> "inherent"), which
  also fused real compounds ("real-\\nworld" -> "realworld", "7B-\\nBase" -> "7BBase"). Now
  only the line break goes and the hyphen stays: nothing is deleted.
- A heading must be the whole line (optional numbering + a known heading). v1 matched the
  start of any line, so sentences such as "model with the same tokenizer as the policy"
  became headings and their text was lost (7 lines in the two real fallback papers), and
  "References to prior work" was skipped as a reference list.
- A reference list is skipped only where its extent is clear (split_reference_lists). The
  heading detector finds where a bibliography starts but often misses what follows it
  (supplementary material, appendix headings split over two lines). In both real fallback
  papers the "References" section ran on into the paper's own results (Figure S3 of
  2605.22748; Figure 11 and Table 4 of 2502.01456). Now the section is cut after the last
  recognisable entry, and everything after it is a separate, retained section. With too
  little evidence, nothing is skipped. Every other section is kept, including appendices and
  acknowledgements; v1 also dropped those, and any section under 150 chars.
"""
import re
from pathlib import Path

import fitz  # PyMuPDF

from src.config import METADATA_FILE, PDF_DIR
from src.ingestion.chunker import MIN_REFERENCE_ENTRIES, REFERENCE_LIST, chunk_paper, empty_record, normalize
from src.ingestion.ids import filename_to_id, require_clean_id
from src.ingestion.metadata import load_metadata

METHOD = "pymupdf_fallback"

# A heading line: optional numbering ("1", "1.", "3.2") and one of the common section names.
SECTION_PATTERN = re.compile(
    r"^(?:(\d+(?:\.\d+)*)\.?\s+)?"
    r"(Abstract|Introduction|Related Work|Background|"
    r"Preliminaries|Problem Formulation|"
    r"Method|Methods|Methodology|Approach|Model|Framework|"
    r"Experiment|Experiments|Experimental Setup|Evaluation|"
    r"Results|Analysis|Discussion|"
    r"Conclusion|Conclusions|Future Work|"
    r"References|Bibliography|Appendix|Acknowledgments?|Acknowledgements?)"
    r"\s*$",
    re.IGNORECASE,
)
_HYPHEN_AT_LINE_END = re.compile(r"-[ \t]*\n[ \t]*(?=\w)")
_PARAGRAPH_BREAK = re.compile(r"\n[ \t\r\f\v]*\n")

# Where a reference list ends (reference_list_extent). An entry ends on a line holding a
# year and ending with "."; the list is a run of such entries starting at the heading.
_YEAR = re.compile(r"\b(?:19|20)\d\d[a-z]?\b")
# The longest real entry has 30 lines without a year (2502.01456 cites DeepSeek-R1, with
# about 200 authors, across a page break). After this many year-less lines the list is over.
MAX_YEARLESS_LINES = 40
# Lines that start the paper's own material, never a reference entry.
_NOT_A_REFERENCE = re.compile(r"^(?:(?:figure|fig\.|table|algorithm)\s*s?\d|suppl|appendix)", re.IGNORECASE)
_CAPS_HEADING = re.compile(r"^[A-Z][A-Z&\-]+(?: [A-Z][A-Z&\-]+)+$")   # "ADDITIONAL RESULTS"
_CAPS_LINE = re.compile(r"^[A-Z][A-Z&\-]{2,}(?: [A-Z][A-Z&\-]*)*$")   # "LIMITATIONS"
_APPENDIX_LABEL = re.compile(r"^[A-Z](?:\.\d+)*$")                    # "A" or "B.1" on its own line


def clean_text(text: str) -> str:
    """The only repair: a hyphen at a line end keeps its hyphen and loses the line break."""
    return _HYPHEN_AT_LINE_END.sub("-", text)


def detect_sections(full_text: str) -> list[dict]:
    """
    Split the text at heading lines. Text before the first heading is the "HEADER" section.
    Every section found is returned, even one with no text (the record lists it as empty).
    """
    sections, heading, number, lines = [], "HEADER", "", []

    def close():
        text = "\n".join(lines).strip()
        if text or heading != "HEADER":
            paragraphs = [p.strip() for p in _PARAGRAPH_BREAK.split(text) if p.strip()]
            sections.append({"heading": heading, "section_num": number, "text": text,
                             "paragraphs": paragraphs})

    for line in full_text.split("\n"):
        m = SECTION_PATTERN.match(line.strip())
        if m:
            close()
            heading, number, lines = m.group(2), m.group(1) or "", []
        else:
            lines.append(line)
    close()
    return sections


def reference_list_extent(lines: list[str]) -> tuple[int | None, int]:
    """
    (index of the reference list's last line, entries found) for the lines under a
    reference-list heading. The list runs from the heading through the last entry before
    the first line that starts other material, or before MAX_YEARLESS_LINES lines without
    a year. Fewer than MIN_REFERENCE_ENTRIES entries is too little evidence: (None, entries).
    """
    last_year, end, entries = None, None, 0
    for k, line in enumerate(lines):
        s = line.strip()
        if k - (last_year if last_year is not None else 0) > MAX_YEARLESS_LINES:
            break
        following = lines[k + 1].strip() if k + 1 < len(lines) else ""
        if (_NOT_A_REFERENCE.match(s) or _CAPS_HEADING.match(s)
                or (_APPENDIX_LABEL.match(s) and _CAPS_LINE.match(following))):
            break
        if _YEAR.search(s):
            last_year = k
            if s.endswith("."):
                end, entries = k, entries + 1
    return (end, entries) if entries >= MIN_REFERENCE_ENTRIES else (None, entries)


def _section(heading: str, number: str, text: str, **extra) -> dict:
    paragraphs = [p.strip() for p in _PARAGRAPH_BREAK.split(text) if p.strip()]
    return {"heading": heading, "section_num": number, "text": text, "paragraphs": paragraphs, **extra}


def split_reference_lists(sections: list[dict]) -> list[dict]:
    """
    Cut each reference-list section where the list ends. The list keeps the heading and
    records its evidence ("reference_entries"); the text after it becomes a separate section
    with no heading, which is retained. Without enough evidence the section stays whole and
    is retained too (chunker.policy_status skips only with the evidence).
    """
    out = []
    for s in sections:
        if not REFERENCE_LIST.match(normalize(s["heading"])) or not s["text"]:
            out.append(s)
            continue
        lines = s["text"].split("\n")
        end, entries = reference_list_extent(lines)
        if end is None:
            out.append({**s, "reference_entries": entries})
            continue
        out.append(_section(s["heading"], s["section_num"], "\n".join(lines[:end + 1]).strip(),
                            reference_entries=entries))
        rest = "\n".join(lines[end + 1:]).strip()
        if rest:
            out.append(_section("", "", rest))
    return out


def extract_sections(pdf_path: Path, arxiv_id: str) -> dict:
    """One PDF -> an extraction in the GROBID shape (no abstract: the chunker uses the metadata's)."""
    arxiv_id = require_clean_id(arxiv_id)
    try:
        doc = fitz.open(pdf_path)
        pages_text = [page.get_text("text") for page in doc]
        doc.close()
    except Exception as e:
        return {"arxiv_id": arxiv_id, "extraction_method": METHOD, "extraction_status": f"extraction_failed: {e}",
                "abstract": "", "sections": []}
    return {"arxiv_id": arxiv_id, "extraction_method": METHOD, "extraction_status": "success", "abstract": "",
            "sections": split_reference_lists(detect_sections(clean_text("\n".join(pages_text))))}


def extract_and_chunk(pdf_path: Path, metadata: dict, arxiv_id: str) -> dict:
    """
    The fallback for one paper: extract, then chunk with the shared chunker. The caller
    passes the clean paper ID; it is never rebuilt from pdf_path (plan 1.3).
    """
    extraction = extract_sections(pdf_path, arxiv_id)
    if extraction["extraction_status"] != "success":
        return {"arxiv_id": extraction["arxiv_id"], "status": extraction["extraction_status"],
                "abstract_chunks": [], "parent_chunks": [], "child_chunks": [],
                "source": empty_record(extraction["arxiv_id"], METHOD)}
    return {**chunk_paper(extraction, metadata), "status": "success"}


if __name__ == "__main__":
    # Try the fallback on the first PDF (prints only; writes nothing).
    metadata_map = {p["arxiv_id"]: p for p in load_metadata(METADATA_FILE)}
    pdf_files = sorted(PDF_DIR.glob("*.pdf"))
    if pdf_files:
        test_pdf = pdf_files[0]
        arxiv_id = filename_to_id(test_pdf.stem)
        result = extract_and_chunk(test_pdf, metadata_map.get(arxiv_id, {}), arxiv_id)
        print(f"Status: {result['status']}")
        for s in result["source"]["sections"]:
            print(f"  [{s['index']:2}] {s['heading'][:40]!r:44} {s['chars']:6} {s['status']} {s['reason'] or ''}")
        print(f"Parents: {len(result['parent_chunks'])}, children: {len(result['child_chunks'])}")
