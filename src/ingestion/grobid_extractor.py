import argparse
import requests
import json
import time
import xml.etree.ElementTree as ET
from pathlib import Path



from collections import Counter
from dataclasses import asdict, dataclass, field

from src.config import GROBID_URL, PDF_DIR, GROBID_DIR as PROCESSED_DIR
from src.fileutils import write_text_atomic
from src.ingestion.ids import clean_id, id_to_filename, require_clean_id



# TEI XML namespaces used by Grobid
NS = {
    "tei": "http://www.tei-c.org/ns/1.0",
    "xlink": "http://www.w3.org/1999/xlink"
}


def check_grobid_alive() -> bool:
    """Check if Grobid is running."""
    try:
        resp = requests.get(f"{GROBID_URL}/api/isalive", timeout=5)
        return resp.status_code == 200
    except Exception:
        return False


def parse_tei_xml(xml_str: str, arxiv_id: str) -> dict:
    """Parse Grobid's TEI XML output into structured dict."""
    
    result = {
        "arxiv_id": arxiv_id,
        "extraction_method": "grobid",
        "title": "",
        "authors": [],
        "abstract": "",
        "sections": [],
        "references": [],
        "extraction_status": "success"
    }

    try:
        root = ET.fromstring(xml_str)

        # --- Extract title ---
        title_el = root.find(".//tei:titleStmt/tei:title[@type='main']", NS)
        if title_el is not None and title_el.text:
            result["title"] = title_el.text.strip()

        # --- Extract authors ---
        for author in root.findall(".//tei:fileDesc//tei:author", NS):
            forename = author.find(".//tei:forename", NS)
            surname = author.find(".//tei:surname", NS)
            if forename is not None and surname is not None:
                name = f"{forename.text} {surname.text}".strip()
                result["authors"].append(name)

        # --- Extract abstract ---
        abstract_el = root.find(".//tei:abstract", NS)
        if abstract_el is not None:
            abstract_text = " ".join(abstract_el.itertext()).strip()
            result["abstract"] = abstract_text

        # --- Extract sections from body ---
        body = root.find(".//tei:body", NS)
        if body is not None:
            for div in body.findall("tei:div", NS):
                section = extract_section(div)
                if section and section["text"].strip():
                    result["sections"].append(section)

        # --- Extract references ---
        ref_list = root.find(".//tei:listBibl", NS)
        if ref_list is not None:
            for bibl in ref_list.findall("tei:biblStruct", NS):
                ref = extract_reference(bibl)
                if ref:
                    result["references"].append(ref)

    except ET.ParseError as e:
        result["extraction_status"] = f"xml_parse_error: {str(e)}"

    return result


def extract_section(div_el) -> dict:
    """Extract a single section from a TEI div element."""
    
    # Get section heading
    head_el = div_el.find("tei:head", NS)
    heading = ""
    if head_el is not None and head_el.text:
        heading = head_el.text.strip()

    # Get section number if available
    section_num = head_el.get("n", "") if head_el is not None else ""

    # Get all text content (including nested paragraphs)
    paragraphs = []
    for p in div_el.findall(".//tei:p", NS):
        text = " ".join(p.itertext()).strip()
        if text:
            paragraphs.append(text)

    # Also get nested divs (subsections)
    subsections = []
    for subdiv in div_el.findall("tei:div", NS):
        sub = extract_section(subdiv)
        if sub:
            subsections.append(sub)

    return {
        "heading": heading,
        "section_num": section_num,
        "paragraphs": paragraphs,
        "subsections": subsections,
        "text": "\n\n".join(paragraphs)
    }


def extract_reference(bibl_el) -> dict:
    """Extract a single reference from a biblStruct element."""
    ref = {}

    # Title
    title_el = bibl_el.find(".//tei:title[@level='a']", NS)
    if title_el is None:
        title_el = bibl_el.find(".//tei:title", NS)
    if title_el is not None and title_el.text:
        ref["title"] = title_el.text.strip()

    # Authors
    authors = []
    for author in bibl_el.findall(".//tei:author", NS):
        surname = author.find(".//tei:surname", NS)
        if surname is not None and surname.text:
            authors.append(surname.text.strip())
    ref["authors"] = authors

    # Year
    date_el = bibl_el.find(".//tei:date[@type='published']", NS)
    if date_el is not None:
        ref["year"] = date_el.get("when", "")[:4]

    return ref if ref else None


