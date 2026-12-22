"""
Tests for the critic's relation rule (review of Stage C step 2, Q067) and eval/critic_probe.py,
which sends the critic's current prompt on the exact requests an earlier run's critic was sent.
No network, GPU or LLM: the fakes of test_agent_measurement.
"""
import json
import sqlite3

import pytest

from eval import agent_eval, critic_probe
from src.agents import critic, llm_client
from tests.test_agent_measurement import (  # noqa: F401 - the fixtures are used by name
    FakeChat, _fakes, critic_by_text, hooks,
)

BASE = ["--index", "v2", "--gold", "dev10", "--pause", "0", "--paid"]


@pytest.fixture(autouse=True)
def _no_reports_in_eval_results(tmp_path, monkeypatch):
    """A probe run without --out writes to tmp, never to eval/results/ (e.g. under a mutation check)."""
    monkeypatch.setattr(critic_probe, "RESULTS_DIR", tmp_path / "results")


def test_the_critic_needs_evidence_of_a_relation_not_of_each_topic():
    p = critic.SYSTEM_PROMPT
    assert "A relation needs evidence of the relation" in p
    assert "mark \"sufficient\" only if an excerpt states that connection" in p
    assert "Evidence about each thing on its own is insufficient, even if both are present" in p
    assert "name the missing connection in missing_evidence" in p
    for verb in ("motivated", "caused", "explains", "influenced", "enabled", "relates to"):
        assert verb in p
    assert '"sub_question_index"' in p and '"decision"' in p          # the reply format is unchanged


def a_run(tmp_path, monkeypatch, limit="2"):
    """A run whose critic judges everything sufficient, with its requests stored in a cache."""
    monkeypatch.setenv("PAPERPILOT_INDEX", "v2")
    cache, report = tmp_path / "run.sqlite", tmp_path / "run.json"
    assert agent_eval.main(BASE + ["--limit", limit, "--llm-cache-write", str(cache), "--out", str(report)],
                           hooks=hooks()) == 0
    return cache, report


def test_a_dry_run_checks_everything_and_calls_nothing(tmp_path, monkeypatch, capsys):
    cache, report = a_run(tmp_path, monkeypatch)
    before = len(FakeChat.calls)
    assert critic_probe.main(["--report", str(report), "--cache", str(cache)]) == 5
    assert len(FakeChat.calls) == before
    assert "2 stored critic request(s) from round 1" in capsys.readouterr().out


def test_the_probe_sends_the_stored_request_with_the_current_prompt(tmp_path, monkeypatch):
    cache, report = a_run(tmp_path, monkeypatch)
    stored = json.loads(report.read_text(encoding="utf-8"))["questions"][0]
    FakeChat.script["critic"] = critic_by_text(lambda t, n: "insufficient" if t == "What is B?" else "sufficient")
    before = len(FakeChat.calls)
    out = tmp_path / "probe.json"
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(out)]) == 0
    sent = [c for c in FakeChat.calls[before:] if c[0] == "critic"]
    assert len(sent) == 2                                               # one call per question, nothing else
    with sqlite3.connect(cache) as conn:
        (request,) = conn.execute("SELECT request FROM responses WHERE key = ?",
                                  (stored["critic_rounds"][0]["request_key"],)).fetchone()
    assert sent[0][3][0].content == critic.SYSTEM_PROMPT                # the current prompt...
    assert sent[0][3][1].content == json.loads(request)["messages"][-1]["content"]   # ...on the stored request
    result = json.loads(out.read_text(encoding="utf-8"))
    q = result["questions"][0]
    assert q["old"] == {"What is A?": "sufficient", "What is B?": "sufficient"}
    assert {sq: v["decision"] for sq, v in q["new"].items()} == {"What is A?": "sufficient", "What is B?": "insufficient"}
    assert result["summary"]["sufficient_to_insufficient"] == 2 and result["summary"]["sub_questions"] == 4
    assert result["summary"]["unjudged"] == 0 and result["summary"]["errors"] == 0


