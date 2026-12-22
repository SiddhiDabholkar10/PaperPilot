"""
Tests for Phase 4 Stage A (plan 4.0, and 4.8's graph compile): the LLM client's spans, usage
ledger and response cache; the synthesizer's evidence record; run_agent's evidence and spans;
the agent eval's scoring, dev set and CLI. No network, no GPU, no LLM: the chat model and the
retriever are fakes.
"""
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from eval import agent_eval
from src import tracing
from src.agents import critic, decomposer, graph, llm_client, reformulator, retriever_node, synthesizer, verifier
from src.retrieval.retriever import RetrievedChunk

ROOT = Path(__file__).resolve().parent.parent
REAL_CHAT_MODEL = llm_client._chat_model        # before the fixture replaces it


# ── Fakes ────────────────────────────────────────────────────────────────────

def usage_metadata(model="m", finish="stop", prompt=100, completion=10, reasoning=0, cost=0.0001):
    return {"finish_reason": finish, "model_name": model,
            "token_usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                            "completion_tokens_details": {"reasoning_tokens": reasoning}, "cost": cost}}


class FakeChat:
    """Stands in for ChatOpenAI: answers by node (recognised from the system prompt)."""

    calls = []          # (node, model, settings, messages) for every provider call
    script = {}         # node -> callable(messages, n) -> str content, or raises

    PROMPTS = {
        decomposer.SYSTEM_PROMPT: "decomposer", critic.SYSTEM_PROMPT: "critic",
        reformulator.SYSTEM_PROMPT: "reformulator", synthesizer.SYSTEM_PROMPT: "synthesizer",
        verifier.SYSTEM_PROMPT: "verifier",
    }

    def __init__(self, model, settings):
        self.model, self.settings = model, settings

    def invoke(self, messages):
        node = self.PROMPTS.get(messages[0].content, "other")
        n = sum(1 for c in FakeChat.calls if c[0] == node)
        FakeChat.calls.append((node, self.model, dict(self.settings), messages))
        content = FakeChat.script[node](messages, n)
        return AIMessage(content=content, response_metadata=usage_metadata(self.model))


def default_script():
    return {
        "decomposer": lambda m, n: json.dumps({"sub_questions": ["What is A?", "What is B?"],
                                                "question_type": "comparison"}),
        "critic": lambda m, n: json.dumps({"results": [
            {"sub_question_index": 0, "decision": "sufficient", "reason": "ok", "missing_evidence": []},
            {"sub_question_index": 1, "decision": "sufficient", "reason": "ok", "missing_evidence": []}],
            "overall_decision": "sufficient"}),
        "reformulator": lambda m, n: json.dumps({"reformulated_queries": {"What is B?": "B in detail"},
                                                  "reasoning": "more specific"}),
        "synthesizer": lambda m, n: json.dumps({
            "answer": "A improves speed [2401.00001]. B reduces memory [2401.00002].",
            "citations": ["2401.00001", "2401.00002"]}),
        "verifier": verifier_by_text(),
        "other": lambda m, n: "hello",
    }


def verifier_by_text(verdict=None, covered=None, part=None, relevant=None, covered_relevant=None, part_relevant=None):
    """
    A verifier reply (plan 4.7) for the claims it was sent, read from its message: verdict(sentence,
    arxiv_id, n) per citation (default "supported"), covered(sentence, n) (default True),
    part(sentence, n) the unsupported part (default ""), relevant(sentence, arxiv_id, n) (default
    True; a relevant citation names the whole question as its question_part, an irrelevant one "");
    covered_relevant(sentence, n) and part_relevant(sentence, n) are added only when given (step 2c).
    n counts earlier verifier calls.
    """
    import re

    def script(m, n):
        question = re.search(r"^User's question \(context only\): (.*)$", m[1].content, re.M).group(1)
        sent = re.findall(r"^\[(\d+)\] Sentence: (.*)\n    Citations: (.*)$", m[1].content, re.M)
        claims = []
        for i, sentence, cits in sent:
            ids = [x.strip() for x in cits.split(",") if x.strip()]
            citations = []
            for a in ids:
                rel = relevant(sentence, a, n) if relevant else True
                citations.append({"arxiv_id": a, "verdict": verdict(sentence, a, n) if verdict else "supported",
                                  "reason": "fake", "relevant": rel, "question_part": question if rel else ""})
            entry = {"claim_index": int(i), "citations": citations,
                     "covered": covered(sentence, n) if covered else True,
                     "unsupported_part": part(sentence, n) if part else ""}
            if covered_relevant:
                entry["covered_relevant"] = covered_relevant(sentence, n)
                entry["unsupported_part_relevant"] = part_relevant(sentence, n) if part_relevant else ""
            claims.append(entry)
        return json.dumps({"claims": claims})
    return script


def critic_by_text(decide):
    """
    A critic reply that judges each sub-question it was sent by its text: decide(text, n) gives
    the decision, n counting earlier critic calls. Since plan 4.5 the critic is sent only the
    sub-questions without a carried verdict, indexed from 0, so a fake can't judge by index.
    """
    import re

    def script(m, n):
        sent = re.findall(r"^\[(\d+)\] Sub-question: (.*)$", m[1].content, re.M)
        results = []
        for i, text in sent:
            decision = decide(text, n)
            results.append({"sub_question_index": int(i), "decision": decision, "reason": f"{decision} for {text}",
                            "missing_evidence": [] if decision == "sufficient" else ["memory"]})
        return json.dumps({"results": results})
    return script


def chunk(arxiv_id, n, text, method="hybrid", score=0.5):
    return RetrievedChunk(
        chunk_id=f"{arxiv_id}::p{n}", arxiv_id=arxiv_id, title=f"Title of {arxiv_id} " + "x" * 80,
        section="Results " + "y" * 60, section_heading="Results", year=2024, text=text,
        char_count=len(text), parent_chunk_id=f"{arxiv_id}::p{n}", extraction_method="grobid",
        citation_count=3, influential_citation_count=0, rrf_score=score, retrieval_method=method)


class FakeLayout:
    name = "v2"


class FakeRetriever:
    layout = FakeLayout()
    db_path = "fake.db"

    def __init__(self):
        self.queries = []

    def retrieve(self, query, **kwargs):
        self.queries.append(query)
        if "A" in query:
            return [chunk("2401.00001", 1, "A is fast. " * 120, score=0.9),
                    chunk("2401.00009", 0, "abstract of nine", method="abstract_supplement", score=0.1)]
        return [chunk("2401.00002", 2, "B is small.", score=0.8)]


@pytest.fixture(autouse=True)
def _fakes(monkeypatch):
    tracing.shutdown_tracing()
    FakeChat.calls = []
    FakeChat.script = default_script()
    monkeypatch.setattr(llm_client, "_chat_model", FakeChat)
    for module in (llm_client, synthesizer, reformulator, verifier):
        monkeypatch.setattr(module, "OPENROUTER_API_KEY", "test-key")
    for module in (synthesizer, critic, decomposer, reformulator, verifier):
        monkeypatch.setattr(module.time, "sleep", lambda s: None)
    monkeypatch.setattr(retriever_node, "_retriever_instance", FakeRetriever())
    monkeypatch.setattr(llm_client, "_sleep", lambda seconds: None)     # plan 4.1 backoff: no real waits
    monkeypatch.setattr(llm_client, "_jitter", lambda low, high: 1.0)
    llm_client.set_llm_cache(None)
    yield
    llm_client.set_llm_cache(None)
    tracing.shutdown_tracing()


@pytest.fixture
def spans():
    assert tracing.init_tracing(enabled=True, exporter="none")
    exporter = InMemorySpanExporter()
    tracing.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


def msgs(text="hi", system="sys"):
    return [SystemMessage(content=system), HumanMessage(content=text)]


# ── LLM client: cache, ledger, spans ─────────────────────────────────────────

def test_cache_is_off_by_default_and_every_call_is_paid():
    llm = llm_client.get_llm("verifier", temperature=0.0, max_tokens=100)
    with llm_client.track_usage() as calls:
        llm.invoke(msgs())
        llm.invoke(msgs())
    assert len(FakeChat.calls) == 2
    assert [c["cache"] for c in calls] == ["off", "off"]
    assert [c["attempt"] for c in calls] == [1, 2]
    assert calls[0]["cost"] == 0.0001 and calls[0]["finish_reason"] == "stop"


def test_same_request_hits_the_cache_and_is_labelled(tmp_path):
    llm_client.set_llm_cache(tmp_path / "c.sqlite")
    with llm_client.track_usage() as calls:
        first = llm_client.get_llm("verifier", temperature=0.0, max_tokens=100).invoke(msgs())
        second = llm_client.get_llm("verifier", temperature=0.0, max_tokens=100).invoke(msgs())
    assert len(FakeChat.calls) == 1
    assert [c["cache"] for c in calls] == ["miss", "hit"]
    assert second.content == first.content
    assert second.response_metadata["finish_reason"] == "stop"
    assert calls[1]["cost"] == 0.0 and calls[1]["cost_saved"] == 0.0001
    assert calls[1]["prompt_tokens"] == 100           # the original usage, labelled as a hit
    summary = agent_eval.summarize_calls(calls)
    assert summary["provider_calls"] == 1 and summary["cache_hits"] == 1
    assert summary["cost_usd"] == 0.0001 and summary["cost_saved_usd"] == 0.0001


@pytest.mark.parametrize("change", [
    "model", "max_tokens", "temperature", "reasoning", "message_text", "message_role", "system_prompt",
])
def test_any_change_to_the_request_misses_the_cache(tmp_path, monkeypatch, change):
    llm_client.set_llm_cache(tmp_path / "c.sqlite")
    base = dict(node="synthesizer", temperature=0.1, max_tokens=800, extra_body={"reasoning": {"enabled": True}})
    llm_client.get_llm(**base).invoke(msgs())
    kwargs, messages = dict(base), msgs()
    if change == "model":
        monkeypatch.setitem(llm_client.MODELS, "synthesizer", "other/model")
    elif change == "max_tokens":
        kwargs["max_tokens"] = 4000
    elif change == "temperature":
        kwargs["temperature"] = 0.0
    elif change == "reasoning":
        kwargs["extra_body"] = {"reasoning": {"enabled": False}}
    elif change == "message_text":
        messages = msgs(text="hi!")
    elif change == "message_role":
        messages = [SystemMessage(content="sys"), AIMessage(content="hi")]
    elif change == "system_prompt":
        messages = msgs(system="sys2")
    with llm_client.track_usage() as calls:
        llm_client.get_llm(**kwargs).invoke(messages)
    assert calls[0]["cache"] == "miss"
    assert len(FakeChat.calls) == 2


def test_the_key_describes_the_request_actually_sent():
    llm = llm_client.get_llm("synthesizer", temperature=0.1, max_tokens=800, extra_body={"reasoning": {"max_tokens": 64}})
    llm.invoke(msgs())
    node, model, settings, _ = FakeChat.calls[0]
    request = llm.request(msgs())
    assert request["model"] == model == llm_client.MODELS["synthesizer"]
    assert request["settings"] == settings == {"temperature": 0.1, "max_tokens": 800,
                                                "extra_body": {"reasoning": {"max_tokens": 64}}}


def test_provider_errors_are_not_cached(tmp_path, spans):
    llm_client.set_llm_cache(tmp_path / "c.sqlite")
    FakeChat.script["other"] = lambda m, n: (_ for _ in ()).throw(RuntimeError("Error code: 429 rate-limited"))
    with llm_client.track_usage() as calls:
        with pytest.raises(llm_client.LLMUnavailable):      # no HTTP status: not retried (4.1)
            llm_client.get_llm("verifier").invoke(msgs())
    assert len(llm_client.get_llm_cache()) == 0
    assert "429" in calls[0]["error"] and calls[0]["cache"] == "miss"
    (span,) = spans.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert any(e.name == "exception" for e in span.events)
    FakeChat.script["other"] = lambda m, n: "fine now"       # the next identical call goes to the provider
    with llm_client.track_usage() as calls:
        assert llm_client.get_llm("verifier").invoke(msgs()).content == "fine now"
    assert calls[0]["cache"] == "miss" and len(llm_client.get_llm_cache()) == 1


def test_truncated_responses_are_cached_as_received(tmp_path):
    """A completed response is cached as it came, finish_reason included, so a replay is faithful."""
    llm_client.set_llm_cache(tmp_path / "c.sqlite")

    class Cut(FakeChat):
        def invoke(self, messages):
            FakeChat.calls.append(("other", self.model, self.settings, messages))
            return AIMessage(content="", response_metadata=usage_metadata(finish="length", reasoning=790, completion=800))

    llm_client._chat_model = Cut
    llm_client.get_llm("synthesizer").invoke(msgs())
    with llm_client.track_usage() as calls:
        again = llm_client.get_llm("synthesizer").invoke(msgs())
    assert again.content == "" and calls[0]["cache"] == "hit"
    assert calls[0]["finish_reason"] == "length" and calls[0]["reasoning_tokens"] == 790


def test_llm_span_records_usage_and_content_only_when_opted_in(spans, monkeypatch):
    llm_client.get_llm("critic", temperature=0.0, max_tokens=1024).invoke(msgs("secret prompt"))
    (span,) = spans.get_finished_spans()
    a = span.attributes
    assert span.name == "llm.call"
    assert a["llm.node"] == "critic" and a["llm.model"] == llm_client.MODELS["critic"]
    assert a["llm.request.max_tokens"] == 1024 and a["llm.attempt"] == 1 and a["llm.cache"] == "off"
    assert a["llm.finish_reason"] == "stop" and a["llm.cost_usd"] == 0.0001
    assert a["llm.usage.prompt_tokens"] == 100 and a["llm.usage.reasoning_tokens"] == 0
    assert "llm.prompt" not in a and "llm.answer" not in a
    monkeypatch.setattr(llm_client, "capture_content", lambda: True)
    llm_client.get_llm("critic").invoke(msgs("secret prompt"))
    a = spans.get_finished_spans()[-1].attributes
    assert "secret prompt" in a["llm.prompt"] and a["llm.answer"] == "hello"


def test_get_llm_needs_a_key(monkeypatch):
    monkeypatch.setattr(llm_client, "OPENROUTER_API_KEY", None)
    with pytest.raises(ValueError):
        llm_client.get_llm("critic")


# ── Synthesizer evidence ─────────────────────────────────────────────────────

def old_format_chunks_for_synthesis(sub_questions, retrieved_chunks, critic_results, max_chunks=6, max_chars=800):
    """The pre-4.0 implementation, verbatim, as the reference for the prompt text."""
    lines = []
    total_chunks_sent = 0
    MAX_TOTAL_CHUNKS = 20
    for sq in sub_questions:
        if total_chunks_sent >= MAX_TOTAL_CHUNKS:
            break
        result = critic_results.get(sq, {})
        decision = result.get("decision", "unknown")
        status = "SUFFICIENT" if decision == "sufficient" else "INSUFFICIENT"
        lines.append(f"\n--- Sub-question [{status}]: {sq} ---")
        chunks = retrieved_chunks.get(sq, [])
        hybrid = [c for c in chunks if c.retrieval_method == "hybrid"]
        if not hybrid:
            lines.append("No chunks retrieved for this sub-question.")
            continue
        for i, chunk in enumerate(hybrid[:max_chunks]):
            if total_chunks_sent >= MAX_TOTAL_CHUNKS:
                break
            text = chunk.text[:max_chars].strip()
            if len(chunk.text) > max_chars:
                text += "..."
            lines.append(
                f"\n[{chunk.arxiv_id}] {chunk.title[:70]} ({chunk.year})"
                f"\nSection: {chunk.section[:50]}"
                f"\nText: {text}"
            )
            total_chunks_sent += 1
    return "\n".join(lines)


def evidence_world():
    sqs = [f"sub-question {i}" for i in range(5)]
    retrieved = {
        sqs[0]: [chunk(f"2401.000{j:02d}", j, ("word " * (40 * j)) + "  ") for j in range(1, 9)],
        sqs[1]: [chunk("2402.00001", 1, "short"), chunk("2402.00002", 0, "abs", method="abstract_supplement")],
        sqs[2]: [chunk("2403.00001", 0, "only abstract", method="abstract_supplement")],
        sqs[3]: [chunk(f"2404.000{j:02d}", j, "x" * 801) for j in range(1, 9)],
        sqs[4]: [chunk(f"2405.000{j:02d}", j, "y" * 799) for j in range(1, 9)],
    }
    critic_results = {sqs[0]: {"decision": "sufficient"}, sqs[1]: {"decision": "insufficient"}}
    return sqs, retrieved, critic_results


def test_prompt_text_is_unchanged_by_the_evidence_record():
    sqs, retrieved, critic_results = evidence_world()
    assert synthesizer._format_chunks_for_synthesis(sqs, retrieved, critic_results) == \
        old_format_chunks_for_synthesis(sqs, retrieved, critic_results)


def test_evidence_record_matches_the_selection_rules():
    sqs, retrieved, critic_results = evidence_world()
    groups = synthesizer._select_synthesis_evidence(sqs, retrieved, critic_results)
    assert [g["sub_question"] for g in groups] == sqs[:5]
    assert [len(g["chunks"]) for g in groups] == [6, 1, 0, 6, 6]      # 6 per sub-question...
    assert sum(len(g["chunks"]) for g in groups) <= 20
    sqs6 = sqs + ["sub-question 5"]
    retrieved[sqs6[5]] = [chunk("2406.00001", 1, "late")]
    groups = synthesizer._select_synthesis_evidence(sqs6, retrieved, critic_results)
    assert [len(g["chunks"]) for g in groups] == [6, 1, 0, 6, 6, 1]   # ...20 in all
    assert all(c["chunk_id"] != "2402.00002::p0" for g in groups for c in g["chunks"])   # no abstracts
    cut = groups[3]["chunks"][0]
    assert cut["truncated"] and cut["text"] == "x" * 800 + "..."
    assert not groups[4]["chunks"][0]["truncated"]


def run_synth_state(retrieved=None):
    sqs, world, critic_results = evidence_world()
    return {"original_query": "q", "max_iterations": 2, "current_iteration": 0, "reasoning_trace": [],
            "sub_questions": sqs, "retrieved_chunks": world if retrieved is None else retrieved,
            "critic_results": critic_results}


def test_synthesizer_records_exactly_the_excerpts_it_sent():
    state = synthesizer.run_synthesizer(run_synth_state())
    (call,) = [c for c in FakeChat.calls if c[0] == "synthesizer"]
    prompt = call[3][1].content
    assert state["synthesis_status"] == "ok" and state["synthesis_error"] == ""
    for group in state["synthesis_evidence"]:
        assert f"--- Sub-question [{group['status']}]: {group['sub_question']} ---" in prompt
        for c in group["chunks"]:
            assert f"[{c['arxiv_id']}] {c['title']} ({c['year']})\nSection: {c['section']}\nText: {c['text']}" in prompt
    assert prompt.endswith(synthesizer._render_synthesis_evidence(state["synthesis_evidence"]))


def test_failed_synthesis_is_flagged_and_keeps_its_evidence():
    FakeChat.script["synthesizer"] = lambda m, n: ""            # an empty answer, as in Experiment 2
    state = synthesizer.run_synthesizer(run_synth_state())
    assert state["draft_answer"].startswith("Unable to synthesize")
    assert state["synthesis_status"] == "failed"
    assert "empty" in state["synthesis_error"] or "JSON" in state["synthesis_error"]
    assert sum(len(g["chunks"]) for g in state["synthesis_evidence"]) == 19


def test_no_evidence_makes_no_call():
    state = synthesizer.run_synthesizer(run_synth_state(retrieved={}))
    assert state["synthesis_status"] == "no_evidence" and state["synthesis_evidence"] == []
    assert not FakeChat.calls


# ── run_agent: evidence, spans, compile once ─────────────────────────────────

def test_run_agent_returns_its_evidence():
    result = graph.run_agent("Compare A and B", run_id="run123")
    assert result["synthesis_status"] == "ok" and result["verification_status"] == "passed"
    assert sorted(result["citations"]) == ["2401.00001", "2401.00002"]
    retrieved = result["evidence"]["retrieved"]
    assert set(retrieved) == {"What is A?", "What is B?"}
    assert retrieved["What is A?"][0]["text"].startswith("A is fast.")      # texts included
    assert retrieved["What is A?"][1]["retrieval_method"] == "abstract_supplement"
    synth = result["evidence"]["synthesizer"]
    assert [g["sub_question"] for g in synth] == ["What is A?", "What is B?"]
    assert [c["chunk_id"] for g in synth for c in g["chunks"]] == ["2401.00001::p1", "2401.00002::p2"]
    assert synth[0]["chunks"][0]["truncated"]                               # 1,320 chars cut to 800
    assert result["run_id"] == "run123"


def _children(spans_, parent):
    return [s for s in spans_ if s.parent is not None and s.parent.span_id == parent.context.span_id]


def test_spans_one_per_node_with_llm_calls_under_their_node(spans):
    with llm_client.track_usage() as calls:
        graph.run_agent("Compare A and B", run_id="run123")
    finished = spans.get_finished_spans()
    (root,) = [s for s in finished if s.name == "agent.run"]
    assert root.attributes["paperpilot.run_id"] == "run123"
    assert root.attributes["agent.synthesis_status"] == "ok"
    nodes = _children(finished, root)
    # finish order (the exporter's), not start_time: Windows clocks tick every 15.6 ms
    assert [s.name for s in nodes] == [
        "agent.decomposer", "agent.retriever", "agent.critic", "agent.synthesizer", "agent.verifier"]
    llm_spans = [s for s in finished if s.name == "llm.call"]
    assert len(llm_spans) == len(calls) == 4
    for s in llm_spans:
        (parent,) = [n for n in nodes if n.context.span_id == s.parent.span_id]
        assert parent.name == f"agent.{s.attributes['llm.node']}"
    assert {s.context.trace_id for s in finished} == {root.context.trace_id}
    assert agent_eval.check_question_spans(finished, len(calls)) == []
    assert "agent.query" not in root.attributes


def test_spans_follow_the_reformulation_loop(spans):
    FakeChat.script["critic"] = critic_by_text(
        lambda text, n: "insufficient" if text == "What is B?" and n == 0 else "sufficient")
    with llm_client.track_usage() as calls:
        result = graph.run_agent("Compare A and B")
    assert result["iterations_used"] == 1
    finished = spans.get_finished_spans()
    names = [s.name for s in finished if s.name.startswith("agent.") and s.name != "agent.run"]
    assert names == ["agent.decomposer", "agent.retriever", "agent.critic", "agent.reformulator",
                         "agent.retriever", "agent.critic", "agent.synthesizer", "agent.verifier"]
    assert agent_eval.check_question_spans(finished, len(calls)) == []
    assert [c["node"] for c in calls] == ["decomposer", "critic", "reformulator", "critic", "synthesizer", "verifier"]


def test_check_question_spans_catches_a_missing_llm_span(spans):
    with llm_client.track_usage() as calls:
        graph.run_agent("Compare A and B")
    finished = [s for s in spans.get_finished_spans() if not (s.name == "llm.call" and s.attributes["llm.node"] == "critic")]
    assert agent_eval.check_question_spans(finished, len(calls)) == ["3 llm.call spans but 4 ledger calls"]


def test_graph_is_compiled_once(monkeypatch):
    builds = []
    real = graph.build_graph
    monkeypatch.setattr(graph, "_compiled", None)
    monkeypatch.setattr(graph, "build_graph", lambda: builds.append(1) or real())
    graph.run_agent("Compare A and B")
    graph.run_agent("Compare A and B")
    assert builds == [1]


def test_graph_failure_is_an_agent_error(monkeypatch):
    def boom(state):
        raise RuntimeError("retriever down")
    monkeypatch.setattr(graph, "_compiled", None)
    monkeypatch.setitem(graph.NODES, "retriever", boom)
    result = graph.run_agent("Compare A and B")
    assert result["synthesis_status"] == "not_run" and "retriever down" in result["error"]
    assert agent_eval.classify(result) == "agent_error"
    monkeypatch.setattr(graph, "_compiled", None)


# ── Agent eval: scoring ──────────────────────────────────────────────────────

def test_rescore_reproduces_the_frozen_v1_figures():
    s = agent_eval.rescore(agent_eval.FROZEN_AGENT_RESULTS)["summary"]
    assert s["questions"] == 100
    assert s["outcomes"] == {"answered": 77, "withdrawn": 0, "synthesis_failed": 23, "no_evidence": 0, "agent_error": 0}
    assert round(s["citation_precision_citing"], 3) == 0.253 and s["citing_answers"] == 77
    assert round(s["citation_precision_all"], 3) == 0.195
    assert round(s["citation_recall_all"], 3) == 0.627
    # failures stay in the averages: without them recall would read 0.814
    assert round(s["citation_recall_answered"], 3) == 0.814
    # verdicts are kept apart from outcomes: the verifier called all 23 failures "needs_revision"
    assert s["verification_unanswered"] == {"needs_revision": 23}
    assert s["verification_answered"] == {"needs_revision": 49, "passed": 28}


# ── Plan 4.2: the inline-only citation rule ──────────────────────────────────

B1_REPORT = ROOT / "eval/results/agent_v2_dev10_20261220T182310Z_95c0de.json"


@pytest.mark.parametrize("answer, ids", [
    ("A [2404.10636] and B [1409.0473].", ["1409.0473", "2404.10636"]),
    ("Both [2404.10636, 2305.03210] agree.", ["2305.03210", "2404.10636"]),          # grouped
    ("Listed [2404.10636; 2305.03210 ] twice [2404.10636].", ["2305.03210", "2404.10636"]),
    ("Versioned [2404.10636v2].", ["2404.10636"]),
    ("Numeric [7] and [1, 2] don't count.", []),
    ("Bare 2404.10636 outside brackets doesn't count.", []),
    ("", []),
])
def test_inline_citations_reads_single_and_grouped_brackets(answer, ids):
    assert agent_eval.inline_citations(answer) == ids


def test_inline_rule_credits_only_ids_in_the_answer_text():
    answer = "X [a] is shown by [2404.10636, 2305.03210]."
    listed = ["2305.03210", "2404.10636", "1409.0473"]                  # 1409.0473 never in the text
    assert agent_eval.credited_citations("answered", listed, answer) == sorted(listed)   # listed, the default
    assert agent_eval.credited_citations("answered", listed, answer, "inline") == ["2305.03210", "2404.10636"]
    assert agent_eval.credited_citations("synthesis_failed", listed, answer, "inline") == []
    with pytest.raises(ValueError):
        agent_eval.credited_citations("answered", listed, answer, "sometimes")


def test_rescore_of_an_agent_report_with_the_inline_rule(tmp_path):
    def q(qid, answer, returned, gold, status="ok", degraded=()):
        return {"id": qid, "type": "bridge", "synthesis_status": status, "answer": answer,
                "verification_status": "passed" if not degraded else "needs_revision",
                "returned_citations": returned, "cited_papers": returned if status == "ok" else [],
                "gold_papers": gold, "degraded": list(degraded)}
    verifier_fallback = {"node": "verifier", "kind": "fallback",
                         "reason": "draft passed through unverified (needs_revision): LLMUnavailable"}
    report = {"kind": "agent_eval", "questions": [
        q("Q1", "Shown [1111.11111, 2222.22222].", ["1111.11111", "2222.22222", "3333.33333"], ["1111.11111"]),
        q("Q2", "Unable to synthesize", ["4444.44444"], ["4444.44444"], status="failed"),
        q("Q3", "Shown [5555.55555].", ["5555.55555"], ["5555.55555"], degraded=[verifier_fallback]),
    ]}
    path = tmp_path / "r.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    listed = agent_eval.rescore(path)["summary"]
    inline = agent_eval.rescore(path, "inline")
    s = inline["summary"]
    assert listed["citation_precision_citing"] == round((1 / 3 + 1) / 2, 4)
    assert s["citation_rule"] == "inline" and s["citation_precision_citing"] == 0.75   # 3333 dropped
    assert s["citation_recall_all"] == round(2 / 3, 4)           # the failure stays in the denominator
    assert s["listed_not_inline"] == 1 and s["inline_not_listed"] == 0
    assert inline["questions"][0]["listed_not_inline"] == ["3333.33333"]
    assert inline["questions"][1]["cited_papers"] == []           # a failure earns no credit either way
    # an answered question's verifier fallback survives the re-score (review of 4.2 part 1)
    for summary in (listed, s):
        assert summary["degraded_runs"] == 1 and summary["degraded_by_node"] == {"verifier/fallback": 1}
    assert inline["questions"][2]["outcome"] == "answered"
    assert inline["questions"][2]["degraded"] == [verifier_fallback]


def test_rescore_listed_reproduces_a_real_reports_citation_figures():
    report = json.loads(B1_REPORT.read_text(encoding="utf-8"))["summary"]
    s = agent_eval.rescore(B1_REPORT)["summary"]
    for key in ("questions", "citation_recall_all", "citation_precision_all",
                "citation_precision_citing", "citing_answers", "papers_cited_per_citing_answer"):
        assert s[key] == report[key], key
    # plan 4.7 added the "withdrawn" outcome; that report predates it (and had none)
    assert s["outcomes"].pop("withdrawn") == 0 and s["outcomes"] == report["outcomes"]


def test_citation_rule_needs_rescore(capsys):
    with pytest.raises(SystemExit):
        agent_eval.main(["--index", "v2", "--citation-rule", "inline"])


def record(outcome, cited, gold, verification="passed"):
    r = {"id": "Q", "type": "bridge", "outcome": outcome, "verification_status": verification,
         "cited_papers": cited, "gold_papers": gold}
    r.update(agent_eval.score_citations(cited, gold))
    return r


def test_failures_count_as_zero_in_every_all_question_average():
    s = agent_eval.summarize([record("answered", ["a", "x"], ["a"]),
                              record("synthesis_failed", [], ["b"], verification="needs_revision")])
    assert s["citation_recall_all"] == 0.5 and s["citation_precision_all"] == 0.25
    assert s["citation_precision_citing"] == 0.5 and s["citing_answers"] == 1
    assert s["verification_answered"] == {"passed": 1}
    assert s["verification_unanswered"] == {"needs_revision": 1}


@pytest.mark.parametrize("result, outcome", [
    ({"synthesis_status": "ok", "answer": "x"}, "answered"),
    ({"synthesis_status": "failed", "answer": "Unable to synthesize a complete answer"}, "synthesis_failed"),
    ({"synthesis_status": "no_evidence"}, "no_evidence"),
    ({"synthesis_status": "not_run", "error": "boom"}, "agent_error"),
    ({"answer": "Unable to synthesize a complete answer for: q"}, "synthesis_failed"),     # v1 files
    ({"answer": "Agent execution failed: x"}, "agent_error"),
    ({"verification_status": "error"}, "agent_error"),
    ({"answer": "A does B [1234.5678]."}, "answered"),
])
def test_classify(result, outcome):
    assert agent_eval.classify(result) == outcome


def test_both_gold_schemas_load():
    """The old eval read question_type/hops; the original 20 use type/required_hops."""
    for name in ("original20", "reviewed20", "expanded100"):
        questions, meta = agent_eval.load_questions(name)
        assert all(q["type"] and q["hops"] >= 1 for q in questions)


# ── Dev set ──────────────────────────────────────────────────────────────────

def test_dev_set_file_follows_its_rule():
    spec = json.loads(agent_eval.DEV_SET_FILE.read_text(encoding="utf-8"))
    gold, sha = agent_eval.load_gold(agent_eval.GOLD_SETS["expanded100"])
    v1 = json.loads(agent_eval.FROZEN_AGENT_RESULTS.read_text(encoding="utf-8"))
    assert spec["source_sha256"] == sha and spec["seed"] == agent_eval.DEV_SET_SEED
    assert spec["ids"] == agent_eval.build_dev_set(gold, v1)
    questions, _ = agent_eval.load_dev_set()
    assert len(questions) == 10 and {"Q059", "Q067"} <= {q["id"] for q in questions}
    types = [q["type"] for q in questions]
    assert all(types.count(t) == 2 for t in set(types)) and len(set(types)) == 5
    failed = {r["id"] for r in v1 if agent_eval.v1_synthesis_failed(r)}
    assert sum(q["id"] in failed for q in questions) == 5


def test_dev_set_refuses_a_changed_source(tmp_path):
    spec = json.loads(agent_eval.DEV_SET_FILE.read_text(encoding="utf-8"))
    spec["source_sha256"] = "0" * 64
    path = tmp_path / "dev.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    with pytest.raises(agent_eval.GoldSetError):
        agent_eval.load_dev_set(path)


# ── Agent eval: CLI ──────────────────────────────────────────────────────────

def hooks(**extra):
    return {"db_path": "fake.db", "corpus_ids": {"2401.00001", "2401.00002"},
            "describe_run": lambda: {"index": "v2"}, **extra}


def test_dry_run_calls_nothing(capsys, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    def never(*a, **k):
        raise AssertionError("no agent run without --paid")
    assert agent_eval.main(["--index", "v2", "--gold", "dev10"], hooks=hooks(run_agent=never)) == 5
    assert "Dry run" in capsys.readouterr().out
    assert not FakeChat.calls


def test_paid_run_writes_a_report_with_evidence_and_checked_spans(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    out = tmp_path / "report.json"
    cache = tmp_path / "cache.sqlite"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "2", "--paid", "--pause", "0",
            "--trace", "none", "--llm-cache", str(cache), "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["gold"]["ids"] == ["Q059", "Q054"] and report["span_problems"] == {}
    q = report["questions"][0]
    assert q["outcome"] == "answered" and q["synthesis_status"] == "ok"
    assert q["evidence"]["synthesizer"][0]["chunks"][0]["text"].endswith("...")
    assert "text" not in q["evidence"]["retrieved"]["What is A?"][0]       # IDs only in the report
    assert q["llm"]["calls"] == 4 and q["llm"]["cache_hits"] == 0
    assert q["llm"]["finish_reasons"]["synthesizer"] == {"stop": 1}
    # The second question's decomposer, synthesizer and verifier prompts contain its own text (the
    # verifier's holds the user's question since plan 4.7), so they miss; its critic prompt equals
    # the first question's, so the cache answers it.
    q2 = report["questions"][1]
    assert [(c["node"], c["cache"]) for c in q2["llm_calls"]] == [
        ("decomposer", "miss"), ("critic", "hit"), ("synthesizer", "miss"), ("verifier", "miss")]
    assert q2["llm"]["cache_hits"] == 1 and q2["llm"]["provider_calls"] == 3
    assert q2["llm"]["cost_usd"] == 0.0003 and q2["llm"]["cost_saved_usd"] == 0.0001
    assert report["summary"]["llm"]["cache_hits"] == 1 and report["summary"]["llm"]["provider_calls"] == 7
    assert report["run"]["llm_cache"]["entries_at_start"] == 0
    assert not out.with_name(out.name + ".partial.jsonl").exists()


def test_a_synthesis_failure_is_an_outcome_not_a_verdict(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    FakeChat.script["synthesizer"] = lambda m, n: ""
    out = tmp_path / "report.json"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "1", "--paid", "--pause", "0", "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 0
    s = json.loads(out.read_text(encoding="utf-8"))["summary"]
    assert s["outcomes"]["synthesis_failed"] == 1 and s["citation_recall_all"] == 0.0
    assert s["verification_answered"] == {}


def test_reports_are_refused_in_the_frozen_folder(monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    with pytest.raises(SystemExit):
        agent_eval.main(["--index", "v2", "--out", str(agent_eval.FROZEN_DIR / "x.json")], hooks=hooks())


# ── Review of Stage A ────────────────────────────────────────────────────────

def test_write_only_cache_stores_but_never_answers(tmp_path):
    path = tmp_path / "c.sqlite"
    llm_client.set_llm_cache(path, write_only=True)
    with llm_client.track_usage() as calls:
        llm_client.get_llm("verifier").invoke(msgs())
        llm_client.get_llm("verifier").invoke(msgs())          # identical request: still paid
    assert [c["cache"] for c in calls] == ["write", "write"] and len(FakeChat.calls) == 2
    assert agent_eval.summarize_calls(calls)["cache_hits"] == 0
    assert len(llm_client.get_llm_cache()) == 1
    llm_client.set_llm_cache(path)                               # a later development run reads it
    with llm_client.track_usage() as calls:
        llm_client.get_llm("verifier").invoke(msgs())
    assert calls[0]["cache"] == "hit" and len(FakeChat.calls) == 2


def test_measuring_run_has_zero_cache_hits_and_fills_the_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    cache = tmp_path / "cache.sqlite"
    run1 = tmp_path / "run1.json"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "2", "--paid", "--pause", "0"]
    assert agent_eval.main(argv + ["--llm-cache-write", str(cache), "--out", str(run1)], hooks=hooks()) == 0
    report = json.loads(run1.read_text(encoding="utf-8"))
    assert report["run"]["llm_cache"]["mode"] == "write-only"
    assert report["summary"]["llm"]["cache_hits"] == 0 and report["summary"]["llm"]["provider_calls"] == 8
    assert all(c["cache"] == "write" for q in report["questions"] for c in q["llm_calls"])
    assert report["run"]["llm_sdk_max_retries"] == 0          # plan 4.1: the client retries, visibly
    run2 = tmp_path / "run2.json"                                 # Run 2: cache off
    assert agent_eval.main(argv + ["--out", str(run2)], hooks=hooks()) == 0
    report2 = json.loads(run2.read_text(encoding="utf-8"))
    assert report2["run"]["llm_cache"] is None and report2["summary"]["llm"]["cache_hits"] == 0
    assert all(c["cache"] == "off" for q in report2["questions"] for c in q["llm_calls"])
    later = tmp_path / "later.json"                               # a development run reuses Run 1's replies
    assert agent_eval.main(argv + ["--llm-cache", str(cache), "--out", str(later)], hooks=hooks()) == 0
    assert json.loads(later.read_text(encoding="utf-8"))["summary"]["llm"]["cache_hits"] == 8


def test_cache_options_are_exclusive(capsys):
    with pytest.raises(SystemExit):
        agent_eval.parse_args(["--index", "v2", "--llm-cache", "a", "--llm-cache-write", "b"])


def blank_after_cleanup(m, n):
    # non-empty before cleanup; "[7]" is stripped and 2499.99999 isn't a retrieved paper
    return json.dumps({"answer": "[7] [12, 13] [2499.99999]", "citations": ["2401.00001"]})


def test_an_answer_emptied_by_cleanup_is_a_failed_synthesis():
    FakeChat.script["synthesizer"] = blank_after_cleanup
    state = synthesizer.run_synthesizer(run_synth_state())
    # Since 4.3 an emptied answer gets the one bigger-budget retry, then the fallback answer
    assert state["draft_answer"].startswith("Unable to synthesize") and state["citations"] == []
    assert state["synthesis_status"] == "failed"
    assert state["synthesis_error"] == "ValueError: answer empty after citation cleanup"
    calls = [c for c in FakeChat.calls if c[0] == "synthesizer"]
    assert [c[2]["max_tokens"] for c in calls] == [4000, 8000]


def test_a_blank_answer_earns_no_citation_credit(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    FakeChat.script["synthesizer"] = blank_after_cleanup
    out = tmp_path / "report.json"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "1", "--paid", "--pause", "0", "--out", str(out)]
    gold_hit = hooks(corpus_ids={"2401.00001"})
    monkeypatch.setattr(agent_eval, "load_questions", lambda name: (
        [{"id": "Q1", "question": "q", "type": "bridge", "difficulty": "hard", "hops": 2,
          "required_papers": ["2401.00001"]}], {"name": name, "ids": ["Q1"]}))
    assert agent_eval.main(argv, hooks=gold_hit) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    q = report["questions"][0]
    assert q["outcome"] == "synthesis_failed" and q["returned_citations"] == []     # 4.3: the fallback cites nothing
    assert q["cited_papers"] == [] and q["citation_recall"] == 0.0 and q["citation_precision"] is None
    assert report["summary"]["citation_recall_all"] == 0.0 and report["summary"]["citing_answers"] == 0


@pytest.mark.parametrize("result", [
    {"synthesis_status": "ok", "answer": "   ", "citations": ["2401.00001"]},   # status says ok
    {"answer": "", "citations": ["2401.00001"]},                                # a file without status
])
def test_blank_answers_are_failures_whatever_the_status(result):
    assert agent_eval.classify(result) == "synthesis_failed"
    assert agent_eval.credited_citations("synthesis_failed", result["citations"]) == []


def test_errors_are_labelled_as_surfaced():
    calls = [{"node": "critic", "cache": "off", "error": "RateLimitError: Error code: 429"},
             {"node": "critic", "cache": "off", "error": "APIConnectionError: boom"},
             {"node": "critic", "cache": "off", "finish_reason": "stop", "cost": 0.001}]
    s = agent_eval.summarize_calls(calls)
    assert s["surfaced_errors"] == 2 and s["surfaced_429"] == 1 and "errors" not in s


def test_cache_use_is_reported_per_node(tmp_path, monkeypatch):
    """Review of the Stage A sign-off: show which calls were replayed, node by node."""
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    cache = tmp_path / "cache.sqlite"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "1", "--paid", "--pause", "0"]
    assert agent_eval.main(argv + ["--llm-cache-write", str(cache), "--out", str(tmp_path / "a.json")], hooks=hooks()) == 0
    # a changed synthesizer answer: the synthesizer's own prompt is unchanged (a hit), but the
    # verifier downstream sees a new answer, so it misses although its code didn't change
    FakeChat.script["synthesizer"] = lambda m, n: "unused"
    real = llm_client.TracedLLM.invoke
    def invoke(self, messages):
        response = real(self, messages)
        if self.node == "synthesizer":
            response = AIMessage(content=json.dumps({"answer": "A is quick [2401.00001].", "citations": ["2401.00001"]}),
                                 response_metadata=response.response_metadata)
        return response
    monkeypatch.setattr(llm_client.TracedLLM, "invoke", invoke)
    out = tmp_path / "b.json"
    assert agent_eval.main(argv + ["--llm-cache", str(cache), "--out", str(out)], hooks=hooks()) == 0
    by_node = json.loads(out.read_text(encoding="utf-8"))["summary"]["llm"]["cache_by_node"]
    assert by_node == {"critic": {"hit": 1}, "decomposer": {"hit": 1}, "synthesizer": {"hit": 1},
                       "verifier": {"miss": 1}}


def test_retriever_defaults_are_labelled_unused(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    out = tmp_path / "r.json"
    h = hooks(describe_run=lambda: {"index": "v2", "top_k": 10, "top_k_dense": 15, "top_k_bm25": 10})
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "1", "--paid", "--pause", "0", "--out", str(out)]
    assert agent_eval.main(argv, hooks=h) == 0
    run = json.loads(out.read_text(encoding="utf-8"))["run"]
    assert "top_k_dense" not in run
    assert run["retriever_call_defaults_not_used_by_agent"] == {"top_k": 10, "top_k_dense": 15, "top_k_bm25": 10}
    assert run["agent_retrieval"]["first"]["top_k_dense"] == 30 and run["agent_retrieval"]["retry"]["top_k_dense"] == 30
