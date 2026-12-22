"""
Tests for Phase 4 Stage C, step 1: plan 4.6 (a repeat round searches only the reformulated
sub-questions), plan 4.5 (the critic sees exactly the writer's excerpts; a sufficient verdict
carries over while its excerpts are unchanged; the loop stops after a complete repeat round that
turned nothing sufficient, never after an incomplete one) and the eval's replay controls for
step 2 (required hits on read nodes, the decomposition check). No network, GPU or LLM: the fakes
of test_agent_measurement.
"""
import json
import re
import shutil

import pytest

from eval import agent_eval
from src.agents import critic, graph, llm_client, retriever_node, synthesizer
from tests.test_agent_measurement import (  # noqa: F401 - the fixtures are used by name
    FakeChat, FakeRetriever, _fakes, chunk, critic_by_text, evidence_world, hooks,
)
from tests.test_agent_reliability import always


def critic_prompts():
    return [c[3][1].content for c in FakeChat.calls if c[0] == "critic"]


def sent(prompt):
    """The sub-questions a critic prompt asks about, in order."""
    return [text for _, text in re.findall(r"^\[(\d+)\] Sub-question: (.*)$", prompt, re.M)]


# ── 4.6: a repeat round searches only what was reformulated ──────────────────

def test_a_repeat_round_searches_only_the_reformulated_sub_questions(monkeypatch):
    r = FakeRetriever()
    monkeypatch.setattr(retriever_node, "_retriever_instance", r)
    a_chunks, b_chunks = [chunk("2401.00001", 1, "a")], [chunk("2401.00002", 2, "b")]
    out = retriever_node.run_retriever_node({
        "sub_questions": ["What is A?", "What is B?"], "retrieval_iterations": 1,
        "reformulated_queries": {"What is B?": "B in detail"},
        "retrieved_chunks": {"What is A?": a_chunks, "What is B?": b_chunks}, "reasoning_trace": []})
    assert r.queries == ["B in detail"]                                  # A was not searched again
    assert out["retrieved_chunks"]["What is A?"] is a_chunks              # ...and its chunks are untouched
    assert out["retrieval_iterations"] == 2


def test_the_first_round_searches_every_sub_question(monkeypatch):
    r = FakeRetriever()
    monkeypatch.setattr(retriever_node, "_retriever_instance", r)
    retriever_node.run_retriever_node({"sub_questions": ["What is A?", "What is B?"], "retrieval_iterations": 0,
                                       "reasoning_trace": []})
    assert r.queries == ["What is A?", "What is B?"]


# ── 4.5a: the critic sees the writer's excerpts ──────────────────────────────

def test_the_critic_sees_exactly_the_writers_excerpts():
    """A world that hits the 6-per-sub-question and the 20-in-all limits."""
    sqs, retrieved, _ = evidence_world()
    sqs = sqs + ["sub-question 5"]
    retrieved["sub-question 5"] = [chunk("2406.00001", 1, "late")]
    critic.run_critic({"sub_questions": sqs, "retrieved_chunks": retrieved, "retrieval_iterations": 1,
                       "current_iteration": 0, "reasoning_trace": []})
    (prompt,) = critic_prompts()
    groups = synthesizer._select_synthesis_evidence(sqs, retrieved, {})
    shown = [c for g in groups for c in g["chunks"]]
    assert len(shown) == 20 and prompt.count("\nText: ") == 20             # the writer's 20, no more
    for c in shown:
        assert synthesizer.render_excerpt(c) in prompt                     # each exactly as the writer sees it
    assert "x" * 800 + "..." in prompt and "x" * 801 not in prompt        # cut at 800, as for the writer
    assert sent(prompt) == sqs
    assert "[2] Sub-question: sub-question 2\nNo excerpts for this sub-question." in prompt
    assert "metadata only" not in prompt and "RRF:" not in prompt          # the old title lists are gone


# ── 4.5b: carried verdicts, and the 20-excerpt cap across rounds ─────────────