def test_a_tampered_stored_request_is_refused_unpaid(tmp_path, monkeypatch):
    cache, report = a_run(tmp_path, monkeypatch, limit="1")
    key = json.loads(report.read_text(encoding="utf-8"))["questions"][0]["critic_rounds"][0]["request_key"]
    with sqlite3.connect(cache) as conn:
        (raw,) = conn.execute("SELECT request FROM responses WHERE key = ?", (key,)).fetchone()
        request = json.loads(raw)
        request["messages"][-1]["content"] += " tampered"
        conn.execute("UPDATE responses SET request = ? WHERE key = ?", (json.dumps(request), key))
    before = len(FakeChat.calls)
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid"]) == 2
    assert len(FakeChat.calls) == before


def test_other_critic_settings_are_refused_unpaid(tmp_path, monkeypatch):
    cache, report = a_run(tmp_path, monkeypatch, limit="1")
    monkeypatch.setattr(critic, "CRITIC_MAX_TOKENS", 2048)
    before = len(FakeChat.calls)
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid"]) == 2
    assert len(FakeChat.calls) == before


def test_a_report_without_the_round_or_its_request_is_refused(tmp_path, monkeypatch):
    cache, report = a_run(tmp_path, monkeypatch, limit="1")
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--round", "2"]) == 2
    data = json.loads(report.read_text(encoding="utf-8"))
    data["questions"][0]["critic_rounds"][0]["judged"] = ["What is A?"]       # not what the request holds
    report.write_text(json.dumps(data), encoding="utf-8")
    assert critic_probe.main(["--report", str(report), "--cache", str(cache)]) == 2


def test_the_probes_cache_is_off(tmp_path, monkeypatch):
    cache, report = a_run(tmp_path, monkeypatch, limit="1")
    rows = sqlite3.connect(cache).execute("SELECT COUNT(*) FROM responses").fetchone()[0]
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid",
                              "--out", str(tmp_path / "p.json")]) == 0
    assert llm_client._cache is None
    assert sqlite3.connect(cache).execute("SELECT COUNT(*) FROM responses").fetchone()[0] == rows


def test_the_probe_uses_the_prompt_of_today_not_the_runs(tmp_path, monkeypatch):
    """The run's prompt and the current one differ (as for run 1 and the relation rule)."""
    cache, report = a_run(tmp_path, monkeypatch, limit="1")
    new_prompt = critic.SYSTEM_PROMPT + "\n7. A rule added after the run."
    monkeypatch.setattr(critic, "SYSTEM_PROMPT", new_prompt)
    monkeypatch.setitem(FakeChat.PROMPTS, new_prompt, "critic")
    before = len(FakeChat.calls)
    out = tmp_path / "probe.json"
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(out)]) == 0
    (call,) = [c for c in FakeChat.calls[before:] if c[0] == "critic"]
    assert call[3][0].content == new_prompt
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["prompt_new"] != result["prompt_old"][0]
    q = result["questions"][0]
    assert q["request_key_new"] != q["request_key_old"]


def test_the_probe_sends_the_chosen_rounds_request(tmp_path, monkeypatch):
    FakeChat.script["critic"] = critic_by_text(lambda t, n: "insufficient" if t == "What is B?" and n == 0 else "sufficient")
    cache, report = a_run(tmp_path, monkeypatch, limit="1")
    rounds = json.loads(report.read_text(encoding="utf-8"))["questions"][0]["critic_rounds"]
    assert [r["judged"] for r in rounds] == [["What is A?", "What is B?"], ["What is B?"]]
    FakeChat.script["critic"] = critic_by_text(lambda t, n: "sufficient")
    for round_no, judged in ((1, ["What is A?", "What is B?"]), (2, ["What is B?"])):
        before = len(FakeChat.calls)
        out = tmp_path / f"probe{round_no}.json"
        assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid",
                                  "--round", str(round_no), "--out", str(out)]) == 0
        (call,) = [c for c in FakeChat.calls[before:] if c[0] == "critic"]
        assert critic_probe.SENT.findall(call[3][1].content) == [(str(i), t) for i, t in enumerate(judged)]
        q = json.loads(out.read_text(encoding="utf-8"))["questions"][0]
        assert q["round"] == round_no and q["old"]["What is B?"] == ("insufficient" if round_no == 1 else "sufficient")


