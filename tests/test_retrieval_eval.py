"""
Tests for plan 3.0 (Phase 3 Stage A): the retriever's trace spans and the retrieval eval.

The real HybridRetriever.retrieve() runs against a tiny local world: a real SQLite database,
a real BM25 index over four child chunks, a fake Pinecone index and a fake encoder. No
network, no GPU.
"""
import json
import pickle
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from rank_bm25 import BM25Okapi

from eval import retrieval_eval
from src import config, tracing
from src.config import GOLD_QUESTIONS_EXPANDED_FILE, GOLD_QUESTIONS_FILE, IndexLayout
from src.retrieval import retriever as retriever_mod
from src.retrieval.retriever_utils import tokenize

STEPS = retriever_mod.STEP_SPANS
ALL_SPANS = (retriever_mod.RETRIEVE_SPAN, *STEPS)

CHILDREN = {  # BM25 documents, in order
    "A::parent::0000::child::0000": "low rank adaptation of large language models",
    "A::parent::0001::child::0000": "adapter layers and rank decomposition",
    "C::parent::0000::child::0000": "tokenizer vocabulary byte pair encoding merges",
    "D::parent::0000::child::0000": "protein folding with attention",
}
PARENTS = {
    "A::parent::0000": ("A", "Paper A", "LoRA parent text"),
    "A::parent::0001": ("A", "Paper A", "Adapters parent text"),
    "C::parent::0000": ("C", "Paper C", "BPE parent text"),
    "D::parent::0000": ("D", "Paper D", "Folding parent text"),
}
PAPERS = {"A": 2021, "B": 2020, "C": 2016, "D": 2022}
# What the fake Pinecone returns for every query: a child of A, B's abstract, another child of A.
DENSE = [
    ("A::parent::0000::child::0000", 0.9, {"arxiv_id": "A", "parent_chunk_id": "A::parent::0000", "title": "Paper A",
                                           "section": "S", "section_heading": "Intro", "year": 2021}),
    ("B::abstract", 0.8, {"arxiv_id": "B", "parent_chunk_id": "", "title": "Paper B", "year": 2020}),
    ("A::parent::0001::child::0000", 0.7, {"arxiv_id": "A", "parent_chunk_id": "A::parent::0001", "title": "Paper A",
                                           "section": "S", "section_heading": "Method", "year": 2021}),
]


class FakeIndex:
    def __init__(self, name):
        self.name = name

    def query(self, vector, top_k, include_metadata):
        return SimpleNamespace(matches=[SimpleNamespace(id=i, score=s, metadata=m) for i, s, m in DENSE[:top_k]])

    def describe_index_stats(self):
        return SimpleNamespace(total_vector_count=len(CHILDREN) + len(PAPERS))


class FakeModel:
    def encode(self, text, normalize_embeddings=True, convert_to_numpy=True):
        return np.ones(4, dtype=np.float32) / 2


class FakePinecone:
    def __init__(self, api_key=None):
        pass

    def Index(self, name):
        return FakeIndex(name)