def cap_world(first=4):
    """4 sub-questions; with q0 holding 4 chunks the cap leaves q3 4 excerpts, with 6 only 2."""
    sqs = ["q0", "q1", "q2", "q3"]
    world = {sq: [chunk(f"250{k}.000{j:02d}", j, f"{sq} text {j}") for j in range(first if k == 0 else 6)]
             for k, sq in enumerate(sqs)}
    return sqs, world


def first_round(sqs, world):
    FakeChat.script["critic"] = critic_by_text(lambda t, n: "insufficient" if t == "q0" and n == 0 else "sufficient")
    return critic.run_critic({"sub_questions": sqs, "retrieved_chunks": world, "retrieval_iterations": 1,
                              "current_iteration": 0, "max_iterations": 2, "reasoning_trace": []})


def test_a_sufficient_verdict_carries_over_while_its_excerpts_are_unchanged():
    sqs, world = cap_world()
    s1 = first_round(sqs, world)
    assert sent(critic_prompts()[0]) == sqs
    s2 = critic.run_critic({**s1, "retrieval_iterations": 2, "current_iteration": 1})
    assert sent(critic_prompts()[1]) == ["q0"]                              # q1-q3 carried, not sent
    assert s2["reasoning_trace"][-1]["carried"] == ["q1", "q2", "q3"]
    assert s2["critic_decision"] == "sufficient" and s2["critic_upgrades"] == 1 and s2["critic_complete"] is True


def test_a_carried_verdict_is_judged_again_when_the_cap_shrinks_its_excerpts():
    """q0 gains chunks (a merge); q3's own chunks are untouched, but the cap now leaves it fewer excerpts."""
    sqs, world = cap_world()
    s1 = first_round(sqs, world)
    grown = {**world, "q0": cap_world(first=6)[1]["q0"]}
    assert [len(synthesizer.writer_slices(sqs, w)["q3"]) for w in (world, grown)] == [4, 2]
    assert grown["q3"] is world["q3"]
    critic.run_critic({**s1, "retrieved_chunks": grown, "retrieval_iterations": 2, "current_iteration": 1})
    assert sent(critic_prompts()[1]) == ["q0", "q3"]                       # q3 judged again, q1 and q2 carried


def test_a_carried_verdict_is_judged_again_when_an_excerpts_text_changes():
    sqs, world = cap_world()
    s1 = first_round(sqs, world)
    changed = dict(world)
    changed["q1"] = [chunk(c.arxiv_id, j, "new text" if j == 0 else c.text) for j, c in enumerate(world["q1"])]
    assert [c.chunk_id for c in changed["q1"]] == [c.chunk_id for c in world["q1"]]   # same IDs, new text
    critic.run_critic({**s1, "retrieved_chunks": changed, "retrieval_iterations": 2, "current_iteration": 1})
    assert sent(critic_prompts()[1]) == ["q0", "q1"]


# ── 4.5c: the stop rule ──────────────────────────────────────────────────────

THREE = ["A?", "B?", "C?"]


def two_rounds(second_reply, max_iterations=2):
    """Round 1: A sufficient, B and C insufficient (complete). Round 2: second_reply judges B and C."""
    FakeChat.script["critic"] = critic_by_text(lambda t, n: "sufficient" if t == "A?" else "insufficient")
    world = {sq: [chunk(f"2401.0000{k + 1}", k + 1, sq.lower())] for k, sq in enumerate(THREE)}
    s1 = critic.run_critic({"sub_questions": THREE, "retrieved_chunks": world, "retrieval_iterations": 1,
                            "current_iteration": 0, "max_iterations": max_iterations, "reasoning_trace": []})
    FakeChat.script["critic"] = second_reply
    s2 = critic.run_critic({**s1, "retrieval_iterations": 2, "current_iteration": 1})
    return s1, s2