# ── Review of step 2b: missing verdicts, fatal errors, the output path ────────

def test_a_missing_or_invalid_verdict_is_unjudged_not_a_flip(tmp_path, monkeypatch):
    """The critic defaults an unjudged sub-question to insufficient; the probe must not count that as the rule's doing."""
    cache, report = a_run(tmp_path, monkeypatch)                        # old: all 4 sufficient

    def reply(m, n):
        a = {"sub_question_index": 0, "decision": "sufficient", "reason": "ok", "missing_evidence": []}
        b = {"sub_question_index": 1, "decision": "maybe", "reason": "?", "missing_evidence": []}
        return json.dumps({"results": [a] if n % 2 == 0 else [a, b]})  # Q1 omits B; Q2 gives B an invalid decision
    FakeChat.script["critic"] = reply
    out = tmp_path / "probe.json"
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(out)]) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    for q in result["questions"]:
        assert set(q["new"]) == {"What is A?"} and q["unjudged"] == ["What is B?"]
    s = result["summary"]
    assert s["sufficient_to_insufficient"] == 0 and s["insufficient_to_sufficient"] == 0
    assert (s["sub_questions"], s["judged"], s["unjudged"], s["failed"], s["not_sent"]) == (4, 2, 2, 0, 0)
    assert (s["sufficient_old"], s["sufficient_old_judged"], s["sufficient_new"]) == (4, 2, 2)


def test_a_failed_reply_is_counted_apart_and_the_probe_goes_on(tmp_path, monkeypatch):
    cache, report = a_run(tmp_path, monkeypatch)
    FakeChat.script["critic"] = lambda m, n: "not json" if n % 2 == 0 else critic_by_text(lambda t, k: "insufficient")(m, n)
    out = tmp_path / "probe.json"
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(out)]) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["stopped"] is None and "error" in result["questions"][0] and "new" not in result["questions"][0]
    s = result["summary"]
    assert (s["questions_sent"], s["errors"], s["judged"], s["failed"], s["unjudged"]) == (2, 1, 2, 2, 0)
    assert s["sufficient_to_insufficient"] == 2                         # Q2's two, not Q1's failed two


@pytest.mark.parametrize("status", [401, 402, 403])
def test_a_fatal_provider_error_stops_the_probe_and_saves_what_ran(tmp_path, monkeypatch, status):
    from tests.test_agent_reliability import HTTPError
    cache, report = a_run(tmp_path, monkeypatch, limit="3")
    start = sum(1 for c in FakeChat.calls if c[0] == "critic")         # n counts the run's critic calls too

    def reply(m, n):
        if n - start >= 1:
            raise HTTPError(status)
        return critic_by_text(lambda t, k: "sufficient")(m, n)
    FakeChat.script["critic"] = reply
    monkeypatch.setattr(llm_client, "_sleep", lambda s: None)
    before = len(FakeChat.calls)
    out = tmp_path / "probe.json"
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(out)]) == 7
    assert len([c for c in FakeChat.calls[before:] if c[0] == "critic"]) == 2      # Q1, then Q2's one try; Q3 never
    result = json.loads(out.read_text(encoding="utf-8"))
    assert str(status) in result["stopped"] and result["stopped"].startswith(f"fatal provider error at {result['questions'][1]['id']}")
    assert [("new" in q, "error" in q) for q in result["questions"]] == [(True, False), (False, True)]
    s = result["summary"]
    assert (s["questions"], s["questions_sent"], s["sub_questions"], s["judged"], s["failed"], s["not_sent"]) == (3, 2, 6, 2, 2, 2)


def test_the_output_path_is_refused_before_anything_is_called(tmp_path, monkeypatch):
    cache, report = a_run(tmp_path, monkeypatch, limit="1")
    taken = tmp_path / "taken.json"
    taken.write_text("keep me", encoding="utf-8")
    before = len(FakeChat.calls)
    with pytest.raises(SystemExit, match="refusing to overwrite"):
        critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(taken)])
    assert len(FakeChat.calls) == before and taken.read_text(encoding="utf-8") == "keep me"
    frozen = critic_probe.check_output.__globals__["FROZEN_DIR"] / "probe.json"
    with pytest.raises(SystemExit, match="frozen baseline"):
        critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(frozen)])
    assert len(FakeChat.calls) == before and not frozen.exists()