def _build_world(root, name):
    layout = IndexLayout(name, f"index-{name}", None, root / "db.sqlite", root / "bm25", root / "embeddings")
    layout.bm25_dir.mkdir(parents=True)
    ids = list(CHILDREN)
    layout.bm25_index.write_bytes(pickle.dumps(BM25Okapi([tokenize(CHILDREN[i]) for i in ids])))
    layout.bm25_ids.write_text(json.dumps(ids), encoding="utf-8")
    with sqlite3.connect(layout.db_path) as db:
        db.execute("CREATE TABLE parent_chunks (chunk_id TEXT PRIMARY KEY, arxiv_id TEXT, title TEXT, section TEXT,"
                   " section_heading TEXT, year INTEGER, text TEXT, char_count INTEGER, extraction_method TEXT,"
                   " parent_chunk_id TEXT)")
        db.execute("CREATE TABLE papers (arxiv_id TEXT PRIMARY KEY, title TEXT, abstract TEXT, citation_count INTEGER,"
                   " influential_citation_count INTEGER, s2_tldr TEXT, year INTEGER)")
        for cid, (aid, title, text) in PARENTS.items():
            db.execute("INSERT INTO parent_chunks VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (cid, aid, title, "S", "Sec", PAPERS[aid], text, len(text), "grobid", ""))
        for aid, year in PAPERS.items():
            db.execute("INSERT INTO papers VALUES (?,?,?,?,?,?,?)",
                       (aid, f"Paper {aid}", f"Abstract of {aid}", 10, 1, "", year))
    return layout


@pytest.fixture(autouse=True)
def _reset_tracing():
    tracing.shutdown_tracing()
    yield
    tracing.shutdown_tracing()


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(retriever_mod, "SentenceTransformer", lambda *a, **k: FakeModel())
    monkeypatch.setattr(retriever_mod, "Pinecone", FakePinecone)
    layouts = {n: _build_world(tmp_path / n, n) for n in ("v1", "v2")}
    for n, layout in layouts.items():
        monkeypatch.setitem(config.INDEX_LAYOUTS, n, layout)
    return SimpleNamespace(layouts=layouts, tmp=tmp_path,
                           make=lambda n="v2": retriever_mod.HybridRetriever(layouts[n]))


def _record_spans():
    assert tracing.init_tracing(enabled=True, exporter="none")
    exporter = InMemorySpanExporter()
    assert tracing.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


def _gold(tmp_path, name, questions):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(questions), encoding="utf-8")
    return path


Q20 = [  # the 20-question schema: type / required_hops
    {"id": "Q001", "type": "comparison", "question": "LoRA versus BPE tokenizer", "required_papers": ["A", "C"],
     "required_hops": 2, "gold_answer_hints": [], "difficulty": "medium"},
    {"id": "Q002", "type": "factual", "question": "low rank adaptation", "required_papers": ["A", "Z"],
     "required_hops": 1, "gold_answer_hints": [], "difficulty": "easy"},
]
Q100 = [  # the 100-question schema: question_type / hops
    {"id": "Q001", "question": "byte pair encoding merges", "question_type": "bridge", "difficulty": "hard",
     "required_papers": ["C", "B", "Y"], "reasoning": "r", "hops": 3},
]


@pytest.fixture
def gold_files(monkeypatch, tmp_path):
    files = {"original20": _gold(tmp_path, "g20", Q20), "expanded100": _gold(tmp_path, "g100", Q100)}
    for name, path in files.items():
        monkeypatch.setitem(retrieval_eval.GOLD_SETS, name, path)
    return files


# --- the two gold schemas ----------------------------------------------------------------------

def test_both_real_gold_sets_load_into_one_schema():
    q20, _ = retrieval_eval.load_gold(GOLD_QUESTIONS_FILE)
    q100, _ = retrieval_eval.load_gold(GOLD_QUESTIONS_EXPANDED_FILE)
    assert (len(q20), len(q100)) == (20, 100)
    raw20 = json.loads(GOLD_QUESTIONS_FILE.read_text(encoding="utf-8"))
    raw100 = json.loads(GOLD_QUESTIONS_EXPANDED_FILE.read_text(encoding="utf-8"))
    for q, raw in zip(q20, raw20):
        assert (q["type"], q["hops"], q["required_papers"]) == (raw["type"], raw["required_hops"], raw["required_papers"])
    for q, raw in zip(q100, raw100):
        assert (q["type"], q["hops"], q["required_papers"]) == (raw["question_type"], raw["hops"], raw["required_papers"])
    keys = {"id", "question", "type", "difficulty", "hops", "required_papers"}
    assert all(set(q) == keys for q in q20 + q100)


