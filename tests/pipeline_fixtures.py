"""
Shared helpers for the pipeline and corpus tests (plan 1.3-1.5). Not collected as tests.

Everything runs in temp folders, offline: arXiv downloads and the GROBID server are fakes.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import fitz
import requests

from src.ingestion import corpus, pipeline
from src.ingestion.ids import clean_id, id_to_filename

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


PDF_BYTES = _tiny_pdf()
CORRUPT_PDF = b"%PDF-1.4 this is not really a PDF"


def record(raw_id: str, **extra) -> dict:
    """A metadata record holding the RAW ID (version included), as a fetcher could write it."""
    return {"arxiv_id": raw_id, "title": f"Title of {raw_id}", "authors": ["A. Author"],
            "published": "2024-01-05 00:00:00+00:00", "categories": ["cs.CL"], "primary_category": "cs.CL",
            "pdf_url": f"http://arxiv.org/pdf/{raw_id}", "abstract": f"Metadata abstract of {raw_id}.", **extra}


def make_paths(root: Path) -> pipeline.IngestPaths:
    paths = pipeline.IngestPaths(
        metadata_file=root / "papers_metadata.json", pdf_dir=root / "pdfs", grobid_dir=root / "grobid",
        staging_dir=root / "staging", corpus_dir=root / "corpus", v1_chunks_dir=root / "v1",
        exclusions_file=root / "corpus_exclusions.json")
    write_v1(paths, [])  # an empty v1 corpus unless a test writes one
    return paths


def write_metadata(paths, records: list[dict]) -> None:
    paths.metadata_file.write_text(json.dumps(records), encoding="utf-8")


def write_v1(paths, covered: list[str], abstract_only: list[str] = ()) -> None:
    """A tiny v1 corpus: body and abstract for `covered`, abstract only for `abstract_only`."""
    paths.v1_chunks_dir.mkdir(parents=True, exist_ok=True)
    children = [{"chunk_id": f"{p}::parent::0000::child::0000", "arxiv_id": p, "text": "v1 text"} for p in covered]
    abstracts = [{"chunk_id": f"{p}::abstract", "arxiv_id": p, "text": "v1 abstract"}
                 for p in [*covered, *abstract_only]]
    for name, data in [("chunks_child.json", children), ("chunks_abstract.json", abstracts),
                       ("chunks_parent.json", [])]:
        (paths.v1_chunks_dir / name).write_text(json.dumps(data), encoding="utf-8")


def write_exclusions(paths, entries: list[dict]) -> None:
    paths.exclusions_file.write_text(json.dumps({"exclusions": entries}), encoding="utf-8")


def exclusion(arxiv_id, reason="pdf_not_found", covers=("body", "abstract"), scope="missing",
              baseline=None) -> dict:
    e = {"arxiv_id": arxiv_id, "reason": reason, "covers": list(covers), "scope": scope, "approved": "test"}
    if baseline is not None:
        e["baseline"] = baseline
    return e


def put_pdf(paths, arxiv_id: str, content: bytes = PDF_BYTES) -> None:
    paths.pdf_dir.mkdir(parents=True, exist_ok=True)
    (paths.pdf_dir / f"{id_to_filename(clean_id(arxiv_id))}.pdf").write_bytes(content)


class FakeServices:
    """Fake arXiv downloads and a fake GROBID server, both recording their calls."""

    def __init__(self, monkeypatch):
        self.downloads, self.grobid_calls = [], []
        self.failing_downloads, self.missing_downloads, self.pdf_content = set(), set(), {}
        self.grobid_script = {}  # file name -> list of responses: 200 / 500 / 503 / an exception class
        monkeypatch.setattr(requests, "get", self.get)
        monkeypatch.setattr(requests, "post", self.post)

    def fail_download(self, arxiv_id):
        """A temporary outage: the connection fails."""
        self.failing_downloads.add(arxiv_id)

    def missing_download(self, arxiv_id):
        """A confirmed missing revision: arXiv answers 404."""
        self.missing_downloads.add(arxiv_id)

    def grobid(self, arxiv_id, *responses):
        self.grobid_script[f"{id_to_filename(clean_id(arxiv_id))}.pdf"] = list(responses)

    def get(self, url, **kw):
        self.downloads.append(url)
        if any(url.endswith(i) for i in self.failing_downloads):
            raise requests.ConnectionError("simulated download failure")
        if any(url.endswith(i) for i in self.missing_downloads):
            return SimpleNamespace(status_code=404, content=b"Not Found")
        content = next((c for i, c in self.pdf_content.items() if url.endswith(i)), PDF_BYTES)
        return SimpleNamespace(status_code=200, content=content)

    def post(self, url, files=None, data=None, timeout=None):
        name = files["input"][0]
        self.grobid_calls.append(name)
        script = self.grobid_script.get(name)
        response = script.pop(0) if script else 200
        if isinstance(response, type) and issubclass(response, Exception):
            raise response("simulated")
        return SimpleNamespace(status_code=response, text=TEI if response == 200 else "")


def passing_validator(staging_dir):
    """Passes, stamping the fingerprints of exactly the bytes it read (as the contract requires)."""
    candidate = corpus.read_candidate(staging_dir)
    return {"validator": "test", "passed": True, "problems": [], "validated_files": candidate.hashes}


def run(paths, **kw):
    """One pipeline run with fast, offline defaults."""
    kw.setdefault("grobid_available", True)
    kw.setdefault("publish", False)
    return pipeline.run_ingestion(paths=paths, sleep=lambda s: None, **kw)


def staged(result) -> dict:
    folder = result["staging_dir"]
    if not folder.exists():  # published: the folder was moved into the corpus
        folder = result["publication"] and Path(result["staging_dir"]).parents[1] / "corpus" / result["run_id"]
    return {kind: json.loads((folder / f"chunks_{kind}.json").read_text(encoding="utf-8"))
            for kind in ("abstract", "parent", "child")}
