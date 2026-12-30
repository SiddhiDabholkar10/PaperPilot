"""
Tests for Phase 4 Stage B, steps 0–1: the cache tooling (read-nodes, strict replay, report
comparison) and plan 4.1 (one retry policy in the LLM client; every node fallback visible as
`degraded`; a node falls back at once when the client gives up, and retries only a malformed
reply). No network, GPU or LLM: the fakes of test_agent_measurement.
"""
import json

import httpx
import openai
import pytest
from langchain_core.messages import AIMessage
from opentelemetry.trace import StatusCode

from eval import agent_eval
from src.agents import graph, llm_client
from tests.test_agent_measurement import (  # noqa: F401 - the fixtures are used by name
    REAL_CHAT_MODEL, FakeChat, FakeRetriever, _fakes, chunk, critic_by_text, default_script, hooks, msgs, spans,
)


class HTTPError(Exception):
    """A provider error with an HTTP status and headers, like openai.APIStatusError."""

    def __init__(self, status, retry_after=None):
        super().__init__(f"Error code: {status}")
        self.status_code = status
        self.response = type("R", (), {"headers": {"retry-after": retry_after} if retry_after else {}})()


def failing(*statuses, then="fine"):
    """A script that raises the given statuses in turn, then answers `then`."""
    def script(m, n):
        if n < len(statuses):
            raise HTTPError(statuses[n])
        return then(m, n) if callable(then) else then
    return script


def always(status):
    def script(m, n):
        raise HTTPError(status)
    return script


@pytest.fixture
def waits(monkeypatch):
    slept = []
    monkeypatch.setattr(llm_client, "_sleep", slept.append)
    return slept


# ── 4.1: the client's retry policy ───────────────────────────────────────────

def test_transient_errors_are_retried_with_backoff(waits, spans):
    FakeChat.script["other"] = failing(429, 503)
    with llm_client.track_usage() as calls:
        reply = llm_client.get_llm("verifier").invoke(msgs())
    assert reply.content == "fine"
    assert waits == [2.0, 4.0]
    assert [(c["try"], c.get("status"), c.get("retry_wait_s")) for c in calls] == [(1, 429, 2.0), (2, 503, 4.0), (3, None, None)]
    assert all(c["attempt"] == 1 for c in calls)           # one node attempt, three tries
    finished = spans.get_finished_spans()
    assert [s.attributes["llm.try"] for s in finished] == [1, 2, 3]
    assert [s.status.status_code for s in finished] == [StatusCode.ERROR, StatusCode.ERROR, StatusCode.UNSET]
    summary = agent_eval.summarize_calls(calls)
    assert summary["surfaced_errors"] == 2 and summary["surfaced_429"] == 1 and summary["retry_wait_s"] == 6.0


def test_tries_stop_at_five_and_the_client_gives_up(waits, tmp_path):
    llm_client.set_llm_cache(tmp_path / "c.sqlite")
    FakeChat.script["other"] = always(503)
    with llm_client.track_usage() as calls:
        with pytest.raises(llm_client.LLMUnavailable) as raised:
            llm_client.get_llm("verifier").invoke(msgs())
    assert raised.value.tries == 5 and raised.value.retryable and not raised.value.fatal
    assert waits == [2.0, 4.0, 8.0, 16.0] and len(calls) == 5 and len(FakeChat.calls) == 5
    assert len(llm_client.get_llm_cache()) == 0


def test_errors_retrying_cannot_fix_fail_at_once(waits):
    for status, fatal in ((400, False), (404, False), (401, True), (402, True), (403, True)):
        FakeChat.calls = []
        FakeChat.script["other"] = always(status)
        with pytest.raises(llm_client.LLMUnavailable) as raised:
            llm_client.get_llm("verifier").invoke(msgs())
        assert raised.value.tries == 1 and not raised.value.retryable and raised.value.fatal == fatal
        assert len(FakeChat.calls) == 1
    assert waits == []


def test_connection_errors_and_timeouts_are_retried(waits):
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    errors = [openai.APIConnectionError(request=request), openai.APITimeoutError(request=request)]
    def script(m, n):
        if n < 2:
            raise errors[n]
        return "fine"
    FakeChat.script["other"] = script
    assert llm_client.get_llm("verifier").invoke(msgs()).content == "fine"
    assert waits == [2.0, 4.0]


# ── After Checkpoint 4: errors OpenRouter reports inside a reply's body ───────

def body_error(code, message="Provider timed out after 5788ms"):
    """What langchain-openai 0.3.18 raises for an error in a 200 reply's body (_create_chat_result)."""
    error = {"message": message, "metadata": {"error_type": "timeout"}}
    if code is not None:
        error["code"] = code
    return ValueError(error)


def test_a_reply_body_504_is_retried_like_an_http_504(waits):
    def script(m, n):
        if n < 2:
            raise body_error(504)
        return "fine"
    FakeChat.script["other"] = script
    with llm_client.track_usage() as calls:
        assert llm_client.get_llm("verifier").invoke(msgs()).content == "fine"
    assert waits == [2.0, 4.0]
    assert [(c["try"], c.get("status"), c.get("retryable")) for c in calls] == [(1, 504, True), (2, 504, True), (3, None, None)]
    assert "Provider timed out" in calls[0]["error"]


def test_reply_body_codes_follow_the_http_rules(waits):
    for code, tries, retryable, fatal in ((504, 5, True, False), (429, 5, True, False), (400, 1, False, False),
                                          (402, 1, False, True)):
        FakeChat.calls = []
        FakeChat.script["other"] = lambda m, n, code=code: (_ for _ in ()).throw(body_error(code))
        with pytest.raises(llm_client.LLMUnavailable) as raised:
            llm_client.get_llm("verifier").invoke(msgs())
        assert (raised.value.status, raised.value.tries, raised.value.retryable, raised.value.fatal) == (code, tries, retryable, fatal)
        assert len(FakeChat.calls) == tries


@pytest.mark.parametrize("exc", [
    ValueError("not JSON"),                         # a plain ValueError
    body_error(None),                               # a body error without a code
    body_error("504"),                              # a code that is not an integer
    body_error(True),                               # a bool is not a status
    ValueError({"code": 504}, "second argument"),   # not the single-dict shape LangChain raises
])
def test_other_value_errors_have_no_status_and_are_not_retried(exc):
    assert llm_client.error_status(exc) is None and not llm_client.is_retryable(exc)