@pytest.mark.parametrize("change, message", [
    (lambda q: q.pop("required_hops"), "no 'hops' field"),
    (lambda q: q.pop("type"), "no 'type' field"),
    (lambda q: q.update(question_type="other"), "disagree"),
    (lambda q: q.update(required_papers=[]), "non-empty list"),
    (lambda q: q.pop("difficulty"), "no 'difficulty' field"),
    # values, not only keys (review round 1)
    (lambda q: q.update(id=""), "'id' must be non-empty text"),
    (lambda q: q.update(id="   "), "'id' must be non-empty text"),
    (lambda q: q.update(id=None), "'id' must be non-empty text"),
    (lambda q: q.update(required_hops=None), "'hops' must be a whole number"),
    (lambda q: q.update(required_hops=0), "'hops' must be a whole number"),
    (lambda q: q.update(required_hops=True), "'hops' must be a whole number"),
    (lambda q: q.update(required_hops="2"), "'hops' must be a whole number"),
    (lambda q: q.update(type=""), "'type' must be non-empty text"),
    (lambda q: q.update(difficulty=None), "'difficulty' must be non-empty text"),
    (lambda q: q.update(required_papers=["A", " "]), "non-empty list"),
])
def test_a_bad_question_is_refused(change, message):
    q = dict(Q20[0])
    change(q)
    with pytest.raises(retrieval_eval.GoldSetError, match=message):
        retrieval_eval.normalize_question(q, "here")


def test_agreeing_aliases_and_duplicate_ids(tmp_path):
    q = dict(Q20[0], question_type="comparison", hops=2)
    assert retrieval_eval.normalize_question(q, "here")["type"] == "comparison"
    with pytest.raises(retrieval_eval.GoldSetError, match="duplicate"):
        retrieval_eval.load_gold(_gold(tmp_path, "dup", [Q20[0], Q20[0]]))


def test_a_bad_gold_set_stops_the_run_before_the_retriever_connects(gold_files, tmp_path):
    broken = [dict(Q100[0])]
    broken[0].pop("hops")
    gold_files["expanded100"].write_text(json.dumps(broken), encoding="utf-8")
    calls = []
    out = tmp_path / "r.json"
    code = retrieval_eval.main(["--index", "v2", "--out", str(out)], retriever_factory=lambda **k: calls.append(k))
    assert code == 2 and calls == [] and not out.exists()


# --- recall is computed as before ---------------------------------------------------------------

def test_recall_is_the_same_calculation_as_v1(world):
    questions = [retrieval_eval.normalize_question(q, "t") for q in Q20 + [dict(Q100[0], type="bridge", required_hops=3)]]
    result = retrieval_eval.evaluate_retrieval(questions, world.make(), top_k=10)
    # v1's formula: |required ∩ retrieved papers| / |required|, then the mean, rounded to 3
    expected = []
    for q in questions:
        got = {r.arxiv_id for r in world.make().retrieve(q["question"], top_k=10, include_abstracts=True)}
        expected.append(len(set(q["required_papers"]) & got) / len(q["required_papers"]))
    assert [r["recall"] for r in result["results"]] == expected
    assert result["avg_recall"] == round(sum(expected) / len(expected), 3)
    # the fixture: dense finds A and B, BM25 finds C for Q001 (BM25-only, through the fallback)
    assert result["results"][0]["recall"] == 1.0 and result["results"][1]["recall"] == 0.5
    assert result["results"][2]["recall"] == pytest.approx(2 / 3)


# --- the retriever's spans ----------------------------------------------------------------------

