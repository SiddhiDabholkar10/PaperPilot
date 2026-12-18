"""
The SQLite database of the v2 index (plan item 2.3).

    python -m src.retrieval.database

Built fresh, from the published corpus and papers_enriched.json, into a new version folder,
data/index_v2/database/v-<id>/paperpilot_v2.db, which counts only once build.json records
it (index_build.Build.new_version). An interrupted build leaves no half-built database, and
the previous one, if any, recorded and untouched.

Tables:
- papers: the papers that have chunks (decision D2: 803), with their enrichment;
- parent_chunks: v1's columns (the retriever reads them), plus the section positions;
- child_chunks (new): every child, with row_index = its row in the chunk file, which is its
  BM25 document number and its embedding row. Phase 3.3's BM25-only fallback reads it;
- abstract_chunks (new, decision D4): the exact abstract text given to the encoder, its
  source, its token count and whether the encoder cut it off. The token counts come from
  the embeddings stage, which must be complete, and the rows must be exactly the ones it
  embedded;
- build_info: the generation and the SHA-256 of every input, including the enriched file.

The Pinecone upload log is not in this database (it's upload_log.sqlite, plan 2.2), so a
rebuild never erases upload progress.

v1 differences fixed here:
- v1 used INSERT OR IGNORE into a database that already existed, so a row was never
  updated (2605.22675 still has 0 citations, not 1). Every v2 build starts from an empty
  file, so each run writes current values; a key that occurs twice is an error, not a
  silent overwrite;
- v1's safe_int() kept the first 4 characters (ResNet's 228,510 citations became 2,285).
  parse_count() never truncates; years keep their own parser, parse_year().
"""
import json
import re
import sqlite3
from pathlib import Path

from src.config import ENRICHED_FILE, V2_INDEX
from src.ingestion import corpus
from src.ingestion.metadata import by_clean_id
from src.retrieval import embedder
from src.retrieval.index_build import BuildRefused, main_for, open_build, sha256_bytes

STAGE = "database"
FORMAT = 2  # 2: in a version folder

SCHEMA = """
CREATE TABLE papers (
    arxiv_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    authors TEXT NOT NULL,              -- JSON list
    published TEXT,
    year INTEGER NOT NULL,
    categories TEXT NOT NULL,           -- JSON list
    primary_category TEXT,
    citation_count INTEGER NOT NULL,
    influential_citation_count INTEGER NOT NULL,
    s2_tldr TEXT,
    abstract TEXT                       -- the metadata abstract, as in v1 (plan D4: Phase 3 decides)
);
CREATE TABLE parent_chunks (
    chunk_id TEXT PRIMARY KEY,
    arxiv_id TEXT NOT NULL REFERENCES papers(arxiv_id),
    title TEXT,
    section TEXT,
    section_heading TEXT,
    year INTEGER,
    text TEXT NOT NULL,
    char_count INTEGER NOT NULL,
    extraction_method TEXT,
    parent_chunk_id TEXT NOT NULL DEFAULT '',   -- v1 column, always '' for a parent
    section_num TEXT,
    section_index INTEGER,
    char_start INTEGER,
    char_end INTEGER
);
CREATE TABLE child_chunks (
    chunk_id TEXT PRIMARY KEY,
    row_index INTEGER NOT NULL UNIQUE,
    arxiv_id TEXT NOT NULL REFERENCES papers(arxiv_id),
    parent_chunk_id TEXT NOT NULL REFERENCES parent_chunks(chunk_id),
    title TEXT,
    section TEXT,
    section_heading TEXT,
    year INTEGER,
    text TEXT NOT NULL,
    char_count INTEGER NOT NULL,
    extraction_method TEXT,
    section_index INTEGER,
    char_start INTEGER,
    char_end INTEGER,
    overlap_chars INTEGER
);
CREATE INDEX child_chunks_parent ON child_chunks(parent_chunk_id);
CREATE INDEX child_chunks_paper ON child_chunks(arxiv_id);
CREATE TABLE abstract_chunks (
    chunk_id TEXT PRIMARY KEY,
    row_index INTEGER NOT NULL UNIQUE,
    arxiv_id TEXT NOT NULL UNIQUE REFERENCES papers(arxiv_id),
    title TEXT,
    year INTEGER,
    text TEXT NOT NULL,                 -- exactly the text the encoder was given
    abstract_source TEXT NOT NULL,      -- grobid or metadata
    char_count INTEGER NOT NULL,
    token_count INTEGER NOT NULL,       -- before truncation, special tokens included
    truncated INTEGER NOT NULL,         -- 1 if token_count is over the encoder's limit
    extraction_method TEXT
);
CREATE TABLE build_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# --- values ------------------------------------------------------------------------------------

def parse_count(value, what: str = "count") -> int:
    """A citation count as a whole number, never truncated. Missing means 0 (as in v1); anything
    that isn't a non-negative whole number is an error, not a silent 0."""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ValueError(f"{what}: {value!r} is not a count")
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise ValueError(f"{what}: {value!r} is not a whole number")
    if number < 0:
        raise ValueError(f"{what}: {value!r} is negative")
    return number