def test_a_node_recovers_from_a_reply_body_504_without_a_fallback(waits):
    good = default_script()["decomposer"]
    FakeChat.script["decomposer"] = lambda m, n: (_ for _ in ()).throw(body_error(504)) if n == 0 else good(m, n - 1)
    result = graph.run_agent("Compare A and B")
    assert result["degraded"] == [] and waits == [2.0]


def test_wait_is_capped_and_honours_retry_after():
    assert llm_client.backoff_wait(6, HTTPError(429)) == 30.0               # 2 * 2**5 = 64, capped
    assert llm_client.backoff_wait(1, HTTPError(429, retry_after="45")) == 45.0
    assert llm_client.backoff_wait(1, HTTPError(429, retry_after="500")) == 60.0
    assert llm_client.backoff_wait(3, HTTPError(429, retry_after="1")) == 8.0   # the longer one wins


def test_the_real_client_has_its_own_retries_off():
    assert llm_client.sdk_max_retries() == 0
    chat = REAL_CHAT_MODEL("deepseek/deepseek-chat", {"temperature": 0.0, "max_tokens": 5})
    assert chat.max_retries == 0 and chat.root_client.max_retries == 0
    # retry settings are not part of the request, so Stage A's cache keys still match
    assert "max_retries" not in llm_client.get_llm("verifier").request(msgs())["settings"]


# ── 4.1: nodes fall back once, retry malformed replies once ──────────────────

critic_once_insufficient = critic_by_text(
    lambda text, n: "insufficient" if text == "What is B?" and n == 0 else "sufficient")


NODES = ["decomposer", "critic", "reformulator", "synthesizer", "verifier"]


def _prepare(node):
    if node == "reformulator":                       # reached only when the critic finds a gap
        FakeChat.script["critic"] = critic_once_insufficient


@pytest.mark.parametrize("node", NODES)
def test_an_unavailable_provider_means_one_attempt_and_a_visible_fallback(node, waits):
    _prepare(node)
    FakeChat.script[node] = always(503)
    with llm_client.track_usage() as calls:
        result = graph.run_agent("Compare A and B")
    mine = [c for c in calls if c["node"] == node]
    assert mine and all(c["attempt"] == 1 for c in mine)          # the node never sent a second request
    assert len(mine) % llm_client.RETRY_TRIES == 0               # each invocation: exactly the 5 client tries
    entries = [d for d in result["degraded"] if d["node"] == node]
    assert entries and all(d["kind"] == "fallback" and "503" in d["reason"] for d in entries)
    assert len(entries) == len(mine) // llm_client.RETRY_TRIES  # one fallback per node invocation
    assert any(t["step"] == "degraded" and t["node"] == node for t in result["reasoning_trace"])


@pytest.mark.parametrize("node", NODES)
def test_a_malformed_reply_gets_one_stricter_retry(node, waits):
    _prepare(node)
    good = default_script()[node] if node != "critic" else FakeChat.script["critic"]
    FakeChat.script[node] = lambda m, n, good=good: "this is not JSON" if n == 0 else good(m, n - 1)
    with llm_client.track_usage() as calls:
        result = graph.run_agent("Compare A and B")
    attempts = [c["attempt"] for c in calls if c["node"] == node]
    assert attempts[:2] == [1, 2]                                 # the node's own second attempt
    assert all(c.get("try") == 1 for c in calls if c["node"] == node)   # no client retries: nothing failed in transport
    assert not [d for d in result["degraded"] if d["node"] == node]
    assert waits == []


def test_a_critic_reply_missing_a_sub_question_is_a_partial_fallback(spans):
    FakeChat.script["critic"] = lambda m, n: json.dumps({"results": [
        {"sub_question_index": 0, "decision": "sufficient", "reason": "ok", "missing_evidence": []}],
        "overall_decision": "sufficient"})
    result = graph.run_agent("Compare A and B")
    partial = [d for d in result["degraded"] if d["node"] == "critic"]
    assert partial and partial[0]["kind"] == "partial" and "1 of 2" in partial[0]["reason"]
    critic_spans = [s for s in spans.get_finished_spans() if s.name == "agent.critic"]
    assert any(e.name == "degraded" for e in critic_spans[0].events)
    assert critic_spans[0].status.status_code == StatusCode.ERROR
    root = [s for s in spans.get_finished_spans() if s.name == "agent.run"][0]
    assert root.attributes["agent.degraded_count"] == len(result["degraded"])


def test_a_retrieval_error_is_a_visible_fallback(monkeypatch):
    class Broken(FakeRetriever):
        def retrieve(self, query, **kwargs):
            if "B" in query:
                raise RuntimeError("pinecone timeout")
            return super().retrieve(query, **kwargs)
    from src.agents import retriever_node
    monkeypatch.setattr(retriever_node, "_retriever_instance", Broken())
    result = graph.run_agent("Compare A and B")
    errors = [d for d in result["degraded"] if d["node"] == "retriever"]
    assert errors and errors[0]["kind"] == "retrieval_error" and "pinecone timeout" in errors[0]["reason"]


def cp1252_console(monkeypatch):
    """The retriever node's print behaves like Windows Python with output redirected to a file."""
    from src.agents import retriever_node
    printed = []
    def cp1252_print(*args, **kwargs):
        text = " ".join(str(a) for a in args)
        text.encode("cp1252")                       # raises UnicodeEncodeError on "→", like attempt 1
        printed.append(text)
    monkeypatch.setattr(retriever_node, "print", cp1252_print, raising=False)
    return printed


def test_an_unprintable_progress_line_is_not_a_retrieval_error(monkeypatch):
    printed = cp1252_console(monkeypatch)
    FakeChat.script["critic"] = critic_once_insufficient          # a second round: the merge path too
    result = graph.run_agent("Compare A and B")
    assert result["degraded"] == []
    retrieves = [t for t in result["reasoning_trace"] if t["step"] == "retrieve"]
    assert {t["iteration"] for t in retrieves} == {1, 2}
    assert all("error" not in t and t["chunks_found"] > 0 for t in retrieves)
    assert any(p.startswith("    \\u2192 merged") for p in printed)     # printed, escaped
    assert any(p.startswith("    \\u2192 ") and "chunks |" in p for p in printed)


def test_a_retry_round_keeps_the_merged_chunks_when_printing_fails(monkeypatch):
    FakeChat.script["critic"] = critic_once_insufficient
    clean = graph.run_agent("Compare A and B")
    FakeChat.calls = []                                           # the fakes count calls from 0 again
    cp1252_console(monkeypatch)
    redirected = graph.run_agent("Compare A and B")
    found = lambda r: [(t["iteration"], t["sub_question"], t["chunks_found"]) for t in r["reasoning_trace"] if t["step"] == "retrieve"]
    assert found(redirected) == found(clean)
    assert redirected["answer"] == clean["answer"]


