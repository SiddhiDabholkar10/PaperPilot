"""
Tests for Phase 3 Stage B, item 1: the query prefix per index (3.1), the per-paper cap (3.2), the
BM25-only lookup (3.3), small cleanups (3.4) and the embedded abstract text (D4), with the
review's additions: abstract hits found by ID, no duplicate abstract IDs, the agent's retry merge
keeps a ranked hit, and eval reports record the settings the retriever used.

The real HybridRetriever.retrieve() runs on tiny local worlds: v2 uses the real v2 database
schema (src.retrieval.database.SCHEMA), v1 the v1 tables (no child or abstract chunks). Pinecone
and the encoder are fakes. No network, no GPU.
"""
import json
import pickle
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from rank_bm25 import BM25Okapi

from eval import retrieval_eval
from src import config, tracing
from src.config import BGE_QUERY_INSTRUCTION, V1_INDEX, V1_QUERY_PREFIX, V2_INDEX, IndexLayout
from src.agents import retriever_node
from src.retrieval import retriever as retriever_mod
from src.retrieval.database import SCHEMA
from src.retrieval.retriever import RetrievedChunk
from src.retrieval.retriever_utils import tokenize

PAPERS = {"A": 2021, "B": 2020, "C": 2016, "D": 2022}
PARENTS = {  # parent ID -> (paper, text)
    "A::parent::0000": ("A", "LoRA parent text"),
    "A::parent::0001": ("A", "Adapters parent text"),
    "C::parent::0000": ("C", "BPE parent text"),
    "D::parent::0000": ("D", "Folding parent text"),
}
CHILDREN = {  # BM25 documents, in order: child ID -> text
    "A::parent::0000::child::0000": "low rank adaptation of large language models",
    "A::parent::0000::child::0001": "low rank update matrices",
    "A::parent::0001::child::0000": "adapter layers and rank decomposition",
    "C::parent::0000::child::0000": "tokenizer vocabulary byte pair encoding merges",
    "D::parent::0000::child::0000": "protein folding with attention",
}
METADATA_ABSTRACT = "Metadata abstract of {}"
EMBEDDED_ABSTRACT = "GROBID abstract text of {} (the text the encoder saw)"


def meta(cid):
    paper = cid.split("::")[0]
    parent = cid.split("::child")[0] if "::child" in cid else ""
    return {"arxiv_id": paper, "parent_chunk_id": parent, "title": f"Paper {paper}", "section": "S",
            "section_heading": "H", "year": PAPERS[paper], "extraction_method": "grobid"}


class FakeIndex:
    """Returns the module-level DENSE list (chunk IDs in rank order) for every query."""
    dense = []

    def __init__(self, name):
        self.name = name

    def query(self, vector, top_k, include_metadata):
        return SimpleNamespace(matches=[SimpleNamespace(id=c, score=1.0 - i / 100, metadata=meta(c))
                                        for i, c in enumerate(FakeIndex.dense[:top_k])])

    def describe_index_stats(self):
        return SimpleNamespace(total_vector_count=len(CHILDREN) + len(PAPERS))


class FakeModel:
    encoded = []

    def encode(self, text, normalize_embeddings=True, convert_to_numpy=True):
        FakeModel.encoded.append(text)
        return np.ones(4, dtype=np.float32) / 2


class FakePinecone:
    def __init__(self, api_key=None):
        pass

    def Index(self, name):
        return FakeIndex(name)


def _bm25_files(layout):
    layout.bm25_dir.mkdir(parents=True)
    ids = list(CHILDREN)
    layout.bm25_index.write_bytes(pickle.dumps(BM25Okapi([tokenize(CHILDREN[i]) for i in ids])))
    layout.bm25_ids.write_text(json.dumps(ids), encoding="utf-8")


def _v2_world(root: Path, prefix=BGE_QUERY_INSTRUCTION) -> IndexLayout:
    layout = IndexLayout("v2", "index-v2", None, root / "v2.db", root / "bm25", root / "emb", query_prefix=prefix)
    _bm25_files(layout)
    with sqlite3.connect(layout.db_path) as db:
        db.executescript(SCHEMA)
        for aid, year in PAPERS.items():
            db.execute("INSERT INTO papers (arxiv_id, title, authors, year, categories, citation_count,"
                       " influential_citation_count, s2_tldr, abstract) VALUES (?,?,?,?,?,?,?,?,?)",
                       (aid, f"Paper {aid}", "[]", year, "[]", 10, 1, "", METADATA_ABSTRACT.format(aid)))
        for pid, (aid, text) in PARENTS.items():
            db.execute("INSERT INTO parent_chunks (chunk_id, arxiv_id, title, section, section_heading, year, text,"
                       " char_count, extraction_method) VALUES (?,?,?,?,?,?,?,?,?)",
                       (pid, aid, f"Paper {aid}", "S", "Parent heading", PAPERS[aid], text, len(text), "grobid"))
        for row, (cid, text) in enumerate(CHILDREN.items()):
            aid, pid = cid.split("::")[0], cid.split("::child")[0]
            db.execute("INSERT INTO child_chunks (chunk_id, row_index, arxiv_id, parent_chunk_id, title, section,"
                       " section_heading, year, text, char_count, extraction_method) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (cid, row, aid, pid, f"Paper {aid}", "S", "Child heading", PAPERS[aid], text, len(text), "grobid"))
        for row, aid in enumerate(PAPERS):
            text = EMBEDDED_ABSTRACT.format(aid)
            db.execute("INSERT INTO abstract_chunks (chunk_id, row_index, arxiv_id, title, year, text, abstract_source,"
                       " char_count, token_count, truncated, extraction_method) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (f"{aid}::abstract", row, aid, f"Paper {aid}", PAPERS[aid], text, "grobid", len(text), 9, 0,
                        "grobid"))
    return layout