def test_retrieve_emits_a_span_per_step_under_one_parent(world):
    exporter = _record_spans()
    r = world.make()
    results = r.retrieve("byte pair encoding merges", top_k=10, include_abstracts=True)
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert set(spans) == set(ALL_SPANS)
    root = spans[retriever_mod.RETRIEVE_SPAN]
    assert all(spans[s].parent.span_id == root.context.span_id for s in STEPS)
    assert root.attributes["retrieval.index"] == "v2" and root.attributes["retrieval.pinecone_index"] == "index-v2"
    assert root.attributes["retrieval.results"] == len(results)
    assert "retrieval.query" not in root.attributes  # content capture is off by default
    dense = spans["retriever.dense_search"].attributes
    assert (dense["retrieval.returned"], dense["retrieval.score.max"], dense["retrieval.score.min"]) == (3, 0.9, 0.7)
    bm25 = spans["retriever.bm25_search"].attributes
    assert bm25["retrieval.returned"] == 1 and bm25["retrieval.score.max"] > 0
    assert spans["retriever.rrf_fusion"].attributes["retrieval.candidates"] == 4
    lookup = spans["retriever.sqlite_lookup"].attributes
    assert lookup["retrieval.bm25_only"] == 1 and lookup["retrieval.skipped_paper_cap"] == 1
    # B's abstract is a ranked hit, so it gets no duplicate supplement (Stage B review, D4)
    assert lookup["retrieval.results"] == len(results) and lookup["retrieval.abstracts_added"] == 2
    assert lookup["retrieval.abstracts_already_ranked"] == 1 and lookup["retrieval.abstract_hits"] == 1


def test_query_text_only_with_content_capture(world, monkeypatch):
    exporter = _record_spans()
    monkeypatch.setattr(retriever_mod, "capture_content", lambda: True)
    world.make().retrieve("low rank adaptation", top_k=5)
    root = next(s for s in exporter.get_finished_spans() if s.name == retriever_mod.RETRIEVE_SPAN)
    assert root.attributes["retrieval.query"] == "low rank adaptation"


def test_tracing_changes_no_result(world):
    def run():
        r = world.make()
        return [[(c.chunk_id, c.text, c.rrf_score, c.retrieval_method) for c in
                 sorted(r.retrieve(q, top_k=k, include_abstracts=a), key=lambda c: c.chunk_id)]
                for q in ("LoRA versus BPE tokenizer", "protein folding") for k in (1, 10) for a in (False, True)]
    off = run()
    _record_spans()
    assert run() == off