def test_a_kept_sub_question_with_a_greek_letter_does_not_stop_the_repeat_round(monkeypatch):
    printed = cp1252_console(monkeypatch)
    FakeChat.script["decomposer"] = lambda m, n: json.dumps({"sub_questions": ["What is A (α)?", "What is B?"],
                                                             "question_type": "comparison"})
    FakeChat.script["critic"] = critic_once_insufficient          # α question sufficient: kept, B re-searched
    result = graph.run_agent("Compare A and B")
    assert result["degraded"] == []
    assert any(p.startswith("  [kept]") and "What is A (\\u03b1)?" in p for p in printed)   # printed, escaped
    second = [t for t in result["reasoning_trace"] if t["step"] == "retrieve" and t["iteration"] == 2]
    assert [(t["sub_question"], t["query_used"]) for t in second] == [("What is B?", "B in detail")]
    assert "error" not in second[0] and second[0]["chunks_found"] > 0     # the second retrieval completed


def test_a_real_retrieval_error_is_still_recorded_and_printed(monkeypatch):
    printed = cp1252_console(monkeypatch)
    class Broken(FakeRetriever):
        def retrieve(self, query, **kwargs):
            if "B" in query:
                raise RuntimeError("pinecone → timeout")       # even an unprintable message
            return super().retrieve(query, **kwargs)
    from src.agents import retriever_node
    monkeypatch.setattr(retriever_node, "_retriever_instance", Broken())
    result = graph.run_agent("Compare A and B")
    errors = [d for d in result["degraded"] if d["node"] == "retriever"]
    assert len(errors) == 1 and "pinecone → timeout" in errors[0]["reason"]
    assert any("ERROR retrieving" in p and "\\u2192" in p for p in printed)


def test_the_eval_console_never_fails_on_a_character():
    import io
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252")            # Windows, output redirected
    with pytest.raises(UnicodeEncodeError):
        print("→", file=stream)
    agent_eval.console_never_fails([stream, io.StringIO()])     # StringIO can't be reconfigured: skipped
    print("→ α", file=stream)
    stream.flush()
    assert raw.getvalue().decode("utf-8").rstrip("\r\n") == "→ α"


def test_a_clean_run_has_no_degraded_entries():
    assert graph.run_agent("Compare A and B")["degraded"] == []


# ── Eval: degraded counted, fatal errors stop the run ────────────────────────

def test_eval_counts_degraded_runs(tmp_path, monkeypatch, waits):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    FakeChat.script["verifier"] = always(503)
    out = tmp_path / "r.json"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "2", "--paid", "--pause", "0", "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 0
    s = json.loads(out.read_text(encoding="utf-8"))["summary"]
    assert s["degraded_runs"] == 2 and s["degraded_by_node"] == {"verifier/fallback": 2}
    assert s["llm"]["surfaced_errors"] == 10 and s["llm"]["retry_wait_s"] == 60.0


def test_eval_stops_on_a_fatal_provider_error(tmp_path, monkeypatch, waits):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    FakeChat.script["decomposer"] = always(402)                   # e.g. the key's credit cap
    out = tmp_path / "r.json"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "3", "--paid", "--pause", "0", "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 7
    report = json.loads(out.read_text(encoding="utf-8"))
    assert len(report["questions"]) == 1 and "402" in report["stopped"]


# ── Cache tooling ────────────────────────────────────────────────────────────

def test_read_nodes_limit_which_nodes_replay(tmp_path):
    path = tmp_path / "c.sqlite"
    llm_client.set_llm_cache(path, write_only=True)
    llm_client.get_llm("critic").invoke(msgs("x"))
    llm_client.get_llm("verifier").invoke(msgs("y"))
    llm_client.set_llm_cache(path, read_nodes={"critic"})
    with llm_client.track_usage() as calls:
        llm_client.get_llm("critic").invoke(msgs("x"))
        llm_client.get_llm("verifier").invoke(msgs("y"))
    assert [(c["node"], c["cache"]) for c in calls] == [("critic", "hit"), ("verifier", "write")]
    assert len(FakeChat.calls) == 3


def test_replay_stops_before_any_paid_call(tmp_path):
    llm_client.set_llm_cache(tmp_path / "c.sqlite", replay=True)
    with llm_client.track_usage() as calls:
        with pytest.raises(llm_client.CacheMissInReplay):
            llm_client.get_llm("verifier").invoke(msgs())
    assert FakeChat.calls == [] and calls == []


def test_nodes_cannot_swallow_a_replay_miss(tmp_path):
    """The nodes catch Exception and fall back; a replay miss must still stop the run."""
    llm_client.set_llm_cache(tmp_path / "c.sqlite", replay=True)
    with pytest.raises(llm_client.CacheMissInReplay):
        graph.run_agent("Compare A and B")
    assert FakeChat.calls == []


def test_cache_modes_that_contradict_each_other_are_refused(tmp_path):
    with pytest.raises(ValueError):
        llm_client.set_llm_cache(tmp_path / "c.sqlite", write_only=True, replay=True)
    with pytest.raises(SystemExit):
        agent_eval.parse_args(["--index", "v2", "--llm-cache-read", "critic"])                # needs --llm-cache
    with pytest.raises(SystemExit):
        agent_eval.parse_args(["--index", "v2", "--llm-cache", "c", "--llm-cache-read", "critc"])
    with pytest.raises(SystemExit):
        agent_eval.parse_args(["--index", "v2", "--llm-cache-write", "a", "--llm-cache-replay", "b"])


def test_a_free_replay_reproduces_the_run_it_replays(tmp_path, monkeypatch):
    """The Stage B check for 4.1 and 4.4: all hits, and the same evidence, answers and outcomes."""
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    cache, run1, replay = tmp_path / "c.sqlite", tmp_path / "run1.json", tmp_path / "replay.json"
    base = ["--index", "v2", "--gold", "dev10", "--limit", "2", "--pause", "0"]
    assert agent_eval.main(base + ["--paid", "--llm-cache-write", str(cache), "--out", str(run1)], hooks=hooks()) == 0
    paid = len(FakeChat.calls)
    assert agent_eval.main(base + ["--llm-cache-replay", str(cache), "--out", str(replay)], hooks=hooks()) == 0  # no --paid
    assert len(FakeChat.calls) == paid                                     # nothing sent
    r = json.loads(replay.read_text(encoding="utf-8"))
    assert r["run"]["llm_cache"]["mode"] == "replay"
    assert r["summary"]["llm"]["cache_hits"] == 8 and r["summary"]["llm"]["provider_calls"] == 0
    assert agent_eval.main(["--compare", str(replay), str(run1)]) == 0