def process_pdf_with_grobid(
    pdf_path: Path,
    arxiv_id: str,
    timeout: int = 120
) -> dict:
    """
    Send a PDF to Grobid and get structured extraction back.

    The caller passes the paper ID. It is never rebuilt from pdf_path: an old-style
    ID such as "solv-int/9901001" is stored as "solv-int_9901001.pdf" (plan 1.3).
    """
    arxiv_id = require_clean_id(arxiv_id)

    try:
        with open(pdf_path, "rb") as f:
            response = requests.post(
                f"{GROBID_URL}/api/processFulltextDocument",
                files={"input": (pdf_path.name, f, "application/pdf")},
                data={
                    "consolidateHeader": "0",
                    "consolidateCitations": "0",
                    "includeRawAffiliations": "0",
                    "includeRawCitations": "0",
                    "segmentSentences": "0",
                },
                timeout=timeout
            )

        if response.status_code == 200:
            return parse_tei_xml(response.text, arxiv_id)
        elif response.status_code == 503:
            return {
                "arxiv_id": arxiv_id,
                "extraction_status": "grobid_busy",
                "extraction_method": "grobid"
            }
        else:
            return {
                "arxiv_id": arxiv_id,
                "extraction_status": f"http_error_{response.status_code}",
                "extraction_method": "grobid"
            }

    except requests.Timeout:
        return {
            "arxiv_id": arxiv_id,
            "extraction_status": "timeout",
            "extraction_method": "grobid"
        }
    except requests.ConnectionError:
        return {
            "arxiv_id": arxiv_id,
            "extraction_status": "connection_error",
            "extraction_method": "grobid"
        }
    except Exception as e:
        return {
            "arxiv_id": arxiv_id,
            "extraction_status": f"error: {str(e)}",
            "extraction_method": "grobid"
        }


# --- Cache and retry policy (plan 1.4) -----------------------------------------------------
#
# - A cached extraction is reused only if it succeeded. A cached failure is retried in
#   every run, so a paper that GROBID once failed on can still get a GROBID extraction.
# - Transient errors (timeouts, connection errors, HTTP 429/502/503/504) are retried within a
#   run, up to MAX_ATTEMPTS, waiting RETRY_WAITS. A definitive failure (e.g. HTTP 500: GROBID
#   can't read that PDF) gets one try per run.
# - Every outcome says why a fallback is needed. Only "grobid_failed" is a real result for
#   the paper. "grobid_transient" and "grobid_unavailable" mean the run didn't get the input
#   it should have, so its inputs are incomplete (plan 1.5 keeps such a run staged).

MAX_ATTEMPTS = 3
RETRY_WAITS = (5, 15)  # seconds before attempt 2 and attempt 3
# Temporary: they say nothing about whether GROBID can read the PDF. This includes gateway
# and throttling responses (429, 502, 503 = "grobid_busy", 504). HTTP 500 is GROBID failing
# on the PDF itself (both real cases in the corpus are internal GROBID/pdfalto crashes).
TRANSIENT_STATUSES = {"timeout", "grobid_busy", "connection_error",
                      "http_error_429", "http_error_502", "http_error_504"}


@dataclass
class GrobidOutcome:
    """What happened to one paper's GROBID extraction in this run."""
    arxiv_id: str
    source: str | None          # "grobid_cache" | "grobid" | "grobid_after_retry" | None (needs the fallback)
    status: str                 # final status: "success", a failure status, or "not_attempted"
    attempts: list = field(default_factory=list)  # statuses of this run's requests, in order
    cached_status: str | None = None              # a failure cached by an earlier run, if any
    fallback_reason: str | None = None            # "grobid_failed" | "grobid_transient" | "grobid_unavailable"
    result: dict | None = None                    # the extraction, when source is set

    @property
    def inputs_complete(self) -> bool:
        """True unless an outage or a transient error forced the fallback."""
        return self.fallback_reason in (None, "grobid_failed")

    def to_report(self) -> dict:
        return {k: v for k, v in asdict(self).items() if k != "result"}


def cache_file(cache_dir: Path, arxiv_id: str) -> Path:
    return cache_dir / f"{id_to_filename(arxiv_id)}.json"