def test_score_aggregation_runs_only_while_recording(world, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("trace-only work ran without tracing")
    monkeypatch.setattr(retriever_mod, "_score_attributes", boom)
    assert world.make().retrieve("low rank adaptation", top_k=5)  # tracing off: never called
    _record_spans()
    with pytest.raises(AssertionError, match="trace-only"):
        world.make().retrieve("low rank adaptation", top_k=5)


# --- the eval entry point -----------------------------------------------------------------------

def test_an_enabled_run_reports_every_step_and_what_it_queried(world, gold_files, tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v1")  # the CLI choice wins over the environment
    out = tmp_path / "report.json"
    assert retrieval_eval.main(["--index", "v2", "--trace", "none", "--out", str(out)]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    run = report["run"]
    assert (run["index"], run["pinecone_index"], run["pinecone_vector_count"], run["top_k"]) == ("v2", "index-v2", 8, 10)
    assert run["env"]["PAPERPILOT_INDEX"] == "v1" and run["include_abstracts"] is True
    assert run["db_path"].endswith("db.sqlite") and run["bm25_index"].endswith("bm25_index.pkl")
    assert run["tracing"]["active"] is True and "missing_spans" not in run["tracing"]
    assert set(report["gold_sets"]) == {"original20", "expanded100"}
    for name, entry in report["gold_sets"].items():
        n = len(Q20) if name == "original20" else len(Q100)
        assert entry["total_questions"] == n
        assert entry["sha256"] == retrieval_eval.load_gold(gold_files[name])[1]
        assert {s: entry["step_latency_ms"][s]["n"] for s in ALL_SPANS} == {s: n for s in ALL_SPANS}  # warm-up excluded
    assert report["gold_sets"]["original20"]["avg_recall"] == 0.75


def test_without_tracing_the_report_has_no_step_timings(world, gold_files, tmp_path):
    out = tmp_path / "report.json"
    assert retrieval_eval.main(["--index", "v1", "--gold", "original20", "--out", str(out)]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["run"]["tracing"]["active"] is False
    assert "step_latency_ms" not in report["gold_sets"]["original20"]
    assert report["gold_sets"]["original20"]["latency_ms"]["n"] == 2


def test_a_missing_step_span_fails_the_run(world, gold_files, tmp_path, monkeypatch):
    monkeypatch.setattr(retriever_mod, "STEP_SPANS", (*STEPS, "retriever.never_emitted"))
    out = tmp_path / "report.json"
    assert retrieval_eval.main(["--index", "v2", "--trace", "none", "--out", str(out)]) == 3
    problems = json.loads(out.read_text(encoding="utf-8"))["run"]["tracing"]["span_problems"]
    assert set(problems["original20"]) == {"Q001", "Q002"} and set(problems["expanded100"]) == {"Q001"}
    assert problems["original20"]["Q001"] == ["retriever.never_emitted: 0 spans, 0 under the root"]


def test_a_missing_span_is_not_hidden_by_a_duplicate_elsewhere(world, gold_files, tmp_path, monkeypatch, capsys):
    """Review round 1: Q001 loses its BM25 span, Q002 gets two, so the gold set's total is still right."""
    real = retriever_mod._timed_span
    calls = {"n": 0}

    from contextlib import contextmanager, nullcontext

    @contextmanager
    def skewed(tracer, name):
        if name == "retriever.bm25_search":
            calls["n"] += 1
            if calls["n"] == 2:      # Q001 (call 1 is the warm-up): no span at all
                with nullcontext(SimpleNamespace(is_recording=lambda: False)) as span:
                    yield span
                return
            if calls["n"] == 3:      # Q002: an extra span beside the real one
                with real(tracer, name):
                    pass
        with real(tracer, name) as span:
            yield span

    monkeypatch.setattr(retriever_mod, "_timed_span", skewed)
    out = tmp_path / "report.json"
    assert retrieval_eval.main(["--index", "v2", "--gold", "original20", "--trace", "none", "--out", str(out)]) == 3
    report = json.loads(out.read_text(encoding="utf-8"))
    problems = report["run"]["tracing"]["span_problems"]["original20"]
    assert problems == {"Q001": ["retriever.bm25_search: 0 spans, 0 under the root"],
                        "Q002": ["retriever.bm25_search: 2 spans, 2 under the root"]}
    # neither bad question feeds the latency summary
    assert report["gold_sets"]["original20"]["step_latency_ms"]["retriever.bm25_search"] == {"n": 0}
    err = capsys.readouterr().err
    assert "Q001" in err and "Q002" in err


def test_a_step_span_under_the_wrong_parent_is_a_problem():
    root = {"label": "Q1", "name": "r", "ms": 1.0, "trace_id": 1, "span_id": 10, "parent_id": None}
    good = {"label": "Q1", "name": "s", "ms": 1.0, "trace_id": 1, "span_id": 11, "parent_id": 10}
    durations, problems = retrieval_eval.check_spans([root, good], ["Q1"], "r", ("s",))
    assert problems == {} and durations == {"r": [1.0], "s": [1.0]}
    for bad in (dict(good, parent_id=99), dict(good, trace_id=2)):
        _, problems = retrieval_eval.check_spans([root, bad], ["Q1"], "r", ("s",))
        assert problems == {"Q1": ["s: 1 spans, 0 under the root"]}
    stray = dict(good, label=None)
    _, problems = retrieval_eval.check_spans([root, good, stray], ["Q1"], "r", ("s",))
    assert problems == {"None": ["1 spans outside any question"]}


def test_the_frozen_value_is_shown_only_at_its_own_cutoff(world, gold_files, tmp_path, capsys):
    assert retrieval_eval.main(["--index", "v2", "--top-k", "5", "--out", str(tmp_path / "k5.json")]) == 0
    printed = capsys.readouterr().out
    assert "recall@5" in printed and "0.550" not in printed and "0.738" not in printed
    assert "no frozen v1 value at @5" in printed
    assert retrieval_eval.main(["--index", "v2", "--out", str(tmp_path / "k10.json")]) == 0
    printed = capsys.readouterr().out
    assert "(frozen v1 0.550)" in printed and "(frozen v1 0.738)" in printed


def test_a_report_path_taken_during_the_run_is_never_overwritten(world, gold_files, tmp_path, capsys):
    """Review round 1: the early check passes, then another run creates the file before publishing."""
    out = tmp_path / "report.json"

    def factory(**kw):
        out.write_text("the other run's report", encoding="utf-8")
        return world.make()
    assert retrieval_eval.main(["--index", "v2", "--out", str(out)], retriever_factory=factory) == 4
    assert out.read_text(encoding="utf-8") == "the other run's report"
    kept = [p for p in tmp_path.glob("report.*.json")]
    assert len(kept) == 1 and json.loads(kept[0].read_text(encoding="utf-8"))["run"]["index"] == "v2"
    assert str(kept[0]) in capsys.readouterr().err
    assert not list(tmp_path.glob(".*partial"))


def test_write_text_new_fails_if_the_file_exists(tmp_path):
    from src.fileutils import write_text_new
    path = tmp_path / "r.json"
    write_text_new(path, "first")
    with pytest.raises(FileExistsError):
        write_text_new(path, "second")
    assert path.read_text(encoding="utf-8") == "first"
    assert [p.name for p in tmp_path.iterdir()] == ["r.json"]  # no temporary file left


def test_v1_pointed_elsewhere_is_recorded(world, gold_files, tmp_path, capsys):
    out = tmp_path / "report.json"
    assert retrieval_eval.main(["--index", "v1", "--gold", "original20", "--out", str(out)]) == 0
    # the fake v1 layout names "index-v1", not the frozen "paperpilot"
    assert json.loads(out.read_text(encoding="utf-8"))["run"]["v1_index_is_frozen_paperpilot"] is False
    assert "not the frozen 'paperpilot'" in capsys.readouterr().err


def test_the_index_must_be_chosen_and_reports_are_never_overwritten(world, gold_files, tmp_path):
    with pytest.raises(SystemExit):
        retrieval_eval.parse_args([])
    out = tmp_path / "report.json"
    out.write_text("keep", encoding="utf-8")
    with pytest.raises(SystemExit, match="overwrite"):
        retrieval_eval.main(["--index", "v2", "--out", str(out)])
    assert out.read_text(encoding="utf-8") == "keep"
    with pytest.raises(SystemExit, match="frozen baseline"):
        retrieval_eval.main(["--index", "v2", "--out", str(retrieval_eval.FROZEN_DIR / "new.json")])


def test_default_report_names_are_new_files_in_results():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    a = retrieval_eval.default_output("v2", ["original20", "expanded100"], now)
    b = retrieval_eval.default_output("v2", ["original20", "expanded100"], now)
    assert a.parent == retrieval_eval.RESULTS_DIR and a.name.startswith("retrieval_v2_both_20261217T000000Z_")
    assert a != b  # two runs in the same second get different names


def test_every_span_carries_a_precise_duration_and_the_timer_prefers_it(world):
    assert retrieval_eval.ELAPSED_ATTRIBUTE == retriever_mod.ELAPSED_ATTRIBUTE
    exporter = _record_spans()
    world.make().retrieve("low rank adaptation", top_k=5)
    spans = exporter.get_finished_spans()
    assert {s.name for s in spans} == set(ALL_SPANS)
    assert all(s.attributes[retriever_mod.ELAPSED_ATTRIBUTE] >= 0 for s in spans)
    timer = retrieval_eval.StepTimer(ALL_SPANS)
    for s in spans:
        timer.on_end(s)
    taken = timer.take()
    assert {r["name"]: r["ms"] for r in taken} == {s.name: s.attributes[retriever_mod.ELAPSED_ATTRIBUTE] for s in spans}