def test_a_replay_with_different_retrieval_stops_unpaid(tmp_path, monkeypatch):
    """The cache doesn't replay retrieval: changed evidence changes the prompts, so the replay stops."""
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    cache = tmp_path / "c.sqlite"
    base = ["--index", "v2", "--gold", "dev10", "--limit", "2", "--pause", "0"]
    assert agent_eval.main(base + ["--paid", "--llm-cache-write", str(cache), "--out", str(tmp_path / "a.json")],
                           hooks=hooks()) == 0
    paid = len(FakeChat.calls)

    class Changed(FakeRetriever):          # the index returned another passage for one sub-question
        def retrieve(self, query, **kwargs):
            if "B" in query:
                return [chunk("2401.00002", 3, "B is tiny.", score=0.8)]
            return super().retrieve(query, **kwargs)
    from src.agents import retriever_node
    monkeypatch.setattr(retriever_node, "_retriever_instance", Changed())
    out = tmp_path / "b.json"
    assert agent_eval.main(base + ["--llm-cache-replay", str(cache), "--out", str(out)], hooks=hooks()) == 6
    assert len(FakeChat.calls) == paid and not out.exists()


def test_compare_names_each_difference():
    def report(evidence_order, answer, calls):
        chunks = [{"chunk_id": c, "text": c + " text"} for c in evidence_order]
        q = {"id": "Q1", "outcome": "answered", "answer": answer, "cited_papers": ["a"],
             "evidence": {"synthesizer": [{"sub_question": "s", "status": "SUFFICIENT", "chunks": chunks}]},
             "llm_calls": [{"node": n} for n in calls]}
        return {"questions": [q], "summary": {}}
    old = report(["c1", "c2"], "A [1].", ["critic", "synthesizer"])
    assert agent_eval.compare_reports(report(["c1", "c2"], "A [1].", ["critic", "synthesizer"]), old) == []
    diffs = agent_eval.compare_reports(report(["c2", "c1"], "B [1].", ["critic", "critic", "synthesizer"]), old)
    assert diffs == ["Q1: synthesizer evidence differs", "Q1: answer differs",
                     "Q1: LLM calls per node {'critic': 2, 'synthesizer': 1} vs {'critic': 1, 'synthesizer': 1}"]
    new = report(["c1", "c2"], "A [1].", ["critic", "synthesizer"])
    new["questions"][0]["degraded"] = [{"node": "x"}]                     # new fields are not compared
    assert agent_eval.compare_reports(new, old) == []


# ── 4.4: synthesizer state bugs ──────────────────────────────────────────────

always_insufficient_for_b = critic_by_text(lambda text, n: "insufficient" if text == "What is B?" else "sufficient")


def test_evidence_gaps_reach_the_result():
    FakeChat.script["critic"] = always_insufficient_for_b
    result = graph.run_agent("Compare A and B")
    assert "What is B?" in result["evidence_gaps"] and "What is A?" not in result["evidence_gaps"]
    FakeChat.script["critic"] = default_script()["critic"]
    assert graph.run_agent("Compare A and B")["evidence_gaps"] == ""


def test_evidence_gaps_are_kept_when_synthesis_fails(waits):
    FakeChat.script["critic"] = always_insufficient_for_b
    FakeChat.script["synthesizer"] = always(503)
    result = graph.run_agent("Compare A and B")
    assert result["synthesis_status"] == "failed" and "What is B?" in result["evidence_gaps"]


def test_the_synthesizer_trace_entry_is_recorded():
    FakeChat.script["critic"] = always_insufficient_for_b
    trace = graph.run_agent("Compare A and B")["reasoning_trace"]
    (entry,) = [t for t in trace if t["step"] == "synthesize"]
    assert entry["synthesis_status"] == "ok" and entry["citation_count"] == 2
    assert "What is B?" in entry["evidence_gaps"]
    steps = [t["step"] for t in trace]
    assert steps.index("synthesize") < steps.index("verify")          # in graph order


def test_no_evidence_still_records_a_trace_entry():
    from src.agents import synthesizer
    state = {"original_query": "q", "max_iterations": 2, "current_iteration": 0, "reasoning_trace": [],
             "sub_questions": ["s"], "retrieved_chunks": {}, "critic_results": {"s": {"decision": "insufficient"}}}
    out = synthesizer.run_synthesizer(state)
    assert out["reasoning_trace"][-1]["synthesis_status"] == "no_evidence"
    assert out["evidence_gaps"].startswith("Evidence was insufficient")


def test_no_debug_prints(capsys):
    graph.run_agent("Compare A and B")
    printed = capsys.readouterr().out
    for debug in ("RAW answer sample", "POST-1b sample", "FINAL answer sample", "POST-GAP answer sample",
                  "Step 1b fixed citations"):
        assert debug not in printed


# ── Review of Stage B (4.1): no content on spans unless content capture is on ─

SECRET = "What is B?"          # a sub-question: content that must not reach a span by default


def _all_span_text(finished) -> str:
    parts = []
    for s in finished:
        parts += [str(v) for v in (s.attributes or {}).values()]
        parts.append(str(s.status.description or ""))
        for e in s.events:
            parts.append(e.name)
            parts += [str(v) for v in (e.attributes or {}).values()]
    return "\n".join(parts)


def _broken_retriever(monkeypatch):
    class Broken(FakeRetriever):
        def retrieve(self, query, **kwargs):
            if "B" in query:
                raise KeyError(query)                 # an error whose message is the sub-question
            return super().retrieve(query, **kwargs)
    from src.agents import retriever_node
    monkeypatch.setattr(retriever_node, "_retriever_instance", Broken())