def parse_year(record: dict, what: str = "record") -> int:
    """The 4-digit year from `year`, else from the first 4 characters of `published`."""
    for value in (record.get("year"), str(record.get("published") or "")[:4]):
        if value is None or value == "":
            continue
        text = str(value).strip()
        if not re.fullmatch(r"\d{4}", text):
            raise ValueError(f"{what}: {value!r} is not a year")
        return int(text)
    raise ValueError(f"{what}: no year and no published date")


# --- the stage ---------------------------------------------------------------------------------

def _rows(enriched: dict, parents: list, children: list, abstracts: list, report: dict):
    """Every table's rows, checked against each other. Raises BuildRefused on any inconsistency."""
    paper_ids = list(dict.fromkeys(c["arxiv_id"] for c in [*abstracts, *parents, *children]))
    missing = [p for p in paper_ids if p not in enriched]
    if missing:
        raise BuildRefused(f"{len(missing)} papers with chunks have no record in the enriched file, "
                           f"e.g. {missing[:3]}")
    papers = []
    for pid in paper_ids:
        paper = enriched[pid]
        papers.append((pid, paper.get("title") or "", json.dumps(paper.get("authors") or [], ensure_ascii=False),
                       paper.get("published") or "", parse_year(paper, pid),
                       json.dumps(paper.get("categories") or [], ensure_ascii=False), paper.get("primary_category") or "",
                       parse_count(paper.get("citation_count"), f"{pid} citation_count"),
                       parse_count(paper.get("influential_citation_count"), f"{pid} influential_citation_count"),
                       paper.get("s2_tldr") or "", paper.get("abstract") or ""))

    parent_rows = [(c["chunk_id"], c["arxiv_id"], c.get("title", ""), c.get("section", ""),
                    c.get("section_heading", ""), parse_year(c, c["chunk_id"]), c["text"], len(c["text"]),
                    c.get("extraction_method", ""), "", c.get("section_num"), c.get("section_index"),
                    c.get("char_start"), c.get("char_end")) for c in parents]
    child_rows = [(c["chunk_id"], row, c["arxiv_id"], c["parent_chunk_id"], c.get("title", ""),
                   c.get("section", ""), c.get("section_heading", ""), parse_year(c, c["chunk_id"]), c["text"],
                   len(c["text"]), c.get("extraction_method", ""), c.get("section_index"), c.get("char_start"),
                   c.get("char_end"), c.get("overlap_chars")) for row, c in enumerate(children)]

    embedded = report["kinds"]["abstract"]
    ids = [c["chunk_id"] for c in abstracts]
    fingerprints = [embedder.text_fingerprint(c["text"]) for c in abstracts]
    if embedded["rows_sha256"] != embedder.rows_fingerprint(ids, fingerprints) or len(embedded["tokens"]) != len(abstracts):
        raise BuildRefused("the abstract chunks aren't the ones the embeddings stage embedded")
    limit = report["max_tokens"]
    abstract_rows = [(c["chunk_id"], row, c["arxiv_id"], c.get("title", ""), parse_year(c, c["chunk_id"]), c["text"],
                      c["abstract_source"], len(c["text"]), tokens, int(tokens > limit), c.get("extraction_method", ""))
                     for row, (c, tokens) in enumerate(zip(abstracts, embedded["tokens"]))]
    return papers, parent_rows, child_rows, abstract_rows