def test_round_one_never_stops_on_no_progress():
    s1, _ = two_rounds(critic_by_text(lambda t, n: "insufficient"))
    assert s1["critic_complete"] is True and s1["critic_upgrades"] == 0
    assert graph.route_after_critic(s1) == "reformulator"


def test_a_complete_repeat_round_with_no_upgrade_goes_to_the_writer():
    _, s2 = two_rounds(critic_by_text(lambda t, n: "insufficient"))
    assert sent(critic_prompts()[1]) == ["B?", "C?"]
    assert s2["critic_complete"] is True and s2["critic_upgrades"] == 0
    assert graph.route_after_critic(s2) == "synthesizer"


def test_a_repeat_round_with_an_upgrade_keeps_going():
    _, s2 = two_rounds(critic_by_text(lambda t, n: "sufficient" if t == "B?" else "insufficient"))
    assert s2["critic_complete"] is True and s2["critic_upgrades"] == 1 and s2["critic_decision"] == "insufficient"
    assert graph.route_after_critic(s2) == "reformulator"


def no_results(m, n):
    return json.dumps({"results": []})


def invalid_decision(m, n):
    return json.dumps({"results": [{"sub_question_index": 0, "decision": "maybe", "reason": "?"},
                                   {"sub_question_index": 1, "decision": "insufficient", "reason": "thin"}]})


def missing_decision(m, n):
    return json.dumps({"results": [{"sub_question_index": 0, "reason": "no decision"},
                                   {"sub_question_index": 1, "decision": "insufficient", "reason": "thin"}]})


def missing_index(m, n):
    return json.dumps({"results": [{"sub_question_index": 1, "decision": "insufficient", "reason": "thin"}]})


@pytest.mark.parametrize("reply, kind", [(always(503), "fallback"), (no_results, "partial"),
                                         (missing_index, "partial"), (invalid_decision, "partial"),
                                         (missing_decision, "partial")])
def test_an_incomplete_repeat_round_keeps_carried_verdicts_and_follows_the_usual_path(reply, kind):
    _, s2 = two_rounds(reply)
    assert s2["critic_complete"] is False
    assert s2["critic_results"]["A?"]["decision"] == "sufficient"         # the carried verdict survives
    assert s2["critic_results"]["B?"]["decision"] == "insufficient"       # B defaulted (or judged) insufficient
    assert [d["kind"] for d in s2["degraded"]] == [kind]
    assert graph.route_after_critic(s2) == "reformulator"                 # no early stop: within the budget...
    assert graph.route_after_critic({**s2, "current_iteration": 2}) == "synthesizer"   # ...and at the budget


def test_the_loop_stops_after_one_repeat_round_without_progress():
    FakeChat.script["critic"] = critic_by_text(lambda t, n: "insufficient" if t == "What is B?" else "sufficient")
    with llm_client.track_usage() as calls:
        result = graph.run_agent("Compare A and B")
    assert result["iterations_used"] == 1                                 # before plan 4.5: 2, the budget
    assert [c["node"] for c in calls] == ["decomposer", "critic", "reformulator", "critic", "synthesizer", "verifier"]
    assert [sent(p) for p in critic_prompts()] == [["What is A?", "What is B?"], ["What is B?"]]
    assert "What is B?" in result["evidence_gaps"]


# ── Step 2's replay controls: required hits, the decomposition check ─────────

BASE = ["--index", "v2", "--gold", "dev10", "--pause", "0", "--paid"]


def reference_run(tmp_path, monkeypatch, limit="2"):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    cache, ref = tmp_path / "step5.sqlite", tmp_path / "step5.json"
    assert agent_eval.main(BASE + ["--limit", limit, "--llm-cache-write", str(cache), "--out", str(ref)],
                           hooks=hooks()) == 0
    return cache, ref


def fresh_copy(cache, tmp_path, name):
    copy = tmp_path / name
    shutil.copy(cache, copy)
    return copy