def test_fallback_and_error_spans_carry_no_content_by_default(spans, monkeypatch, waits):
    _broken_retriever(monkeypatch)
    FakeChat.script["verifier"] = lambda m, n: (_ for _ in ()).throw(RuntimeError(f"provider echoed: {SECRET}"))
    result = graph.run_agent("Compare A and B")
    kinds = {(d["node"], d["kind"]) for d in result["degraded"]}
    assert ("retriever", "retrieval_error") in kinds and ("verifier", "fallback") in kinds
    assert SECRET in " ".join(d["reason"] for d in result["degraded"])      # the result keeps the detail
    finished = spans.get_finished_spans()
    assert SECRET not in _all_span_text(finished)                           # no span does
    retr = [s for s in finished if s.name == "agent.retriever"][0]
    (event,) = [e for e in retr.events if e.name == "degraded"]
    assert dict(event.attributes) == {"agent.degraded.node": "retriever", "agent.degraded.kind": "retrieval_error"}
    llm_errors = [e for s in finished if s.name == "llm.call" for e in s.events if e.name == "exception"]
    assert llm_errors and all(dict(e.attributes) == {"exception.type": "RuntimeError"} for e in llm_errors)


def test_content_capture_puts_the_detail_on_spans(spans, monkeypatch, waits):
    from src import tracing
    monkeypatch.setattr(tracing, "TRACE_CAPTURE_CONTENT", True)
    _broken_retriever(monkeypatch)
    graph.run_agent("Compare A and B")
    finished = spans.get_finished_spans()
    retr = [s for s in finished if s.name == "agent.retriever"][0]
    (event,) = [e for e in retr.events if e.name == "degraded"]
    assert SECRET in event.attributes["agent.degraded.reason"]


def test_an_exception_escaping_a_node_is_recorded_without_its_message(spans, monkeypatch):
    def boom(state):
        raise KeyError(SECRET)
    monkeypatch.setattr(graph, "_compiled", None)
    monkeypatch.setitem(graph.NODES, "critic", boom)
    result = graph.run_agent("Compare A and B")
    assert result["synthesis_status"] == "not_run"
    finished = spans.get_finished_spans()
    assert SECRET not in _all_span_text(finished)
    critic_span = [s for s in finished if s.name == "agent.critic"][0]
    (event,) = [e for e in critic_span.events if e.name == "exception"]
    assert dict(event.attributes) == {"exception.type": "KeyError"}
    assert critic_span.status.status_code == StatusCode.ERROR
    monkeypatch.setattr(graph, "_compiled", None)


def test_a_retriever_step_error_is_recorded_without_its_message(spans):
    """The Phase 3 retriever spans: an escaping exception no longer exports its message."""
    from src.retrieval import retriever
    from src import tracing as tr
    with pytest.raises(KeyError):
        with retriever._timed_span(tr.get_tracer("t"), "bm25_search"):
            raise KeyError(SECRET)
    (span,) = spans.get_finished_spans()
    assert SECRET not in _all_span_text([span])
    assert [dict(e.attributes) for e in span.events] == [{"exception.type": "KeyError"}]


def test_record_error_includes_the_message_only_with_capture(spans, monkeypatch):
    from src import tracing
    tracer = tracing.get_tracer("t")
    with tracer.start_as_current_span("a") as span:
        tracing.record_error(span, ValueError(SECRET))
    monkeypatch.setattr(tracing, "TRACE_CAPTURE_CONTENT", True)
    with tracer.start_as_current_span("b") as span:
        try:
            raise ValueError(SECRET)
        except ValueError as exc:                 # raised, so it has a traceback
            tracing.record_error(span, exc)
    a, b = spans.get_finished_spans()
    assert SECRET not in _all_span_text([a])
    assert b.events[0].attributes["exception.message"] == SECRET and "Traceback" in b.events[0].attributes["exception.stacktrace"]


def test_the_ledger_keeps_openrouter_generation_ids(tmp_path):
    class WithId(FakeChat):
        def invoke(self, messages):
            reply = super().invoke(messages)
            reply.response_metadata["id"] = "gen-123"
            return reply
    llm_client._chat_model = WithId
    llm_client.set_llm_cache(tmp_path / "c.sqlite")
    with llm_client.track_usage() as calls:
        llm_client.get_llm("verifier").invoke(msgs())
        llm_client.get_llm("verifier").invoke(msgs())          # a hit keeps the original call's ID
    assert [(c["cache"], c["generation_id"]) for c in calls] == [("miss", "gen-123"), ("hit", "gen-123")]


# ── 4.3: the synthesizer stops failing ───────────────────────────────────────

GOOD = json.dumps({"answer": "A improves speed [2401.00001].", "citations": ["2401.00001"]})


@pytest.fixture
def writer(monkeypatch):
    """The synthesizer's replies in order, each (content, finish_reason); other nodes as usual."""
    replies = []

    class Scripted(FakeChat):
        def invoke(self, messages):
            if self.PROMPTS.get(messages[0].content) != "synthesizer":
                return super().invoke(messages)
            FakeChat.calls.append(("synthesizer", self.model, dict(self.settings), messages))
            content, finish = replies.pop(0)
            meta = {"finish_reason": finish, "model_name": self.model,
                    "token_usage": {"prompt_tokens": 100, "completion_tokens": 10,
                                    "completion_tokens_details": {"reasoning_tokens": 0}, "cost": 0.0001}}
            return AIMessage(content=content, response_metadata=meta)

    monkeypatch.setattr(llm_client, "_chat_model", Scripted)
    return replies


def synth_calls():
    return [c for c in FakeChat.calls if c[0] == "synthesizer"]


def trace_attempts(result):
    (entry,) = [t for t in result["reasoning_trace"] if t["step"] == "synthesize"]
    return [(a["max_tokens"], a.get("finish_reason"), a["problem"]) for a in entry["attempts"]]


def test_a_cut_off_reply_is_never_accepted_even_if_it_parses(writer):
    writer += [(GOOD, "length"), (GOOD, "stop")]
    result = graph.run_agent("Compare A and B")
    calls = synth_calls()
    assert [c[2]["max_tokens"] for c in calls] == [4000, 8000]
    assert calls[0][3][1].content == calls[1][3][1].content          # the same request, bigger budget
    assert result["synthesis_status"] == "ok" and result["degraded"] == []
    assert trace_attempts(result) == [(4000, "length", "truncated"), (8000, "stop", None)]


def test_cut_off_twice_is_a_visible_failure(writer):
    writer += [(GOOD, "length"), (GOOD, "length")]
    result = graph.run_agent("Compare A and B")
    assert len(synth_calls()) == 2                                     # one retry only
    assert result["synthesis_status"] == "failed" and result["answer"].startswith("Unable to synthesize")
    assert [(d["node"], d["kind"]) for d in result["degraded"]] == [("synthesizer", "truncated")]