def _write(path, papers, parent_rows, child_rows, abstract_rows, info: dict) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        conn.executemany("INSERT INTO papers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", papers)
        conn.executemany("INSERT INTO parent_chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", parent_rows)
        conn.executemany("INSERT INTO child_chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", child_rows)
        conn.executemany("INSERT INTO abstract_chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", abstract_rows)
        conn.executemany("INSERT INTO build_info VALUES (?, ?)",
                         [(k, v if isinstance(v, str) else json.dumps(v, sort_keys=True)) for k, v in info.items()])
        conn.commit()
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise BuildRefused(f"{len(broken)} rows point at rows that don't exist, e.g. {broken[:3]}")
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("papers", "parent_chunks", "child_chunks", "abstract_chunks")}
        expected = {"papers": len(papers), "parent_chunks": len(parent_rows), "child_chunks": len(child_rows),
                    "abstract_chunks": len(abstract_rows)}
        if counts != expected:
            raise BuildRefused(f"row counts {counts} differ from the inputs {expected}")
    except sqlite3.IntegrityError as e:
        raise BuildRefused(f"the database can't be built: {e}") from None
    finally:
        conn.close()


def build_database(layout=V2_INDEX, enriched_file=ENRICHED_FILE, **checks) -> dict:
    """Build the database (see the module doc). Returns the row counts; {} if it was already complete."""
    with open_build(layout, **checks) as build:
        build.require(embedder.STAGE)
        report_raw = build.read_output(embedder.STAGE, embedder.REPORT_NAME)  # the recorded version only
        enriched_raw = enriched_file.read_bytes()
        inputs = {"format": FORMAT, "reads": [corpus.CHUNK_FILES[k] for k in ("parent", "child", "abstract")],
                  "enriched_sha256": sha256_bytes(enriched_raw), "embeddings_report_sha256": sha256_bytes(report_raw)}
        if build.completed(STAGE, inputs):
            print(f"Database already built for generation {build.generation} from these inputs; nothing to do")
            return {}
        rows = _rows(by_clean_id(json.loads(enriched_raw.decode("utf-8"))), build.read_corpus("parent"),
                     build.read_corpus("child"), build.read_corpus("abstract"), json.loads(report_raw))
        info = {"format": str(FORMAT), "build_id": build.build_id, "generation": build.generation,
                "corpus_files": build.manifest["corpus"]["files"], "enriched_file": enriched_file.name,
                "enriched_sha256": inputs["enriched_sha256"],
                "embeddings_report_sha256": inputs["embeddings_report_sha256"]}
        with build.new_version(STAGE, Path(layout.db_path).parent) as folder:
            db = folder / Path(layout.db_path).name
            _write(db, *rows, info)
            build.record(STAGE, inputs, folder, [db])
        counts = {"papers": len(rows[0]), "parent_chunks": len(rows[1]), "child_chunks": len(rows[2]),
                  "abstract_chunks": len(rows[3]), "truncated_abstracts": sum(r[9] for r in rows[3])}
        print(f"Database built: {db} {counts}")
        return counts


if __name__ == "__main__":
    raise SystemExit(main_for(build_database))