def _v1_world(root: Path) -> IndexLayout:
    """v1's tables: no child_chunks, no abstract_chunks (as the frozen v1 database)."""
    layout = IndexLayout("v1", "index-v1", None, root / "v1.db", root / "bm25", root / "emb",
                         query_prefix=V1_QUERY_PREFIX)
    _bm25_files(layout)
    with sqlite3.connect(layout.db_path) as db:
        db.execute("CREATE TABLE parent_chunks (chunk_id TEXT PRIMARY KEY, arxiv_id TEXT, title TEXT, section TEXT,"
                   " section_heading TEXT, year INTEGER, text TEXT, char_count INTEGER, extraction_method TEXT,"
                   " parent_chunk_id TEXT)")
        db.execute("CREATE TABLE papers (arxiv_id TEXT PRIMARY KEY, title TEXT, abstract TEXT, citation_count INTEGER,"
                   " influential_citation_count INTEGER, s2_tldr TEXT, year INTEGER)")
        for pid, (aid, text) in PARENTS.items():
            db.execute("INSERT INTO parent_chunks VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (pid, aid, f"Paper {aid}", "S", "Parent heading", PAPERS[aid], text, len(text), "grobid", ""))
        for aid, year in PAPERS.items():
            db.execute("INSERT INTO papers VALUES (?,?,?,?,?,?,?)",
                       (aid, f"Paper {aid}", METADATA_ABSTRACT.format(aid), 10, 1, "", year))
    return layout


@pytest.fixture(autouse=True)
def _fakes(monkeypatch):
    tracing.shutdown_tracing()
    monkeypatch.setattr(retriever_mod, "SentenceTransformer", lambda *a, **k: FakeModel())
    monkeypatch.setattr(retriever_mod, "Pinecone", FakePinecone)
    FakeModel.encoded = []
    FakeIndex.dense = []
    yield
    tracing.shutdown_tracing()


@pytest.fixture
def v2(tmp_path):
    return _v2_world(tmp_path / "v2")


@pytest.fixture
def v1(tmp_path):
    return _v1_world(tmp_path / "v1")


def papers_of(results):
    return [r.arxiv_id for r in results]


# --- 3.1: the query prefix belongs to the index ----------------------------------------------

def test_each_index_has_its_own_query_prefix():
    assert V1_INDEX.query_prefix == V1_QUERY_PREFIX == "BGE query: "
    assert V2_INDEX.query_prefix == BGE_QUERY_INSTRUCTION == "Represent this sentence for searching relevant passages: "
    assert not hasattr(config, "BGE_QUERY_PREFIX"), "no program-wide prefix left to drift from the index's"


def test_the_retriever_embeds_with_its_layouts_prefix(v1, v2):
    for layout in (v1, v2):
        r = retriever_mod.HybridRetriever(layout)
        FakeModel.encoded.clear()
        r.retrieve("low rank adaptation", top_k=3)
        assert FakeModel.encoded == [f"{layout.query_prefix}low rank adaptation"]
        assert r.settings()["query_prefix"] == layout.query_prefix


def test_no_code_uses_a_program_wide_prefix():
    root = Path(__file__).resolve().parents[1]
    offenders = [str(p.relative_to(root)) for folder in ("src", "eval", "scripts")
                 for p in (root / folder).rglob("*.py")
                 if "baseline_v1" not in p.parts and "BGE_QUERY_PREFIX" in p.read_text(encoding="utf-8")]
    assert offenders == []


# --- 3.2: the per-paper cap is a setting ---------------------------------------------------------

def test_the_cap_defaults_to_one_and_two_allows_a_second_parent(v2):
    FakeIndex.dense = ["A::parent::0000::child::0000", "A::parent::0000::child::0001",
                       "A::parent::0001::child::0000", "C::parent::0000::child::0000"]
    one = retriever_mod.HybridRetriever(v2)
    assert one.max_chunks_per_paper == config.MAX_CHUNKS_PER_PAPER == 1
    assert papers_of(one.retrieve("zzz unrelated", top_k=10)) == ["A", "C"]

    two = retriever_mod.HybridRetriever(v2, max_chunks_per_paper=2)
    got = two.retrieve("zzz unrelated", top_k=10)
    # A's second child shares the first one's parent, so it is skipped; A's other parent is the second A result
    assert [r.chunk_id for r in got] == ["A::parent::0000::child::0000", "A::parent::0001::child::0000",
                                         "C::parent::0000::child::0000"]


@pytest.mark.parametrize("bad", [0, -1, True, "2", 1.5])
def test_a_bad_cap_is_refused(v2, bad):
    with pytest.raises(ValueError, match="max_chunks_per_paper"):
        retriever_mod.HybridRetriever(v2, max_chunks_per_paper=bad)


# --- 3.3: a BM25-only child is read from child_chunks -----------------------------------------

def test_a_v2_bm25_only_child_comes_from_child_chunks(v2):
    FakeIndex.dense = ["D::parent::0000::child::0000"]  # dense never returns C
    r = retriever_mod.HybridRetriever(v2)
    got = {c.arxiv_id: c for c in r.retrieve("byte pair encoding merges", top_k=10)}
    c = got["C"]
    assert c.chunk_id == "C::parent::0000::child::0000" and c.dense_score == 0.0 and c.bm25_score > 0
    assert c.parent_chunk_id == "C::parent::0000" and c.text == "BPE parent text"  # parent expanded
    assert c.title == "Paper C" and c.year == 2016 and c.extraction_method == "grobid"


def test_the_child_chunks_lookup_returns_the_same_papers_as_the_old_fallback(v2):
    """Recall neutrality (review): the same paper IDs per question with and without child_chunks."""
    FakeIndex.dense = ["D::parent::0000::child::0000", "B::abstract"]
    questions = ["byte pair encoding merges", "low rank adaptation", "adapter layers", "protein folding"]
    new = retriever_mod.HybridRetriever(v2)
    old = retriever_mod.HybridRetriever(v2)
    old.has_child_chunks = False  # the v1 lookup: parent derived from the chunk ID
    for q in questions:
        assert papers_of(new.retrieve(q, top_k=10, include_abstracts=True)) == \
               papers_of(old.retrieve(q, top_k=10, include_abstracts=True)), q


def test_a_bm25_id_missing_from_child_chunks_is_unresolved(v2):
    with sqlite3.connect(v2.db_path) as db:
        db.execute("DELETE FROM child_chunks WHERE chunk_id = 'C::parent::0000::child::0000'")
    r = retriever_mod.HybridRetriever(v2)
    assert "C" not in papers_of(r.retrieve("byte pair encoding merges", top_k=10))


# --- D4: abstract hits by ID, with the embedded text ------------------------------------------

def test_a_ranked_v2_abstract_hit_returns_the_embedded_text(v2):
    FakeIndex.dense = ["B::abstract", "A::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2)
    hit = next(c for c in r.retrieve("zzz unrelated", top_k=10) if c.chunk_id == "B::abstract")
    assert hit.retrieval_method == "hybrid" and hit.rrf_score > 0
    assert hit.text == EMBEDDED_ABSTRACT.format("B") != METADATA_ABSTRACT.format("B")
    assert hit.char_count == len(hit.text)


def _spy_counts(r, monkeypatch):
    """Record the step counts the walk (_assemble, or _assemble_keys at parent level) reports to the
    sqlite_lookup span."""
    seen = []
    for name in ("_assemble", "_assemble_keys"):
        real = getattr(r, name)
        monkeypatch.setattr(r, name, lambda *a, _real=real, **k: (lambda out: seen.append(out[1]) or out)(_real(*a, **k)))
    return seen


@pytest.mark.parametrize("include_abstracts", [False, True])
def test_a_v2_abstract_hit_without_its_embedded_row_never_carries_metadata_text(v2, monkeypatch, caplog,
                                                                                include_abstracts):
    # Review of Stage B: the metadata abstract must not be substituted under a ranked v2 hit
    with sqlite3.connect(v2.db_path) as db:
        db.execute("DELETE FROM abstract_chunks WHERE arxiv_id = 'B'")
    FakeIndex.dense = ["B::abstract", "A::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2)
    counts = _spy_counts(r, monkeypatch)
    with caplog.at_level("WARNING", logger=retriever_mod.__name__):
        got = r.retrieve("zzz unrelated", top_k=10, include_abstracts=include_abstracts)
    b = [c for c in got if c.chunk_id == "B::abstract"]
    assert len(b) == 1 and b[0].retrieval_method == "hybrid"  # still the ranked hit, never a supplement
    assert b[0].text == "" and b[0].char_count == 0
    assert all(c.text != METADATA_ABSTRACT.format("B") for c in got if c.retrieval_method == "hybrid")
    assert counts[-1]["missing_embedded_abstract"] == 1 and counts[-1]["missing_text"] == 1
    assert "B::abstract" in caplog.text


def test_a_present_embedded_row_reports_nothing_missing(v2, monkeypatch):
    FakeIndex.dense = ["B::abstract", "A::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2)
    counts = _spy_counts(r, monkeypatch)
    r.retrieve("zzz unrelated", top_k=10)
    assert counts[-1]["missing_embedded_abstract"] == 0 and counts[-1]["abstract_hits"] == 1


def test_a_v1_abstract_hit_still_returns_the_metadata_abstract(v1):
    FakeIndex.dense = ["B::abstract"]
    r = retriever_mod.HybridRetriever(v1)
    hit = next(c for c in r.retrieve("zzz unrelated", top_k=10) if c.chunk_id == "B::abstract")
    assert hit.text == METADATA_ABSTRACT.format("B")


def test_no_duplicate_abstract_id_and_supplements_in_rank_order(v2):
    FakeIndex.dense = ["D::parent::0000::child::0000", "B::abstract", "A::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2)
    got = r.retrieve("zzz unrelated", top_k=10, include_abstracts=True)
    ids = [c.chunk_id for c in got]
    assert len(ids) == len(set(ids)), "a ranked abstract and its supplement share an ID"
    ranked_b = [c for c in got if c.chunk_id == "B::abstract"]
    assert len(ranked_b) == 1 and ranked_b[0].retrieval_method == "hybrid"
    supplements = [c.arxiv_id for c in got if c.retrieval_method == "abstract_supplement"]
    assert supplements == ["D", "A"]  # the other papers, in rank order
    assert all(c.text == METADATA_ABSTRACT.format(c.arxiv_id) for c in got
               if c.retrieval_method == "abstract_supplement")


def test_without_parent_expansion_a_body_hit_returns_its_own_text(v2):
    FakeIndex.dense = ["A::parent::0000::child::0000", "B::abstract"]
    r = retriever_mod.HybridRetriever(v2)
    got = {c.chunk_id: c for c in r.retrieve("zzz unrelated", top_k=10, use_parent=False)}
    body = got["A::parent::0000::child::0000"]
    assert body.text == CHILDREN["A::parent::0000::child::0000"] != METADATA_ABSTRACT.format("A")
    assert got["B::abstract"].text == EMBEDDED_ABSTRACT.format("B")


def test_v1_refuses_use_parent_false(v1):
    r = retriever_mod.HybridRetriever(v1)
    with pytest.raises(ValueError, match="child_chunks"):
        r.retrieve("low rank adaptation", top_k=3, use_parent=False)


# --- 3.4: paper metadata once per chunk ------------------------------------------------------

def test_paper_metadata_is_fetched_once_per_result(v2, monkeypatch):
    FakeIndex.dense = ["B::abstract", "A::parent::0000::child::0000", "C::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2)
    calls = []
    real = r._fetch_paper_metadata
    monkeypatch.setattr(r, "_fetch_paper_metadata", lambda conn, aid: calls.append(aid) or real(conn, aid))
    got = r.retrieve("zzz unrelated", top_k=10)
    assert sorted(calls) == sorted(papers_of(got))


# --- the agent's retry merge -----------------------------------------------------------------

def _chunk(cid, method="hybrid", rrf=0.0, text="t"):
    return RetrievedChunk(chunk_id=cid, arxiv_id=cid.split("::")[0], title="", section="", section_heading="",
                          year=0, text=text, char_count=len(text), parent_chunk_id="", extraction_method="",
                          citation_count=0, influential_citation_count=0, rrf_score=rrf, retrieval_method=method)


def test_merge_keeps_a_ranked_abstract_over_a_later_supplement():
    ranked = _chunk("B::abstract", "hybrid", 0.03, "embedded")
    supplement = _chunk("B::abstract", "abstract_supplement", 0.0, "metadata")
    other = _chunk("A::parent::0000::child::0000", "hybrid", 0.02)
    merged = retriever_node.merge_retrievals([ranked], [supplement, other])
    assert [c.chunk_id for c in merged] == ["B::abstract", "A::parent::0000::child::0000"]
    assert merged[0] is ranked


def test_merge_otherwise_lets_the_newer_chunk_win():
    old_ranked, new_ranked = _chunk("B::abstract", rrf=0.01, text="old"), _chunk("B::abstract", rrf=0.04, text="new")
    assert retriever_node.merge_retrievals([old_ranked], [new_ranked]) == [new_ranked]
    old_sup = _chunk("C::abstract", "abstract_supplement", text="old")
    new_sup = _chunk("C::abstract", "abstract_supplement", text="new")
    assert retriever_node.merge_retrievals([old_sup], [new_sup]) == [new_sup]
    supplement, ranked = _chunk("D::abstract", "abstract_supplement"), _chunk("D::abstract", rrf=0.02)
    assert retriever_node.merge_retrievals([supplement], [ranked]) == [ranked]


def test_a_retry_keeps_the_ranked_abstract_from_the_first_round(monkeypatch):
    """The node's retry path: a reformulated query whose result has only the supplement for B."""
    ranked = _chunk("B::abstract", "hybrid", 0.03, "embedded")

    class Retry:
        layout = SimpleNamespace(name="v1")

        def retrieve(self, **kw):
            return [_chunk("B::abstract", "abstract_supplement", 0.0, "metadata"),
                    _chunk("A::parent::0000::child::0000", "hybrid", 0.02)]

    monkeypatch.setattr(retriever_node, "get_retriever", lambda: Retry())
    state = {"sub_questions": ["sq"], "reformulated_queries": {"sq": "sq reworded"}, "retrieval_iterations": 1,
             "retrieved_chunks": {"sq": [ranked]}, "reasoning_trace": []}
    out = retriever_node.run_retriever_node(state)["retrieved_chunks"]["sq"]
    b = [c for c in out if c.chunk_id == "B::abstract"]
    assert len(b) == 1 and b[0] is ranked and b[0].text == "embedded"


# --- the eval report records the retriever's own settings ----------------------------------------

def test_the_report_records_the_prefix_and_cap_the_retriever_used(tmp_path, monkeypatch):
    layout = _v2_world(tmp_path / "w", prefix="a prefix only this layout uses: ")
    monkeypatch.setitem(config.INDEX_LAYOUTS, "v2", layout)
    gold = tmp_path / "g.json"
    gold.write_text(json.dumps([{"id": "Q1", "type": "factual", "question": "byte pair encoding merges",
                                 "required_papers": ["C"], "required_hops": 1, "difficulty": "easy"}]), encoding="utf-8")
    monkeypatch.setitem(retrieval_eval.GOLD_SETS, "original20", gold)
    out = tmp_path / "report.json"
    assert retrieval_eval.main(["--index", "v2", "--gold", "original20", "--max-per-paper", "2",
                                "--out", str(out), "--no-warmup"]) == 0
    run = json.loads(out.read_text(encoding="utf-8"))["run"]
    assert run["query_prefix"] == "a prefix only this layout uses: "
    assert run["max_chunks_per_paper"] == 2
    assert run["retriever_settings"]["bm25_only_lookup"] == "child_chunks"
    assert run["retriever_settings"]["abstract_hit_text"].startswith("abstract_chunks")


def test_the_eval_refuses_a_bad_cap():
    with pytest.raises(SystemExit):
        retrieval_eval.parse_args(["--index", "v2", "--max-per-paper", "0"])


# --- 3.9: parent BM25 with parent-level fusion ------------------------------------------------

def _parent_files(layout):
    """A parent BM25 over PARENTS, as the bm25_parent stage writes it."""
    folder = layout.db_path.parent / "bm25_parent"
    folder.mkdir()
    ids = list(PARENTS)
    (folder / "bm25_index.pkl").write_bytes(pickle.dumps(BM25Okapi([tokenize(PARENTS[i][1]) for i in ids])))
    (folder / "bm25_chunk_ids.json").write_text(json.dumps(ids), encoding="utf-8")
    return folder / "bm25_index.pkl", folder / "bm25_chunk_ids.json"


@pytest.fixture
def v2p(v2, monkeypatch):
    """The v2 world with a parent BM25; the retriever opens it when bm25_level="parent"."""
    files = _parent_files(v2)
    real = retriever_mod.HybridRetriever._local_files
    monkeypatch.setattr(retriever_mod.HybridRetriever, "_local_files",
                        lambda self: (*files, self.layout.db_path) if self.bm25_level == "parent" else real(self))
    return v2


def replay_order(dense, bm25, kd=15, kb=10, wd=2.0, wb=1.0):
    """The replays' fused order: the Stage B rule (scratchpad diag_more.py, fuse_parent_level, chunk
    budget; measured 0.533 / 0.760) and, with weights, the Stage C diagnosis (stage_c_diag.py,
    fused_keys; 1:1, 30 / 10 measured 0.725 / 0.785). Keys enter dense first and the sort is stable,
    so an equal score keeps the dense key first."""
    def key(c): return c.split("::child")[0] if "::child" in c else c
    def distinct(seq):
        return list(dict.fromkeys(key(c) for c in seq))
    d, b = distinct(dense[:kd]), distinct(bm25[:kb])
    rrf = {}
    for i, k in enumerate(d): rrf[k] = rrf.get(k, 0) + wd / (60 + i + 1)
    for i, k in enumerate(b): rrf[k] = rrf.get(k, 0) + wb / (60 + i + 1)
    return sorted(rrf.items(), key=lambda x: x[1], reverse=True)


def replay_walk(order, n=10):
    """The replays' walk: keys in fused order, one per paper, n papers."""
    out = []
    for k, _ in order:
        if len(out) >= n: break
        if k.split("::")[0] not in [o.split("::")[0] for o in out]: out.append(k)
    return out


def replay_parent_level(dense, bm25, kd=15, kb=10, wd=2.0, wb=1.0):
    """The papers the replay returns: the live retriever must give the same papers."""
    return [k.split("::")[0] for k in replay_walk(replay_order(dense, bm25, kd, kb, wd, wb))]


def bm25_parent_ranking(query):
    model = BM25Okapi([tokenize(PARENTS[i][1]) for i in PARENTS])
    scores = model.get_scores(tokenize(query))
    order = np.argsort(scores)[::-1]
    return [list(PARENTS)[i] for i in order if scores[i] > 0]


PARENT_CASES = [
    (["A::parent::0000::child::0001", "D::parent::0000::child::0000", "A::parent::0000::child::0000"], "lora parent"),
    (["B::abstract", "C::parent::0000::child::0000", "A::parent::0001::child::0000"], "bpe folding"),
    (["D::parent::0000::child::0000", "A::parent::0001::child::0000", "A::parent::0000::child::0000",
      "B::abstract"], "adapters"),
    ([], "lora bpe"),
    (["C::parent::0000::child::0000"], "zzz unrelated"),
]


@pytest.mark.parametrize("dense, query", PARENT_CASES)
def test_parent_level_fusion_gives_the_papers_the_stage_b_replay_measured(v2p, dense, query):
    FakeIndex.dense = dense
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent")
    expected = replay_parent_level(dense, bm25_parent_ranking(query))
    assert papers_of(r.retrieve(query, top_k=10)) == expected


def test_a_parent_ranks_where_its_best_child_ranked_and_returns_its_own_text(v2p):
    FakeIndex.dense = ["A::parent::0000::child::0001", "D::parent::0000::child::0000", "A::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent")
    got = r.retrieve("zzz unrelated", top_k=10)                # no BM25 match: dense keys only
    assert [c.chunk_id for c in got] == ["A::parent::0000", "D::parent::0000"]
    a = got[0]
    assert a.rrf_score == pytest.approx(2.0 / 61) and a.dense_score == pytest.approx(1.0)   # the first child's
    assert a.text == PARENTS["A::parent::0000"][1] and a.parent_chunk_id == "A::parent::0000"
    assert a.section_heading == "Parent heading" and a.char_count == len(a.text)


def test_bm25_parents_are_fused_with_the_dense_keys_they_share(v2p):
    FakeIndex.dense = ["D::parent::0000::child::0000", "A::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent")
    got = {c.chunk_id: c for c in r.retrieve("lora", top_k=10)}
    a = got["A::parent::0000"]                                  # dense rank 2 + BM25 rank 1
    assert a.rrf_score == pytest.approx(2.0 / 62 + 1.0 / 61) and a.bm25_score > 0
    assert list(got)[0] == "A::parent::0000"


def test_a_ranked_abstract_key_returns_the_embedded_abstract(v2p):
    FakeIndex.dense = ["B::abstract", "C::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent")
    got = {c.chunk_id: c for c in r.retrieve("zzz unrelated", top_k=10, include_abstracts=True)}
    assert got["B::abstract"].text == EMBEDDED_ABSTRACT.format("B") and got["B::abstract"].retrieval_method == "hybrid"
    assert len([c for c in got.values() if c.arxiv_id == "B"]) == 1          # no duplicate supplement
    assert got["C::abstract"].retrieval_method == "abstract_supplement"


def test_the_chunk_budgets_cut_each_list_before_it_is_collapsed(v2p):
    FakeIndex.dense = ["A::parent::0000::child::0000", "C::parent::0000::child::0000", "D::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent")
    assert papers_of(r.retrieve("zzz unrelated", top_k=10, top_k_dense=2)) == ["A", "C"]
    FakeIndex.dense = []
    ranking = bm25_parent_ranking("lora bpe folding")
    assert len(ranking) == 3                                    # three parents match, only the first counts
    assert papers_of(r.retrieve("lora bpe folding", top_k=10, top_k_bm25=1)) == [ranking[0].split("::")[0]]


def test_the_cap_keeps_one_parent_per_paper(v2p, monkeypatch):
    FakeIndex.dense = ["A::parent::0000::child::0000", "A::parent::0001::child::0000", "C::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent")
    counts = _spy_counts(r, monkeypatch)
    assert [c.chunk_id for c in r.retrieve("zzz unrelated", top_k=10)] == ["A::parent::0000", "C::parent::0000"]
    assert counts[-1]["skipped_paper_cap"] == 1
    two = retriever_mod.HybridRetriever(v2p, bm25_level="parent", max_chunks_per_paper=2)
    assert papers_of(two.retrieve("zzz unrelated", top_k=10)) == ["A", "A", "C"]


def test_a_fused_key_missing_from_the_database_is_counted_and_skipped(v2p, monkeypatch, caplog):
    with sqlite3.connect(v2p.db_path) as db:
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute("DELETE FROM parent_chunks WHERE chunk_id = 'D::parent::0000'")
    FakeIndex.dense = ["D::parent::0000::child::0000", "A::parent::0000::child::0000"]
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent")
    counts = _spy_counts(r, monkeypatch)
    with caplog.at_level("WARNING", logger=retriever_mod.__name__):
        assert papers_of(r.retrieve("zzz unrelated", top_k=10)) == ["A"]
    assert counts[-1]["unresolved_keys"] == 1 and "D::parent::0000" in caplog.text


def test_parent_level_refuses_child_texts_and_bad_levels(v2p):
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent")
    with pytest.raises(ValueError, match="parent-level"):
        r.retrieve("lora", top_k=3, use_parent=False)
    with pytest.raises(ValueError, match="bm25_level"):
        retriever_mod.HybridRetriever(v2p, bm25_level="parents")


def test_v1_has_no_parent_bm25(v1):
    with pytest.raises(ValueError, match="no parent BM25"):
        retriever_mod.HybridRetriever(v1, bm25_level="parent")


def test_the_child_level_stays_the_default(v2p):
    r = retriever_mod.HybridRetriever(v2p)
    assert r.bm25_level == "child" and r.bm25_chunk_ids == list(CHILDREN)
    assert (r.settings()["bm25_level"], r.settings()["fusion"]) == ("child", "chunk")
    assert r.settings()["bm25_only_lookup"] == "child_chunks"


def test_a_parent_bm25_eval_run_says_so_in_its_report_and_name(v2p, tmp_path, monkeypatch):
    monkeypatch.setitem(config.INDEX_LAYOUTS, "v2", v2p)
    gold = tmp_path / "g.json"
    gold.write_text(json.dumps([{"id": "Q1", "type": "factual", "question": "byte pair encoding merges",
                                 "required_papers": ["C"], "required_hops": 1, "difficulty": "easy"}]), encoding="utf-8")
    monkeypatch.setitem(retrieval_eval.GOLD_SETS, "original20", gold)
    monkeypatch.setattr(retrieval_eval, "RESULTS_DIR", tmp_path / "results")
    assert retrieval_eval.main(["--index", "v2", "--gold", "original20", "--bm25", "parent", "--no-warmup"]) == 0
    report = next((tmp_path / "results").glob("retrieval_v2_original20_bm25parent_*.json"))
    run = json.loads(report.read_text(encoding="utf-8"))["run"]
    assert run["bm25_level"] == "parent" and run["retriever_settings"]["fusion"] == "parent"
    # review of 3.9: the table this mode reads, not the child mode's
    assert run["retriever_settings"]["bm25_only_lookup"].startswith("parent_chunks")
    assert Path(run["bm25_index"]).parent.name == "bm25_parent"


# --- 3.10: RRF weights and chunk budgets (opt-in, parent-level fusion) ---------------------------

EQUAL = (1.0, 1.0)


@pytest.mark.parametrize("dense, query", PARENT_CASES)
@pytest.mark.parametrize("kd, kb", [(30, 10), (15, 10), (2, 1)])
def test_equal_weights_give_the_papers_the_stage_c_replay_measured(v2p, dense, query, kd, kb):
    FakeIndex.dense = dense
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent", rrf_weights=EQUAL, top_k_dense=kd, top_k_bm25=kb)
    assert papers_of(r.retrieve(query, top_k=10)) == replay_parent_level(dense, bm25_parent_ranking(query), kd, kb, *EQUAL)


def test_equal_scores_keep_the_replays_order_dense_key_first(v2p):
    """Review of 3.10: under 1:1 a dense-only key and a BM25-only key at the same rank score the same;
    the replay keeps the dense key first (inserted first, stable sort), and so must the retriever."""
    FakeIndex.dense = ["D::parent::0000::child::0000", "C::parent::0000::child::0000"]
    query = "lora adapters"
    ranking = bm25_parent_ranking(query)
    assert {k.split("::")[0] for k in ranking} == {"A"}          # BM25-only keys, none shared with dense
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent", rrf_weights=EQUAL)
    got = r.retrieve(query, top_k=10)
    expected = replay_walk(replay_order(FakeIndex.dense, ranking, wd=1.0, wb=1.0))
    assert [c.chunk_id for c in got] == expected
    assert expected[:2] == ["D::parent::0000", ranking[0]]      # D (dense 1st) before A (BM25 1st) ...
    assert got[0].rrf_score == got[1].rrf_score == 1.0 / 61      # ... at exactly the same score


def test_the_default_weights_and_budgets_are_unchanged(v1, v2p):
    assert config.RRF_WEIGHTS == (2.0, 1.0) and (config.TOP_K_DENSE, config.TOP_K_BM25) == (15, 10)
    for r in (retriever_mod.HybridRetriever(v1), retriever_mod.HybridRetriever(v2p),
              retriever_mod.HybridRetriever(v2p, bm25_level="parent")):
        s = r.settings()
        assert s["rrf_weights"] == {"dense": 2.0, "bm25": 1.0}
        assert (s["top_k_dense_default"], s["top_k_bm25_default"]) == (15, 10)


def test_other_weights_need_parent_level_fusion_and_valid_values(v1, v2p):
    for layout in (v1, v2p):
        with pytest.raises(ValueError, match="bm25_level='parent'"):
            retriever_mod.HybridRetriever(layout, rrf_weights=EQUAL)
    assert retriever_mod.HybridRetriever(v2p, rrf_weights=(2, 1)).rrf_weights == (2.0, 1.0)   # the default
    for bad in [(1.0,), (1.0, 1.0, 1.0), (0, 1), (1, -1), (float("nan"), 1), (float("inf"), 1), (True, 1),
                ("1", "1"), None]:
        with pytest.raises(ValueError, match="rrf_weights"):
            retriever_mod.HybridRetriever(v2p, bm25_level="parent", rrf_weights=bad)
    for name in ("top_k_dense", "top_k_bm25"):
        for bad in (0, -3, 2.5, True, "30"):
            with pytest.raises(ValueError, match=name):
                retriever_mod.HybridRetriever(v2p, bm25_level="parent", **{name: bad})


def test_retrieve_uses_the_retrievers_budgets_unless_a_call_passes_its_own(v2p, monkeypatch):
    dense_asked, bm25_asked = [], []
    real_query = FakeIndex.query
    monkeypatch.setattr(FakeIndex, "query", lambda self, vector, top_k, include_metadata:
                        (dense_asked.append(top_k), real_query(self, vector, top_k, include_metadata))[1])
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent", rrf_weights=EQUAL, top_k_dense=30, top_k_bm25=7)
    real_bm25 = r._bm25_search
    monkeypatch.setattr(r, "_bm25_search", lambda q, top_k: (bm25_asked.append(top_k), real_bm25(q, top_k=top_k))[1])
    r.retrieve("lora", top_k=10)
    r.retrieve("lora", top_k=10, top_k_dense=20, top_k_bm25=20)    # a caller's own budgets still win
    assert dense_asked == [30, 20] and bm25_asked == [7, 20]


def test_the_root_span_records_the_effective_weights_and_budgets(v2p):
    from opentelemetry.sdk.trace import SpanProcessor

    class Keep(SpanProcessor):
        spans = []

        def on_end(self, span):
            Keep.spans.append(span)
    tracing.init_tracing(enabled=True, exporter="none")
    tracing.add_span_processor(Keep())
    r = retriever_mod.HybridRetriever(v2p, bm25_level="parent", rrf_weights=EQUAL, top_k_dense=30)
    r.retrieve("lora", top_k=10)
    root = next(s for s in Keep.spans if s.name == retriever_mod.RETRIEVE_SPAN)
    a = root.attributes
    assert (a["retrieval.rrf_weight.dense"], a["retrieval.rrf_weight.bm25"]) == EQUAL
    assert (a["retrieval.top_k_dense"], a["retrieval.top_k_bm25"]) == (30, 10)


def _one_question_eval(v2p, tmp_path, monkeypatch, folder):
    monkeypatch.setitem(config.INDEX_LAYOUTS, "v2", v2p)
    gold = tmp_path / "g.json"
    gold.write_text(json.dumps([{"id": "Q1", "type": "factual", "question": "byte pair encoding merges",
                                 "required_papers": ["C"], "required_hops": 1, "difficulty": "easy"}]), encoding="utf-8")
    monkeypatch.setitem(retrieval_eval.GOLD_SETS, "original20", gold)
    monkeypatch.setattr(retrieval_eval, "RESULTS_DIR", tmp_path / folder)
    return ["--index", "v2", "--gold", "original20", "--bm25", "parent", "--no-warmup"]


def test_a_310_eval_run_records_the_effective_weights_and_budgets(v2p, tmp_path, monkeypatch):
    argv = _one_question_eval(v2p, tmp_path, monkeypatch, "set")
    assert retrieval_eval.main(argv + ["--rrf-weights", "1:1", "--top-k-dense", "30", "--top-k-bm25", "10"]) == 0
    report = next((tmp_path / "set").glob("retrieval_v2_original20_bm25parent_rrf1-1_d30_b10_*.json"))
    run = json.loads(report.read_text(encoding="utf-8"))["run"]
    assert run["rrf_weights"] == run["retriever_settings"]["rrf_weights"] == {"dense": 1.0, "bm25": 1.0}
    assert (run["top_k_dense"], run["top_k_bm25"]) == (30, 10)

    argv = _one_question_eval(v2p, tmp_path, monkeypatch, "default")   # no flags: the defaults, no tag
    assert retrieval_eval.main(argv) == 0
    report = next((tmp_path / "default").glob("retrieval_v2_original20_bm25parent_*.json"))
    assert "rrf" not in report.name
    run = json.loads(report.read_text(encoding="utf-8"))["run"]
    assert run["rrf_weights"] == {"dense": 2.0, "bm25": 1.0} and (run["top_k_dense"], run["top_k_bm25"]) == (15, 10)


@pytest.mark.parametrize("argv", [
    ["--rrf-weights", "1:1"],                                   # other weights need --bm25 parent
    ["--bm25", "parent", "--rrf-weights", "1"], ["--bm25", "parent", "--rrf-weights", "1:1:1"],
    ["--bm25", "parent", "--rrf-weights", "0:1"], ["--bm25", "parent", "--rrf-weights", "1:-1"],
    ["--bm25", "parent", "--rrf-weights", "a:b"], ["--bm25", "parent", "--rrf-weights", "nan:1"],
    ["--top-k-dense", "0"], ["--top-k-bm25", "-1"],
])
def test_the_eval_refuses_bad_fusion_settings_before_connecting(argv):
    with pytest.raises(SystemExit):
        retrieval_eval.parse_args(["--index", "v2", *argv])


def test_the_eval_accepts_the_default_weights_in_child_mode():
    args = retrieval_eval.parse_args(["--index", "v1", "--rrf-weights", "2:1"])
    assert args.rrf_weights == (2.0, 1.0)


# --- 3.10 rollout: the agent uses the configuration that passed Checkpoint 3 ------------------------

CHECKPOINT3 = {"bm25_level": "parent", "rrf_weights": (1.0, 1.0), "top_k_dense": 30, "top_k_bm25": 10, "top_k": 10}


def test_the_agent_table_covers_every_index_and_v2_is_the_default():
    assert set(config.AGENT_RETRIEVAL) == set(config.INDEX_LAYOUTS) == set(config.RESTORE_COMMANDS)
    assert config.DEFAULT_INDEX == "v2", "v2 since Phase 3 (Checkpoint 3 passed; agent and API rolled out)"
    assert config.RESTORE_COMMANDS["v2"].endswith("data/snapshots/paperpilot-v2.1-artifacts.zip")
    v1 = config.agent_retrieval("v1")                     # v1's agent settings, unchanged
    assert v1["retriever"] == {"bm25_level": "child"}
    assert v1["first"] == {"top_k_dense": 10, "top_k_bm25": 10, "top_k": 10}
    assert v1["retry"] == {"top_k_dense": 20, "top_k_bm25": 20, "top_k": 15}


def test_v2s_first_pass_is_the_checkpoint_configuration_and_the_retry_never_shrinks_it():
    v2 = config.agent_retrieval("v2")
    assert {**v2["retriever"], **v2["first"]} == CHECKPOINT3
    for name in config.AGENT_RETRIEVAL:
        cfg = config.agent_retrieval(name)
        assert all(cfg["retry"][k] >= cfg["first"][k] for k in ("top_k_dense", "top_k_bm25", "top_k"))
    assert config.AGENT_INCLUDE_ABSTRACTS is True          # as the eval's include_abstracts=True


def test_agent_retrieval_refuses_a_shrinking_retry_and_unknown_indexes(monkeypatch):
    with pytest.raises(ValueError, match="no agent retrieval configuration"):
        config.agent_retrieval("v3")
    bad = {"retriever": {}, "first": {"top_k_dense": 30, "top_k_bm25": 10, "top_k": 10},
           "retry": {"top_k_dense": 20, "top_k_bm25": 20, "top_k": 15}}          # the old 20-dense retry
    monkeypatch.setitem(config.AGENT_RETRIEVAL, "v2", bad)
    with pytest.raises(ValueError, match="retry's top_k_dense"):
        config.agent_retrieval("v2")


@pytest.fixture
def agent_on(monkeypatch):
    """The agent's retriever singleton built fresh for the named world (PAPERPILOT_INDEX)."""
    def use(name, layout):
        monkeypatch.setitem(config.INDEX_LAYOUTS, name, layout)
        monkeypatch.setenv("PAPERPILOT_INDEX", name)
        monkeypatch.setattr(retriever_node, "_retriever_instance", None)
        return retriever_node.get_retriever()
    return use


def test_the_agent_builds_v2_with_parent_bm25_and_equal_weights(v2p, agent_on):
    r = agent_on("v2", v2p)
    s = r.settings()
    assert (r.layout.name, s["bm25_level"], s["fusion"]) == ("v2", "parent", "parent")
    assert s["rrf_weights"] == {"dense": 1.0, "bm25": 1.0}


def test_the_agent_on_v1_keeps_child_bm25_and_2_to_1(v1, agent_on):
    s = agent_on("v1", v1).settings()
    assert (s["bm25_level"], s["rrf_weights"]) == ("child", {"dense": 2.0, "bm25": 1.0})


def _node_calls(retriever, monkeypatch):
    calls = []
    real = retriever.retrieve
    monkeypatch.setattr(retriever, "retrieve", lambda **kw: (calls.append(kw), real(**kw))[1])
    return calls


@pytest.mark.parametrize("dense, query", PARENT_CASES)
def test_the_agents_v2_first_pass_returns_what_the_checkpoint_measured(v2p, agent_on, monkeypatch, dense, query):
    """The node's first pass on v2 = the eval's 3.10 call (1:1, 30 / 10, top 10, abstracts)."""
    FakeIndex.dense = dense
    r = agent_on("v2", v2p)
    calls = _node_calls(r, monkeypatch)
    state = {"sub_questions": [query], "retrieval_iterations": 0, "reasoning_trace": []}
    out = retriever_node.run_retriever_node(state)
    assert calls == [{"query": query, "top_k": 10, "top_k_dense": 30, "top_k_bm25": 10,
                      "use_parent": True, "include_abstracts": True}]
    measured = retriever_mod.HybridRetriever(v2p, bm25_level="parent", rrf_weights=EQUAL, top_k_dense=30, top_k_bm25=10)
    want = measured.retrieve(query, top_k=10, include_abstracts=True)
    assert [c.chunk_id for c in out["retrieved_chunks"][query]] == [c.chunk_id for c in want]
    assert out["reasoning_trace"][-1]["index"] == "v2" and out["reasoning_trace"][-1]["budgets"]["top_k_dense"] == 30


def test_the_agents_v2_retry_keeps_the_first_pass_budgets(v2p, agent_on, monkeypatch):
    FakeIndex.dense = ["A::parent::0000::child::0001", "D::parent::0000::child::0000", "C::parent::0000::child::0000"]
    r = agent_on("v2", v2p)
    calls = _node_calls(r, monkeypatch)
    first = retriever_node.run_retriever_node({"sub_questions": ["sq"], "retrieval_iterations": 0,
                                               "reasoning_trace": []})
    retry = retriever_node.run_retriever_node({**first, "reformulated_queries": {"sq": "lora adapters"}})
    assert [(c["top_k_dense"], c["top_k_bm25"], c["top_k"]) for c in calls] == [(30, 10, 10), (30, 10, 15)]
    assert calls[1]["query"] == "lora adapters" and retry["retrieval_iterations"] == 2
    kept = {c.chunk_id for c in first["retrieved_chunks"]["sq"]}
    assert kept <= {c.chunk_id for c in retry["retrieved_chunks"]["sq"]}   # the retry merges, never drops


def test_the_agents_v1_passes_are_unchanged(v1, agent_on, monkeypatch):
    FakeIndex.dense = ["A::parent::0000::child::0000", "C::parent::0000::child::0000"]
    r = agent_on("v1", v1)
    calls = _node_calls(r, monkeypatch)
    first = retriever_node.run_retriever_node({"sub_questions": ["sq"], "retrieval_iterations": 0,
                                               "reasoning_trace": []})
    retriever_node.run_retriever_node({**first, "reformulated_queries": {"sq": "lora"}})
    assert [(c["top_k_dense"], c["top_k_bm25"], c["top_k"]) for c in calls] == [(10, 10, 10), (20, 20, 15)]


# --- 3.10 rollout review: the API reads the active index's database ----------------------------

@pytest.fixture
def api_on(monkeypatch):
    """The API with the named world as the active index (PAPERPILOT_INDEX), nothing resolved yet."""
    from fastapi.testclient import TestClient
    import app as api

    def use(name, layout):
        monkeypatch.setitem(config.INDEX_LAYOUTS, name, layout)
        monkeypatch.setenv("PAPERPILOT_INDEX", name)
        monkeypatch.setattr(retriever_node, "_retriever_instance", None)
        monkeypatch.setattr(retriever_node, "_database_paths", {})
        return TestClient(api.app)
    return use


@pytest.fixture
def two_dbs(v1, v2):
    """v1 and v2 worlds whose databases differ: v2's titles say v2, v1 lacks one parent chunk. The v1
    world's papers table gains `authors`, which the real v1 database has (the API reads it)."""
    import contextlib
    with contextlib.closing(sqlite3.connect(v2.db_path)) as db, db:
        db.execute("UPDATE papers SET title = title || ' (v2)'")
    with contextlib.closing(sqlite3.connect(v1.db_path)) as db, db:
        db.execute("ALTER TABLE papers ADD COLUMN authors TEXT DEFAULT '[]'")
        db.execute("DELETE FROM parent_chunks WHERE chunk_id = 'D::parent::0000'")
    return v1, v2


def test_the_api_reads_the_active_index_database(two_dbs, api_on):
    v1, v2 = two_dbs
    client = api_on("v2", v2)
    assert client.get("/papers/A").json()["title"] == "Paper A (v2)"
    assert client.get("/stats").json() == {"papers": 4, "chunks": 4}
    assert client.get("/health").json() == {"status": "healthy", "corpus": {"papers": 4, "chunks": 4}}
    assert client.get("/papers/ZZZ").status_code == 404
    client = api_on("v1", v1)
    assert client.get("/papers/A").json()["title"] == "Paper A"
    assert client.get("/stats").json() == {"papers": 4, "chunks": 3}


def test_the_citation_cards_come_from_the_active_index_database(two_dbs, api_on, monkeypatch):
    import asyncio
    import sys
    import app as api
    _, v2 = two_dbs
    api_on("v2", v2)
    monkeypatch.setitem(sys.modules, "src.agents.graph", SimpleNamespace(
        run_agent=lambda query, max_iterations: {"answer": "x", "citations": ["A", "ZZZ"]}))

    async def events():
        return [e async for e in api.run_agent_streaming("q", 1)]
    cards = [json.loads(e.split("data: ", 1)[1]) for e in asyncio.run(events()) if e.startswith("event: citation")]
    assert [(c["arxiv_id"], c["title"]) for c in cards] == [("A", "Paper A (v2)")]      # unknown IDs skipped


def test_a_built_agent_retriever_decides_the_api_database(two_dbs, v2p, api_on, agent_on):
    _, v2 = two_dbs
    client = api_on("v2", v2)
    r = agent_on("v2", v2)
    assert retriever_node.active_database() == r.db_path == retriever_mod.database_path(v2)
    assert client.get("/papers/A").json()["title"] == "Paper A (v2)"


def test_the_api_follows_the_agents_built_retriever_not_a_later_environment(two_dbs, v2p, api_on, agent_on,
                                                                             monkeypatch):
    v1, v2 = two_dbs
    api_on("v1", v1)                                       # v1 known to the API too
    client = api_on("v2", v2)
    agent_on("v2", v2)                                     # the agent's retriever is built on v2
    monkeypatch.setenv("PAPERPILOT_INDEX", "v1")           # the environment changes afterwards
    assert client.get("/papers/A").json()["title"] == "Paper A (v2)"
    assert retriever_node.active_layout().name == "v2"     # also the index a 503 message names


def test_the_api_connection_is_read_only(two_dbs, api_on):
    import app as api
    _, v2 = two_dbs
    api_on("v2", v2)
    conn = api.connect_database()
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE papers SET title = 'changed'")
    finally:
        conn.close()


def test_a_built_layouts_database_is_the_recorded_hash_checked_version(monkeypatch, tmp_path):
    """database_path(), shared by the retriever and the API, opens the database stage build.json records."""
    from src.retrieval import index_build
    built = IndexLayout("v2", "index-v2", tmp_path, tmp_path / "database" / "paperpilot_v2.db", tmp_path / "bm25",
                        tmp_path / "emb")
    seen = []
    monkeypatch.setattr(index_build, "read_manifest", lambda layout: {"build_id": "b"})
    monkeypatch.setattr(index_build, "committed_file", lambda layout, manifest, stage, name, verify=True:
                        (seen.append((stage, name, verify)), tmp_path / "database" / "v-1" / name)[1])
    assert retriever_mod.database_path(built) == tmp_path / "database" / "v-1" / "paperpilot_v2.db"
    assert seen == [("database", "paperpilot_v2.db", True)]


def test_a_missing_database_is_a_503_and_no_file_is_created(v2, api_on, tmp_path):
    import gc
    client = api_on("v2", v2)
    gc.collect()                  # the world's builder leaves its connection to the GC (Windows locks open files)
    v2.db_path.unlink()
    for path in ("/stats", "/papers/A", "/health"):
        response = client.get(path)
        assert response.status_code == 503 and "missing" in response.json()["detail"]
    assert not v2.db_path.exists(), "a read must never create an empty database"
    unbuilt = IndexLayout("v2", "index-v2", tmp_path / "nothing", tmp_path / "nothing" / "x.db", tmp_path / "b",
                          tmp_path / "e")
    client = api_on("v2", unbuilt)
    response = client.get("/stats")
    assert response.status_code == 503 and "can't be resolved" in response.json()["detail"]


def test_a_database_that_cant_be_opened_is_a_503_not_a_500(v2, api_on, monkeypatch):
    """Review of the API fix: SQLite failing after the existence check is the same 503."""
    import gc
    import app as api
    client = api_on("v2", v2)
    gc.collect()
    v2.db_path.write_bytes(b"this is not a SQLite database" * 100)      # found only at the first statement
    for path in ("/stats", "/papers/A", "/health"):
        response = client.get(path)
        detail = response.json()["detail"]
        assert response.status_code == 503 and "can't be opened" in detail
        assert config.RESTORE_COMMANDS["v2"] in detail                  # review of the switch: the command too

    def refuse(*args, **kwargs):                                        # the file vanishes or is locked
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(api.sqlite3, "connect", refuse)
    response = client.get("/stats")
    detail = response.json()["detail"]
    assert response.status_code == 503 and "unable to open database file" in detail
    assert config.RESTORE_COMMANDS["v2"] in detail


def test_an_unknown_paperpilot_index_is_a_503_with_the_reason_not_a_500(v2, api_on, monkeypatch):
    """Review of the default switch: resolving the active index is inside the 503 handler."""
    client = api_on("v2", v2)
    monkeypatch.setenv("PAPERPILOT_INDEX", "v3")
    for path in ("/stats", "/papers/A", "/health"):
        response = client.get(path)
        assert response.status_code == 503, path
        detail = response.json()["detail"]
        assert "can't be resolved" in detail and "unknown index version 'v3'" in detail
        assert "restore index" not in detail                           # no index, so no command to name


def test_with_paperpilot_index_unset_the_agent_and_api_use_v2_and_v1_is_an_override(two_dbs, v2p, api_on,
                                                                                     monkeypatch):
    """The switch to v2 (review of the API fix): unset = v2, PAPERPILOT_INDEX=v1 = v1."""
    v1, v2 = two_dbs
    client = api_on("v1", v1)
    client = api_on("v2", v2)
    monkeypatch.delenv("PAPERPILOT_INDEX")
    assert client.get("/papers/A").json()["title"] == "Paper A (v2)"
    assert client.get("/stats").json() == {"papers": 4, "chunks": 4}
    r = retriever_node.get_retriever()
    assert (r.layout.name, r.settings()["bm25_level"], r.settings()["rrf_weights"]["dense"]) == ("v2", "parent", 1.0)
    assert retriever_node.pass_budgets(r.layout.name, 0) == {"top_k_dense": 30, "top_k_bm25": 10, "top_k": 10}

    client = api_on("v1", v1)                                     # the explicit override
    assert client.get("/papers/A").json()["title"] == "Paper A"
    assert client.get("/stats").json() == {"papers": 4, "chunks": 3}
    r = retriever_node.get_retriever()
    assert (r.layout.name, r.settings()["bm25_level"], r.settings()["rrf_weights"]["dense"]) == ("v1", "child", 2.0)


def test_a_missing_database_names_the_restore_command_for_the_active_index(v1, v2, api_on):
    import gc
    for name, layout in (("v2", v2), ("v1", v1)):
        client = api_on(name, layout)
        gc.collect()
        layout.db_path.unlink()
        detail = client.get("/stats").json()["detail"]
        assert config.RESTORE_COMMANDS[name] in detail and f"index {name}'s artifacts" in detail
    unbuilt = IndexLayout("v2", "index-v2", v2.db_path.parent / "nothing", v2.db_path.parent / "nothing" / "x.db",
                          v2.db_path.parent / "b", v2.db_path.parent / "e")
    detail = api_on("v2", unbuilt).get("/stats").json()["detail"]
    assert "can't be resolved" in detail and config.RESTORE_COMMANDS["v2"] in detail


def test_the_api_names_no_fixed_database():
    source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    assert "DB_PATH" not in source and source.count("sqlite3.connect(") == 1


# --- the reviewed 20-question answer key (Stage B, 2026-12-19) ---------------------------------

REVIEWED = {  # the approved key for the questions whose papers changed
    "Q003": ["2506.11402", "2605.22743"], "Q004": ["2311.09114", "2005.11401"],
    "Q006": ["2401.15422", "2010.01794", "2006.05477"], "Q007": ["2501.18837", "2008.04203"],
    "Q008": ["2311.17076", "2402.05808"], "Q010": ["2207.09094", "2402.01739"],
    "Q012": ["2402.18449", "2303.01421"], "Q013": ["2312.03746", "2504.02858"],
    "Q014": ["2010.12777", "2403.04792", "2509.06888"], "Q015": ["2504.12523", "2005.11401"],
    "Q018": ["2605.22643", "2507.07735"],
}


def test_the_reviewed_key_changes_only_the_approved_papers():
    original = json.loads(config.GOLD_QUESTIONS_FILE.read_text(encoding="utf-8"))
    reviewed = json.loads(config.GOLD_QUESTIONS_REVIEWED20_FILE.read_text(encoding="utf-8"))
    normalized, _ = retrieval_eval.load_gold(config.GOLD_QUESTIONS_REVIEWED20_FILE)
    assert len(normalized) == 20
    for old, new in zip(original, reviewed):
        assert (new["id"], new["question"], new["type"], new["difficulty"]) == \
               (old["id"], old["question"], old["type"], old["difficulty"]), "questions are unchanged"
        assert 2 <= len(new["required_papers"]) <= 3 and new["required_hops"] == len(new["required_papers"])
        if new["id"] in REVIEWED:
            assert new["required_papers"] == REVIEWED[new["id"]]
            assert new["review"]["original_required_papers"] == old["required_papers"] and new["review"]["reason"]
        else:
            assert new == old, f"{new['id']} was not approved for a change"


def test_the_original_key_is_untouched():
    """The frozen v1 0.550 belongs to gold_questions.json; its Q008 still lists the 2025 papers."""
    original = {q["id"]: q for q in json.loads(config.GOLD_QUESTIONS_FILE.read_text(encoding="utf-8"))}
    assert original["Q008"]["required_papers"] == ["2501.11284", "2502.06781"]
    assert len(original["Q003"]["required_papers"]) == 3


def test_the_checkpoint_group_runs_the_reviewed_20_and_the_100(tmp_path, monkeypatch, capsys):
    layout = _v2_world(tmp_path / "w")
    monkeypatch.setitem(config.INDEX_LAYOUTS, "v2", layout)
    q = {"id": "Q1", "type": "factual", "question": "byte pair encoding merges", "required_papers": ["C"],
         "required_hops": 1, "difficulty": "easy"}
    for name in ("original20", "reviewed20", "expanded100"):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps([q]), encoding="utf-8")
        monkeypatch.setitem(retrieval_eval.GOLD_SETS, name, path)
    out = tmp_path / "report.json"
    assert retrieval_eval.main(["--index", "v2", "--gold", "checkpoint", "--out", str(out), "--no-warmup"]) == 0
    assert list(json.loads(out.read_text(encoding="utf-8"))["gold_sets"]) == ["reviewed20", "expanded100"]
    printed = capsys.readouterr().out
    assert "no frozen v1 value for this gold set" in printed and "(frozen v1 0.738)" in printed
    assert "_checkpoint_" in retrieval_eval.default_output("v2", ["reviewed20", "expanded100"],
                                                           retrieval_eval.datetime.now(retrieval_eval.timezone.utc)).name