@pytest.mark.parametrize("blank", [
    "",                                                                       # no text
    json.dumps({"answer": "", "citations": []}),                              # an empty answer field
    json.dumps({"answer": "[7] [2499.99999]", "citations": ["2401.00001"]}),  # blank after cleanup
])
def test_blank_answers_get_the_bigger_budget(writer, blank):
    writer += [(blank, "stop"), (GOOD, "stop")]
    result = graph.run_agent("Compare A and B")
    assert [c[2]["max_tokens"] for c in synth_calls()] == [4000, 8000]
    assert result["synthesis_status"] == "ok" and result["citations"] == ["2401.00001"]


def test_a_complete_malformed_reply_gets_the_stricter_instructions(writer):
    writer += [("this is not JSON", "stop"), (GOOD, "stop")]
    with llm_client.track_usage() as calls:
        result = graph.run_agent("Compare A and B")
    sent = synth_calls()
    assert [c[2]["max_tokens"] for c in sent] == [4000, 4000]
    assert sent[1][3][1].content.startswith("Synthesize answer. Return ONLY valid JSON")
    assert [c["attempt"] for c in calls if c["node"] == "synthesizer"] == [1, 2]
    assert result["synthesis_status"] == "ok"


def test_one_retry_in_total(writer):
    writer += [("this is not JSON", "stop"), (GOOD, "length")]
    result = graph.run_agent("Compare A and B")
    assert len(synth_calls()) == 2 and result["synthesis_status"] == "failed"
    assert [(d["node"], d["kind"]) for d in result["degraded"]] == [("synthesizer", "truncated")]


def test_the_bigger_budget_attempt_is_numbered_two(writer):
    writer += [("", "length"), (GOOD, "stop")]
    with llm_client.track_usage() as calls:
        graph.run_agent("Compare A and B")
    assert [(c["attempt"], c["max_tokens"]) for c in calls if c["node"] == "synthesizer"] == [(1, 4000), (2, 8000)]


def test_reasoning_setting_comes_from_config(writer, monkeypatch):
    writer += [(GOOD, "stop"), (GOOD, "stop")]
    monkeypatch.delenv("PAPERPILOT_SYNTH_REASONING", raising=False)
    with llm_client.track_usage() as calls:
        graph.run_agent("Compare A and B")
    assert synth_calls()[0][2]["extra_body"] == {"reasoning": {"effort": "none"}}   # config default: B (4.3)
    (entry,) = [c for c in calls if c["node"] == "synthesizer"]
    assert entry["extra_body"] == {"reasoning": {"effort": "none"}}       # in the ledger too
    monkeypatch.setenv("PAPERPILOT_SYNTH_REASONING", "default")
    graph.run_agent("Compare A and B")
    assert "extra_body" not in synth_calls()[1][2]                      # "default": the model's own
    monkeypatch.setenv("PAPERPILOT_SYNTH_REASONING", "sometimes")
    from src import config
    with pytest.raises(ValueError):
        config.synthesizer_reasoning()