def load_cached(cache_dir: Path, arxiv_id: str) -> dict | None:
    """The cached record for this paper, or None. A file holding another paper's ID raises."""
    path = cache_file(cache_dir, arxiv_id)
    if not path.exists():
        return None
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("arxiv_id") != arxiv_id:
        raise ValueError(f"{path} holds {record.get('arxiv_id')!r}, expected {arxiv_id!r}")
    return record


def extract_with_grobid(
    pdf_path: Path,
    arxiv_id: str,
    cache_dir: Path = PROCESSED_DIR,
    grobid_available: bool = True,
    max_attempts: int = MAX_ATTEMPTS,
    waits: tuple = RETRY_WAITS,
    sleep=None,
) -> GrobidOutcome:
    """Extract one paper, applying the cache and retry policy above."""
    arxiv_id = require_clean_id(arxiv_id)
    sleep = sleep or time.sleep

    cached = load_cached(cache_dir, arxiv_id)
    if cached is not None and cached.get("extraction_status") == "success":
        return GrobidOutcome(arxiv_id, "grobid_cache", "success", result=cached)
    cached_status = cached.get("extraction_status") if cached else None

    if not grobid_available:
        return GrobidOutcome(arxiv_id, None, "not_attempted", cached_status=cached_status,
                             fallback_reason="grobid_unavailable")

    attempts = []
    for attempt in range(1, max_attempts + 1):
        record = process_pdf_with_grobid(pdf_path, arxiv_id)
        status = record["extraction_status"]
        attempts.append(status)
        if status not in TRANSIENT_STATUSES or attempt == max_attempts:
            break
        sleep(waits[min(attempt - 1, len(waits) - 1)])

    if status not in TRANSIENT_STATUSES:
        # A definitive answer (success or failure) is cached, written atomically so a crash
        # can't leave half a file. Transient errors aren't cached: they say nothing about the PDF.
        cache_dir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(cache_file(cache_dir, arxiv_id), json.dumps(record, ensure_ascii=False, indent=2))

    if status == "success":
        source = "grobid_after_retry" if (len(attempts) > 1 or cached_status) else "grobid"
        return GrobidOutcome(arxiv_id, source, status, attempts, cached_status, result=record)
    if status == "connection_error":
        reason = "grobid_unavailable"
    elif status in TRANSIENT_STATUSES:
        reason = "grobid_transient"
    else:
        reason = "grobid_failed"
    return GrobidOutcome(arxiv_id, None, status, attempts, cached_status, fallback_reason=reason)


def summarize(outcomes: list[GrobidOutcome]) -> dict:
    """Counts from the real outcomes (v1 counted every cached file, even failures, as a success)."""
    return {
        "papers": len(outcomes),
        "by_source": dict(Counter(o.source or "needs_fallback" for o in outcomes)),
        "fallback_reasons": dict(Counter(o.fallback_reason for o in outcomes if o.fallback_reason)),
        "requests": sum(len(o.attempts) for o in outcomes),
        "inputs_complete": all(o.inputs_complete for o in outcomes),
    }


def main(argv: list[str] | None = None) -> int:
    """
    Extract the named papers into the GROBID cache, with the cache and retry policy above.
    Used for targeted work such as retrying known failures; the pipeline handles full runs.

        python -m src.ingestion.grobid_extractor 2502.01456 2605.22748
    """
    parser = argparse.ArgumentParser(description="Extract the named papers with GROBID (plan 1.4 policy).")
    parser.add_argument("ids", nargs="+", help="paper IDs")
    args = parser.parse_args(argv)
    if not check_grobid_alive():
        print(f"GROBID is not running at {GROBID_URL}.")
        print("Start it with: docker run --rm --name grobid -p 8070:8070 lfoppiano/grobid:0.8.0")
        return 2
    ok = True
    for raw_id in args.ids:
        pid = clean_id(raw_id)
        pdf = PDF_DIR / f"{id_to_filename(pid)}.pdf"
        if not pdf.exists():
            print(json.dumps({"arxiv_id": pid, "error": f"no PDF at {pdf}"}))
            ok = False
            continue
        outcome = extract_with_grobid(pdf, pid, PROCESSED_DIR)
        print(json.dumps(outcome.to_report()))
        ok = ok and outcome.result is not None
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