def test_a_run_from_the_reference_decomposition_counts(tmp_path, monkeypatch):
    cache, ref = reference_run(tmp_path, monkeypatch)
    out = tmp_path / "run1.json"
    argv = BASE + ["--limit", "2", "--llm-cache", str(fresh_copy(cache, tmp_path, "copy1.sqlite")),
                   "--llm-cache-read", "decomposer", "--llm-cache-require-hits",
                   "--expect-decomposition", str(ref), "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    d = report["decomposition"]
    assert d["counts"] and d["same_questions_in_order"] and d["questions_same_sub_questions"] == 2
    assert d["decomposer_not_one_hit"] == [] and d["cache_hits_outside_decomposer"] == {}
    by_node = report["summary"]["llm"]["cache_by_node"]
    assert by_node["decomposer"] == {"hit": 2} and by_node["critic"] == {"write": 2}   # the rest live
    assert report["run"]["llm_cache"]["mode"] == "read-write, read nodes must hit"


def test_a_read_node_miss_stops_before_that_request_is_paid(tmp_path, monkeypatch):
    cache, _ = reference_run(tmp_path, monkeypatch, limit="1")          # holds Q059's decomposition only
    paid = len(FakeChat.calls)
    out = tmp_path / "run.json"
    argv = BASE + ["--limit", "2", "--llm-cache", str(fresh_copy(cache, tmp_path, "copy.sqlite")),
                   "--llm-cache-read", "decomposer", "--llm-cache-require-hits", "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 6 and not out.exists()
    nodes = [c[0] for c in FakeChat.calls[paid:]]
    assert "decomposer" not in nodes                                     # Q054's decomposer was never sent
    assert nodes == ["critic", "synthesizer", "verifier"]                # Q059 ran live after its hit (paid)
    partial = out.with_name(out.name + ".partial.jsonl")
    assert [json.loads(line)["id"] for line in partial.read_text(encoding="utf-8").splitlines()] == ["Q059"]


def test_without_required_hits_a_read_node_miss_goes_live(tmp_path, monkeypatch):
    """The hazard the flag closes: --llm-cache-read alone pays for a missed decomposition."""
    cache, _ = reference_run(tmp_path, monkeypatch, limit="1")
    out = tmp_path / "run.json"
    argv = BASE + ["--limit", "2", "--llm-cache", str(fresh_copy(cache, tmp_path, "copy.sqlite")),
                   "--llm-cache-read", "decomposer", "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 0
    by_node = json.loads(out.read_text(encoding="utf-8"))["summary"]["llm"]["cache_by_node"]
    assert by_node["decomposer"] == {"hit": 1, "miss": 1}


def test_other_questions_than_the_reference_are_refused_before_any_paid_call(tmp_path, monkeypatch):
    cache, ref = reference_run(tmp_path, monkeypatch, limit="1")
    paid = len(FakeChat.calls)
    out = tmp_path / "run.json"
    argv = BASE + ["--limit", "2", "--llm-cache", str(fresh_copy(cache, tmp_path, "copy.sqlite")),
                   "--llm-cache-read", "decomposer", "--llm-cache-require-hits",
                   "--expect-decomposition", str(ref), "--out", str(out)]
    assert agent_eval.main(argv, hooks=hooks()) == 9
    assert len(FakeChat.calls) == paid and not out.exists()


def q(qid, sqs, calls):
    return {"id": qid, "sub_questions": sqs, "llm_calls": [{"node": n, "cache": c} for n, c in calls]}


GOOD = [q("Q1", ["a", "b"], [("decomposer", "hit"), ("critic", "write")]), q("Q2", ["c"], [("decomposer", "hit")])]
REFERENCE = {"questions": [q("Q1", ["a", "b"], []), q("Q2", ["c"], [])], "run": {"run_id": "r"}}


@pytest.mark.parametrize("records", [
    [q("Q1", ["a", "x"], [("decomposer", "hit")]), GOOD[1]],              # other sub-questions
    [q("Q1", ["b", "a"], [("decomposer", "hit")]), GOOD[1]],              # same ones, other order
    [q("Q1", ["a", "b"], [("decomposer", "miss")]), GOOD[1]],             # decomposed live
    [q("Q1", ["a", "b"], [("decomposer", "hit"), ("decomposer", "hit")]), GOOD[1]],   # two calls
    [q("Q1", ["a", "b"], []), GOOD[1]],                                   # no decomposer call
    [q("Q1", ["a", "b"], [("decomposer", "hit"), ("critic", "hit")]), GOOD[1]],       # a hit downstream
    [GOOD[0]],                                                            # a question missing
    [GOOD[1], GOOD[0]],                                                   # other order
])
def test_the_decomposition_check_flags_each_way_a_run_can_differ(records):
    assert agent_eval.decomposition_check(GOOD, REFERENCE)["counts"]
    assert not agent_eval.decomposition_check(records, REFERENCE)["counts"]


def test_the_replay_controls_need_their_read_nodes():
    with pytest.raises(SystemExit):
        agent_eval.parse_args(["--index", "v2", "--llm-cache", "c", "--llm-cache-require-hits"])
    with pytest.raises(SystemExit):
        agent_eval.parse_args(["--index", "v2", "--llm-cache", "c", "--llm-cache-read", "critic",
                               "--expect-decomposition", "r.json"])
    with pytest.raises(ValueError):
        llm_client.LLMCache("unused.sqlite", require_hits=True)
    with pytest.raises(ValueError):
        llm_client.LLMCache("unused.sqlite", read_nodes={"decomposer"}, replay=True, require_hits=True)


# ── Review of step 1: only unambiguous verdicts count ────────────────────────

@pytest.mark.parametrize("index", [1.7, True, -1, 2, "1.5", None, [1], "\u00b2", "\u0661"])
def test_a_malformed_index_fills_no_slot(index):
    parsed = {"results": [{"sub_question_index": 0, "decision": "insufficient"},
                          {"sub_question_index": index, "decision": "insufficient"}]}
    assert critic._unjudged(parsed, ["B?", "C?"]) == [1]


def test_a_digit_string_index_counts():
    parsed = {"results": [{"sub_question_index": 0, "decision": "insufficient"},
                          {"sub_question_index": "1", "decision": "insufficient"}]}
    assert critic._unjudged(parsed, ["B?", "C?"]) == []


def test_conflicting_duplicates_are_dropped_and_identical_ones_kept():
    conflicting = {"results": [{"sub_question_index": 0, "decision": "insufficient"},
                               {"sub_question_index": 0, "decision": "sufficient"},
                               {"sub_question_index": 1, "decision": "insufficient"}]}
    assert critic._unjudged(conflicting, ["B?", "C?"]) == [0]
    identical = {"results": [{"sub_question_index": 0, "decision": "insufficient", "reason": "first"},
                             {"sub_question_index": 0, "decision": "insufficient", "reason": "second"},
                             {"sub_question_index": 1, "decision": "insufficient"}]}
    assert critic._unjudged(identical, ["B?", "C?"]) == []
    assert critic._validate_critic_output(identical, ["B?", "C?"]).results["B?"].reason == "first"


def reply(results):
    return lambda m, n: json.dumps({"results": results})


@pytest.mark.parametrize("results", [
    [{"sub_question_index": 0, "decision": "insufficient"}, {"sub_question_index": 1.7, "decision": "insufficient"}],
    [{"sub_question_index": 0, "decision": "insufficient"}, {"sub_question_index": True, "decision": "insufficient"}],
    [{"sub_question_index": 0, "decision": "insufficient"}, {"sub_question_index": 0, "decision": "sufficient"},
     {"sub_question_index": 1, "decision": "insufficient"}],
])
def test_a_malformed_or_conflicting_reply_cannot_trigger_the_no_progress_stop(results):
    """Each of these looked complete before the review (1.7 and True read as 1; the last duplicate won)."""
    _, s2 = two_rounds(reply(results))
    assert s2["critic_complete"] is False and [d["kind"] for d in s2["degraded"]] == ["partial"]
    assert graph.route_after_critic(s2) == "reformulator"


def test_identical_duplicates_still_make_a_complete_round():
    _, s2 = two_rounds(reply([{"sub_question_index": 0, "decision": "insufficient"},
                              {"sub_question_index": 0, "decision": "insufficient"},
                              {"sub_question_index": 1, "decision": "insufficient"}]))
    assert s2["critic_complete"] is True and graph.route_after_critic(s2) == "synthesizer"


# ── Review of step 1: the report keeps every round's verdicts ────────────────

def test_the_report_keeps_each_rounds_verdicts_and_their_requests(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    FakeChat.script["critic"] = critic_by_text(
        lambda t, n: "insufficient" if t == "What is B?" and n == 0 else "sufficient")
    out = tmp_path / "r.json"
    assert agent_eval.main(BASE + ["--limit", "1", "--out", str(out)], hooks=hooks()) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    (record,) = report["questions"]
    r1, r2 = record["critic_rounds"]
    assert (r1["round"], r1["judged"], r1["carried"]) == (1, ["What is A?", "What is B?"], [])
    assert {sq: v["decision"] for sq, v in r1["per_question_results"].items()} == \
        {"What is A?": "sufficient", "What is B?": "insufficient"}
    assert (r2["round"], r2["judged"], r2["carried"]) == (2, ["What is B?"], ["What is A?"])
    assert r2["per_question_results"]["What is A?"]["carried"] is True
    assert r1["evidence"]["What is A?"]["chunk_ids"] == ["2401.00001::p1"]          # what it was judged on
    assert r1["evidence"]["What is B?"]["evidence_key"] == r2["evidence"]["What is B?"]["evidence_key"]
    critic_keys = [c["request_key"] for c in record["llm_calls"] if c["node"] == "critic"]
    assert [r1["request_key"], r2["request_key"]] == critic_keys                   # linked to the ledger
    assert report["summary"]["critic"] == {
        "questions": 1, "round1_sufficient": 1, "round1_sub_questions": 2, "rounds_per_question": {"2": 1},
        "questions_with_at_most_1_repeat_round": 1, "incomplete_rounds": 0}
    assert agent_eval.rescore(out)["summary"]["critic"] == report["summary"]["critic"]   # survives a re-score


def test_the_report_keeps_a_repeated_requests_second_verdict_which_the_cache_does_not(tmp_path, monkeypatch):
    """Rounds 2 and 3 send the same request (B alone, same excerpts) and get different replies."""
    import sqlite3
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")

    def script(m, n):
        results = []
        for i, text in enumerate(sent(m[1].content)):
            decision = "sufficient" if text == "What is A?" or n == 2 else "insufficient" if n == 0 else "maybe"
            results.append({"sub_question_index": i, "decision": decision, "reason": f"round {n + 1}"})
        return json.dumps({"results": results})
    FakeChat.script["critic"] = script
    cache, out = tmp_path / "c.sqlite", tmp_path / "r.json"
    assert agent_eval.main(BASE + ["--limit", "1", "--llm-cache-write", str(cache), "--out", str(out)],
                           hooks=hooks()) == 0
    (record,) = json.loads(out.read_text(encoding="utf-8"))["questions"]
    r1, r2, r3 = record["critic_rounds"]
    assert r2["request_key"] == r3["request_key"]                                   # the same request, twice live
    assert r2["complete"] is False and r2["per_question_results"]["What is B?"]["reason"] == "round 2"
    assert r3["complete"] is True and r3["per_question_results"]["What is B?"]["decision"] == "sufficient"
    with sqlite3.connect(cache) as conn:
        (stored,) = conn.execute("SELECT response FROM responses WHERE key = ?", (r3["request_key"],)).fetchone()
    assert '"maybe"' in json.loads(stored)["content"]                              # the cache kept round 2's reply only