def test_eval_records_the_variant_and_the_writer_gate(writer, tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    monkeypatch.setenv("PAPERPILOT_SYNTH_REASONING", "default")   # so pytest restores what main() sets
    writer += [(GOOD, "length"), (GOOD, "stop"), (GOOD, "stop")]
    out = tmp_path / "r.json"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "2", "--paid", "--pause", "0",
            "--synth-reasoning", "none", "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["run"]["synthesizer"] == {"max_tokens": 4000, "retry_max_tokens": 8000, "reasoning": "none"}
    gate = report["summary"]["writer_gate"]
    assert gate["synthesis_failures"] == 0 and gate["live_writer_tries"] == 3
    assert gate["live_tries_not_stop"] == 1 and gate["bigger_budget_attempts"] == 1
    assert gate["questions_with_live_synthesis"] == 2 and gate["passed"] is False   # a cut-off try fails the gate


# ── Review of the 4.3 build: the writer gate and the evidence check ───────────

def gate_record(outcome="answered", calls=None):
    return {"id": "Q", "outcome": outcome,
            "llm_calls": calls if calls is not None else [{"node": "synthesizer", "cache": "off", "finish_reason": "stop"}]}


def test_the_gate_passes_only_on_live_successful_synthesis():
    ok = gate_record()
    assert agent_eval.writer_gate([ok, ok])["passed"] is True
    recovered_429 = gate_record(calls=[{"node": "synthesizer", "cache": "off", "error": "RateLimitError: 429"},
                                       {"node": "synthesizer", "cache": "off", "finish_reason": "stop"}])
    never_reached = gate_record(outcome="agent_error", calls=[])
    no_evidence = gate_record(outcome="no_evidence", calls=[])
    cached = gate_record(calls=[{"node": "synthesizer", "cache": "hit", "finish_reason": "stop"}])
    for bad in (recovered_429, never_reached, no_evidence, cached):
        assert agent_eval.writer_gate([ok, bad])["passed"] is False, bad
    g = agent_eval.writer_gate([ok, recovered_429])
    assert g["live_tries_not_stop"] == 1 and g["live_errors"] == 1 and g["questions_with_live_synthesis"] == 2
    assert agent_eval.writer_gate([ok, never_reached])["questions_with_live_synthesis"] == 1
    assert agent_eval.writer_gate([])["passed"] is False


def test_a_recovered_429_fails_the_gate_in_a_run(tmp_path, monkeypatch, waits):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    FakeChat.script["synthesizer"] = failing(429, then=default_script()["synthesizer"])
    out = tmp_path / "r.json"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", "1", "--paid", "--pause", "0", "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 0
    gate = json.loads(out.read_text(encoding="utf-8"))["summary"]["writer_gate"]
    assert gate["passed"] is False and gate["live_errors"] == 1 and gate["questions_with_live_synthesis"] == 1


class ChangeAfter600(FakeRetriever):
    """Text after character 600 changes: the writer sees 800 characters, and since plan 4.5 so does the critic."""
    def retrieve(self, query, **kwargs):
        chunks = super().retrieve(query, **kwargs)
        if "A" in query:
            chunks[0].text = chunks[0].text[:600] + "CHANGED " * 90
        return chunks


class ChangePast800(FakeRetriever):
    """Text after character 900 changes: past what the writer (and the critic) is shown."""
    def retrieve(self, query, **kwargs):
        chunks = super().retrieve(query, **kwargs)
        if "A" in query:
            chunks[0].text = chunks[0].text[:900] + "CHANGED " * 90
        return chunks


class CriticVisibleChange(FakeRetriever):
    def retrieve(self, query, **kwargs):
        chunks = super().retrieve(query, **kwargs)
        if "A" in query:
            chunks[0].text = "CHANGED " + chunks[0].text
        return chunks


def _evidence_runs(tmp_path, monkeypatch, retriever_cls):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    cache, run1 = tmp_path / "c.sqlite", tmp_path / "run1.json"
    base = ["--index", "v2", "--gold", "dev10", "--limit", "2", "--pause", "0", "--paid"]
    assert agent_eval.main(base + ["--llm-cache-write", str(cache), "--out", str(run1)], hooks=hooks()) == 0
    if retriever_cls is not None:
        from src.agents import retriever_node
        monkeypatch.setattr(retriever_node, "_retriever_instance", retriever_cls())
    out = tmp_path / "variant.json"
    code = agent_eval.main(base + ["--llm-cache", str(cache), "--llm-cache-read", "decomposer,critic,reformulator",
                                   "--expect-evidence", str(run1), "--out", str(out)], hooks=hooks())
    return code, json.loads(out.read_text(encoding="utf-8"))


def test_a_variant_run_with_the_same_evidence_is_comparable(tmp_path, monkeypatch):
    code, report = _evidence_runs(tmp_path, monkeypatch, None)
    c = report["comparability"]
    assert code == 0 and c["comparable"] and c["questions_same_evidence"] == 2 and c["replayed_calls_not_hit"] == {}
    by_node = report["summary"]["llm"]["cache_by_node"]
    assert by_node["decomposer"] == {"hit": 2} and by_node["critic"] == {"hit": 2}
    assert by_node["synthesizer"] == {"write": 2}                       # the writer is fresh


def test_a_writer_visible_change_reaches_the_critic_too(tmp_path, monkeypatch):
    """Before plan 4.5 the critic saw 500 characters and hit the cache here; now it sees the writer's 800."""
    code, report = _evidence_runs(tmp_path, monkeypatch, ChangeAfter600)
    c = report["comparability"]
    assert report["summary"]["llm"]["cache_by_node"]["critic"] == {"miss": 1, "hit": 1}   # Q054 hits Q059's new entry
    assert code == 9 and not c["comparable"] and c["evidence_mismatches"] == ["Q059", "Q054"]


def test_a_change_past_what_the_writer_sees_changes_neither_prompt(tmp_path, monkeypatch):
    code, report = _evidence_runs(tmp_path, monkeypatch, ChangePast800)
    c = report["comparability"]
    assert report["summary"]["llm"]["cache_by_node"]["critic"] == {"hit": 2}
    assert code == 0 and c["comparable"] and c["evidence_mismatches"] == []


def test_a_replayed_node_that_misses_makes_the_run_not_comparable(tmp_path, monkeypatch):
    code, report = _evidence_runs(tmp_path, monkeypatch, CriticVisibleChange)
    c = report["comparability"]
    # Q059's critic prompt changed (a miss, then stored); Q054's prompt is the same as Q059's in
    # the fake world, so it hits that new entry: still a run that doesn't count
    assert code == 9 and c["replayed_calls_not_hit"] == {"critic": 1} and not c["comparable"]


# ── Review of the 4.3 build, round 2: a comparable run covers the whole reference ─

def _reference_run(tmp_path, monkeypatch, limit="2"):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    cache, run1 = tmp_path / "c.sqlite", tmp_path / "run1.json"
    argv = ["--index", "v2", "--gold", "dev10", "--limit", limit, "--pause", "0", "--paid",
            "--llm-cache-write", str(cache), "--out", str(run1)]
    assert agent_eval.main(argv, hooks=hooks()) == 0
    return cache, run1


def _variant_argv(cache, run1, out, limit="2"):
    return ["--index", "v2", "--gold", "dev10", "--limit", limit, "--pause", "0", "--paid",
            "--llm-cache", str(cache), "--llm-cache-read", "decomposer,critic,reformulator",
            "--expect-evidence", str(run1), "--out", str(out)]


def test_a_shorter_run_is_refused_before_any_paid_call(tmp_path, monkeypatch):
    cache, run1 = _reference_run(tmp_path, monkeypatch)
    paid = len(FakeChat.calls)
    out = tmp_path / "short.json"
    assert agent_eval.main(_variant_argv(cache, run1, out, limit="1"), hooks=hooks()) == 9
    assert len(FakeChat.calls) == paid and not out.exists()


def test_a_run_that_stops_early_is_not_comparable(tmp_path, monkeypatch, waits):
    cache, run1 = _reference_run(tmp_path, monkeypatch)
    FakeChat.script["synthesizer"] = always(402)                 # fatal: the eval stops after Q059
    out = tmp_path / "stopped.json"
    assert agent_eval.main(_variant_argv(cache, run1, out), hooks=hooks()) == 7
    c = json.loads(out.read_text(encoding="utf-8"))["comparability"]
    assert c["questions_completed"] == 1 and c["missing_questions"] == ["Q054"] and not c["comparable"]


def test_the_full_run_counts_every_replayed_call(tmp_path, monkeypatch):
    cache, run1 = _reference_run(tmp_path, monkeypatch)
    out = tmp_path / "full.json"
    assert agent_eval.main(_variant_argv(cache, run1, out), hooks=hooks()) == 0
    c = json.loads(out.read_text(encoding="utf-8"))["comparability"]
    assert c["comparable"] and c["same_questions_in_order"]
    assert c["replayed_calls_expected"] == c["replayed_calls_hit"] == 4      # 2 decomposer + 2 critic here


def test_fewer_replayed_calls_than_the_reference_is_not_comparable():
    def q(calls):
        return {"id": "Q1", "evidence": {"synthesizer": []}, "llm_calls": [{"node": n, "cache": "hit"} for n in calls]}
    reference = {"questions": [q(["decomposer", "critic", "critic"])], "run": {"run_id": "r"}}
    c = agent_eval.evidence_check([q(["decomposer", "critic"])], reference, {"decomposer", "critic"})
    assert c["replayed_calls_expected"] == 3 and c["replayed_calls_hit"] == 2 and not c["comparable"]
    assert agent_eval.evidence_check([q(["decomposer", "critic", "critic"])], reference, {"decomposer", "critic"})["comparable"]


def test_expect_evidence_needs_the_replayed_nodes():
    with pytest.raises(SystemExit):
        agent_eval.parse_args(["--index", "v2", "--llm-cache", "c", "--expect-evidence", "r.json"])


# ── Plan 4.2 part 2a: grouped citations in the synthesizer ───────────────────

from src.agents import citations, synthesizer  # noqa: E402

A, B, C, OUT = "2401.00001", "2401.00002", "2401.00003", "2999.99999"     # OUT: not in the evidence
EVIDENCE = {"sq": [chunk(A, 1, "a"), chunk(B, 1, "b"), chunk(C, 1, "c")]}


@pytest.mark.parametrize("text, drop, expected", [
    (f"x [{A}, {OUT}, {B}] y", [OUT], f"x [{A}, {B}] y"),                  # only the unsupported ID goes
    (f"x [{OUT}; {A}] y", [OUT], f"x [{A}] y"),
    (f"x [{OUT}] y", [OUT], "x  y"),                                       # nothing left: bracket goes
    (f"x [{OUT}, Table 2] y", [OUT], "x  y"),
    (f"x [{OUT}v2, {A}] y", [OUT], f"x [{A}] y"),                          # versioned
    (f"x [{A};{B}] and [7] y", [OUT], f"x [{A};{B}] and [7] y"),           # untouched, byte for byte
    (f"bare {OUT} stays", [OUT], f"bare {OUT} stays"),
    (f"x [{A}, {B} and {OUT}] y", [OUT], f"x [{A}, {B}] y"),               # "and" joins items (review 2a)
    (f"x [{OUT} and {A}] y", [OUT], f"x [{A}] y"),
    (f"x [{A} & {OUT}] y", [OUT], f"x [{A}] y"),
    (f"x [{A} or {OUT}] y", [OUT], f"x [{A}] y"),                          # no dangling "or" (review 2a)
    (f"x [{A}/{OUT}] y", [OUT], f"x [{A}] y"),                              # an odd joiner: A still kept
])
def test_remove_ids_keeps_the_supported_ids_of_a_group(text, drop, expected):
    assert citations.remove_ids(text, drop) == expected


@pytest.mark.parametrize("inner", [
    "{a}, {b} and {x}", "{x} and {a}, {b}", "{a}; {x}; {b}", "{a} & {x} & {b}", "{a}/{x}", "{x}-{a}",
    "{a} or {x}", "{a}, {x}v2 and {b}", "{x}, Table 2, {a}", "{x}", "{a} and {b}", "{a}, {x} and {x}",
])
def test_remove_ids_never_removes_an_id_it_was_not_given(inner):
    text = "Claim [" + inner.format(a=A, b=B, x=OUT) + "] and [" + C + "]."
    left = citations.cited_ids(citations.remove_ids(text, [OUT]))
    assert left == sorted(set(citations.cited_ids(text)) - {OUT})


def test_the_eval_and_the_synthesizer_share_one_citation_reader():
    text = f"[{A}, {B}] and [{C}v3] but not {OUT}"
    assert agent_eval.inline_citations(text) == citations.cited_ids(text) == [A, B, C]


def test_synthesizer_reads_every_id_of_a_group():
    out = synthesizer._validate_synthesizer_output(
        {"answer": f"Both agree [{A}, {B}]. Also [{C}].", "citations": []}, EVIDENCE)
    assert sorted(out.citations) == [A, B, C]                 # no list: derived from the text, groups included
    out = synthesizer._validate_synthesizer_output(
        {"answer": f"Both agree [{A}, {B}].", "citations": [A]}, EVIDENCE)
    assert sorted(out.citations) == [A, B]                    # B is only in the group, still added


def test_synthesizer_removes_an_unsupported_id_from_a_group_and_keeps_the_rest():
    out = synthesizer._validate_synthesizer_output(
        {"answer": f"Shown [{A}, {OUT}, {B}]. Only [{OUT}].", "citations": [A, B, OUT]}, EVIDENCE)
    assert out.answer == f"Shown [{A}, {B}]. Only ."
    assert sorted(out.citations) == [A, B]
    assert citations.cited_ids(out.answer) == [A, B]          # nothing unsupported left in the text


def test_removing_an_unsupported_id_keeps_a_supported_one_joined_by_and():
    # review of 2a: "[A, B and X]" lost B from the text while the returned list still credited it
    out = synthesizer._validate_synthesizer_output(
        {"answer": f"Shown [{A}, {B} and {OUT}].", "citations": [A, B, OUT]}, EVIDENCE)
    assert out.answer == f"Shown [{A}, {B}]."
    assert sorted(out.citations) == [A, B]
    assert citations.cited_ids(out.answer) == sorted(out.citations)   # the text and the list agree


@pytest.mark.parametrize("answer, group", [
    (f"Spaced [{A} , {B}]. Cut off [{C} . End.", f"[{A} , {B}]"),
    (f"Joined [{A} and {B}]. Cut off [{C} . End.", f"[{A} and {B}]"),   # review of 2a
    (f"Cut off [{C} . Then joined [{A} and {B}].", f"[{A} and {B}]"),  # unclosed before a closed group
])
def test_missing_bracket_repair_only_touches_an_unclosed_bracket(answer, group):
    out = synthesizer._validate_synthesizer_output({"answer": answer, "citations": []}, EVIDENCE)
    assert group in out.answer                                 # the closed group is left whole
    assert f"[{C}] ." in out.answer                            # the unclosed bracket is still repaired
    assert sorted(out.citations) == [A, B, C]
    assert citations.cited_ids(out.answer) == [A, B, C]


def test_missing_bracket_repair_at_the_end_of_the_answer():
    out = synthesizer._validate_synthesizer_output({"answer": f"Shown [{A}] and cut off [{C} .",
                                                    "citations": []}, EVIDENCE)
    assert out.answer.endswith(f"[{C}] .") and sorted(out.citations) == [A, C]


# ── Plan 4.2: the evidence gaps shown to the user ────────────────────────────

def test_the_api_done_event_shows_the_evidence_gaps(monkeypatch):
    import asyncio
    import sys
    from types import SimpleNamespace
    import app as api
    gaps = "Evidence was insufficient for the following aspects: X."
    monkeypatch.setitem(sys.modules, "src.agents.graph", SimpleNamespace(
        run_agent=lambda query, max_iterations: {"answer": "x", "citations": [], "evidence_gaps": gaps}))

    async def events():
        return [e async for e in api.run_agent_streaming("q", 1)]
    done = [json.loads(e.split("data: ", 1)[1]) for e in asyncio.run(events()) if e.startswith("event: done")]
    assert done[0]["evidence_gaps"] == gaps