def test_a_path_that_appears_during_the_probe_is_kept_and_the_report_goes_beside_it(tmp_path, monkeypatch):
    cache, report = a_run(tmp_path, monkeypatch, limit="1")
    out = tmp_path / "probe.json"
    real = FakeChat.script["critic"]

    def reply(m, n):
        out.write_text("appeared", encoding="utf-8")                   # e.g. another run finished meanwhile
        return real(m, n)
    FakeChat.script["critic"] = reply
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(out)]) == 4
    assert out.read_text(encoding="utf-8") == "appeared"
    (other,) = [p for p in tmp_path.glob("probe.*.json")]
    assert json.loads(other.read_text(encoding="utf-8"))["kind"] == "critic_probe"


# ── Review of the probe: comparing with an earlier probe (--baseline) ────────────

def a_baseline(tmp_path, monkeypatch, decide):
    """A run (all sufficient), then a probe of it whose critic decides by `decide`: the baseline."""
    cache, report = a_run(tmp_path, monkeypatch)
    FakeChat.script["critic"] = critic_by_text(decide)
    base = tmp_path / "base.json"
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(base)]) == 0
    return cache, report, base


def test_a_baseline_probe_gives_the_old_verdicts(tmp_path, monkeypatch):
    cache, report, base = a_baseline(tmp_path, monkeypatch,
                                     lambda t, n: "insufficient" if t == "What is B?" else "sufficient")
    FakeChat.script["critic"] = critic_by_text(lambda t, n: "sufficient")
    out = tmp_path / "again.json"
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid",
                              "--baseline", str(base), "--out", str(out)]) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["baseline"] == str(base)
    for q in result["questions"]:
        assert q["old"] == {"What is A?": "sufficient", "What is B?": "insufficient"}     # the baseline's, not the run's
    s = result["summary"]
    assert (s["sufficient_old"], s["insufficient_to_sufficient"], s["sufficient_to_insufficient"]) == (2, 2, 0)


@pytest.mark.parametrize("spoil", ["prompt", "request", "unjudged", "round", "kind", "message"])
def test_a_baseline_of_other_requests_prompt_or_message_is_refused_unpaid(tmp_path, monkeypatch, spoil, capsys):
    """'message': a baseline that sent something other than the stored message shares the source
    request key; its own request key shows it (review nitpick of the context change)."""
    cache, report, base = a_baseline(tmp_path, monkeypatch, lambda t, n: "sufficient")
    data = json.loads(base.read_text(encoding="utf-8"))
    if spoil == "prompt":
        data["prompt_new"] = "0" * 16
    elif spoil == "request":
        data["questions"][0]["request_key_old"] = "f" * 64
    elif spoil == "unjudged":
        data["questions"][1]["new"].pop("What is B?")
    elif spoil == "round":
        data["round"] = 2
    elif spoil == "kind":
        data["kind"] = "agent_eval"
    else:
        data["questions"][0]["request_key_new"] = "e" * 64
    base.write_text(json.dumps(data), encoding="utf-8")
    before = len(FakeChat.calls)
    assert critic_probe.main(["--report", str(report), "--cache", str(cache), "--paid", "--baseline", str(base)]) == 2
    assert len(FakeChat.calls) == before
    if spoil == "message":
        assert "did not send the stored message unchanged" in capsys.readouterr().err


def test_the_cost_total_sums_the_calls_and_rounds_once():
    items = [{"id": f"Q{i}", "sent": ["a"], "old": {"a": "sufficient"}} for i in range(2)]
    entries = [{"id": f"Q{i}", "sent": ["a"], "new": {"a": {"decision": "sufficient"}}, "unjudged": [],
                "llm_calls": [{"cost": 0.0000004}], "cost_usd": 0.0} for i in range(2)]
    assert critic_probe.summarize(entries, items)["cost_usd"] == 0.000001          # not 0.0 + 0.0
