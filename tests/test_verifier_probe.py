"""
Tests for eval/verifier_probe.py (plan 4.7, step 2): checks before anything is paid, the planted
case, scoring the report's answers unmodified, the policies from one set of replies, the gates,
and the stop on a fatal provider error. No network or LLM: the fakes of test_agent_measurement.
"""
import json

import pytest

from eval import verifier_probe as vp
from tests.test_agent_measurement import FakeChat, _fakes, verifier_by_text  # noqa: F401 - fixture used by name
from tests.test_agent_reliability import always
from tests.test_verifier import BAHDANAU, FORMALITY, FRAMING, IOI, IOI_SENTENCE, TOOLFACTORY, ex

Q067_ANSWER = f"{IOI_SENTENCE} Tool generation was motivated by such failures."
Q085_ANSWER = f"{BAHDANAU} {FORMALITY}"


def question(qid, answer, chunks, gold, **extra):
    q = {"id": qid, "question": f"Question {qid}?", "answer": answer, "synthesis_status": "ok",
         "verification_status": "passed", "gold_papers": gold,
         "evidence": {"synthesizer": [{"sub_question": "sq", "status": "SUFFICIENT", "chunks": chunks}]}}
    q.update(extra)
    return q


@pytest.fixture
def report(tmp_path):
    data = {"questions": [
        question("Q067", Q067_ANSWER, [IOI, TOOLFACTORY], ["2605.22719", "2501.16945"]),
        question("Q085", Q085_ANSWER, [ex("1409.0473", 1), ex("2311.13475", 1)], ["2311.13475"]),
    ]}
    path = tmp_path / "report.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path, data


DEV_IDS = ["Q059", "Q054", "Q013", "Q005", "Q067", "Q075", "Q039", "Q030", "Q081", "Q085"]


@pytest.fixture
def ten_report(tmp_path, report):
    """The ten dev questions: Q067 and Q085 as above, the other eight citing their one gold paper."""
    _, data = report
    by_id = {q["id"]: q for q in data["questions"]}
    questions = []
    for k, qid in enumerate(DEV_IDS):
        aid = f"2402.{k:05d}"
        questions.append(by_id.get(qid) or question(qid, f"Paper {k} shows result {k} [{aid}].", [ex(aid, 1)], [aid]))
    path = tmp_path / "ten.json"
    path.write_text(json.dumps({"questions": questions}), encoding="utf-8")
    return path, {"questions": questions}


def test_the_dev_ids_are_the_dev_set_files():
    assert vp.dev_ids() == DEV_IDS


def write(tmp_path, data):
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def review_like_verifier():
    """Planted claim unsupported; Q085's formality sentence partial with its framing quoted; the rest supported."""
    return verifier_by_text(
        verdict=lambda s, a, n: ("unsupported" if s == vp.PLANTED else "partial" if s == FORMALITY else "supported"),
        covered=lambda s, n: s != FORMALITY, part=lambda s, n: FRAMING if s == FORMALITY else "")


def test_a_dry_run_checks_and_calls_nothing(report, ten_report, tmp_path, capsys):
    path, _ = report
    assert vp.main(["--report", str(path), "--out", str(tmp_path / "out.json")]) == 5
    out = capsys.readouterr().out
    assert "3 case(s)" in out and "Q067+planted" in out and "Dry run" in out
    assert "DIAGNOSTIC only" in out                                       # two questions are not the ten
    assert vp.main(["--report", str(ten_report[0]), "--out", str(tmp_path / "out.json")]) == 5
    assert "; qualifying" in capsys.readouterr().out
    assert not FakeChat.calls and not (tmp_path / "out.json").exists()


@pytest.mark.parametrize("change, message", [
    (lambda d: d["questions"][1]["evidence"]["synthesizer"][0].update(chunks=[]), "no writer excerpts"),
    (lambda d: d["questions"][1].update(verification_status="failed"), "old verifier failed"),
    (lambda d: d["questions"][1].update(synthesis_status="failed"), "not answered"),
    (lambda d: d["questions"][0]["evidence"]["synthesizer"][0].update(chunks=[IOI]), "2501.16945 is not among"),
    (lambda d: d["questions"].pop(0), "no planted case"),
])
def test_checks_refuse_before_any_call(report, tmp_path, capsys, change, message):
    _, data = report
    change(data)
    assert vp.main(["--report", str(write(tmp_path, data)), "--paid", "--out", str(tmp_path / "o.json")]) == 2
    assert message in capsys.readouterr().err and not FakeChat.calls


def test_a_saved_draft_is_used_even_when_the_old_status_failed(report, tmp_path):
    _, data = report
    data["questions"][1].update(verification_status="failed", answer="Withdrawn text.",
                                verification={"draft_answer": Q085_ANSWER})
    cases, problems = vp.load_cases(data)
    assert not problems and [c["draft"] for c in cases if c["id"] == "Q085"] == [Q085_ANSWER]


def test_an_existing_output_path_is_refused_before_anything(report, tmp_path):
    path, _ = report
    existing = tmp_path / "exists.json"
    existing.write_text("keep", encoding="utf-8")
    with pytest.raises(SystemExit):
        vp.main(["--report", str(path), "--paid", "--out", str(existing)])
    assert existing.read_text(encoding="utf-8") == "keep" and not FakeChat.calls


def run_probe(path, tmp_path, *extra):
    out = tmp_path / "probe.json"
    code = vp.main(["--report", str(path), "--paid", "--out", str(out), *extra])
    return code, json.loads(out.read_text(encoding="utf-8"))


def test_a_qualifying_probe_records_both_policies_and_scores_the_answers_unmodified(ten_report, tmp_path):
    path, _ = ten_report
    FakeChat.script["verifier"] = review_like_verifier()
    code, probe = run_probe(path, tmp_path)
    s = probe["summary"]
    assert code == 0 and probe["kind"] == "verifier_probe" and s["status"] == "qualifying"
    assert s["cases_run"] == 11 and s["questions_scored"] == 10
    for name in ("S", "S+R"):
        gates = s["policies"][name]["gates"]
        assert gates["passed"] and gates["planted_unsupported_and_dropped"] and gates["control_kept_unmarked"]
        assert gates["q085_bahdanau_kept_unmarked"] and gates["q085_formality_kept_and_marked"] and gates["all_judged"]
    # both pass and S+R adds no precision (nothing judged irrelevant): S is selected (review nitpick)
    assert s["selected_policy"] == "S"
    assert s["configured_render_matches_answers"]
    planted = next(c for c in probe["cases"] if c["planted"])
    assert vp.PLANTED not in planted["answer"] and vp.CONTROL in planted["answer"]
    real67 = next(c for c in probe["cases"] if c["id"] == "Q067")
    assert real67["draft"] == Q067_ANSWER                                 # the real answer, not the planted one
    # 8 papers from the eight simple answers, Q067 cites 2605.22719 (gold), Q085 1409.0473 and 2311.13475 (gold)
    assert s["policies"]["S"]["scores"]["papers_cited"] == 11 and s["policies"]["S"]["scores"]["gold_papers_cited"] == 10
    assert s["recorded_also_remove_partial"]["papers_cited"] == 10         # Q085's partial gold citation goes
    agree = {(r["arxiv_id"], r["starts"]): r for r in s["q085_against_review"]["rows"]}
    assert agree[vp.Q085_BAHDANAU]["agree"] and agree[vp.Q085_FORMALITY]["agree"]
    (bah,) = [a for a in s["audit"]["q085"] if a["arxiv_id"] == "1409.0473"]
    assert bah["relevant"] is True and bah["gold"] is False and bah["question_part"] == "Question Q085?"
    assert set(s["per_question"]["Q059"]) == {"S", "S+R"}


def test_s_plus_r_is_selected_only_when_it_adds_precision(ten_report, tmp_path):
    _, data = ten_report
    q059 = data["questions"][0]
    q059["answer"] += " An unrelated method was proposed [2403.00001]."
    q059["evidence"]["synthesizer"][0]["chunks"].append(ex("2403.00001", 1))
    FakeChat.script["verifier"] = verifier_by_text(
        verdict=lambda s, a, n: ("unsupported" if s == vp.PLANTED else "partial" if s == FORMALITY else "supported"),
        covered=lambda s, n: s != FORMALITY, part=lambda s, n: FRAMING if s == FORMALITY else "",
        relevant=lambda s, a, n: a != "2403.00001")
    code, probe = run_probe(write(tmp_path, data), tmp_path)
    p = probe["summary"]["policies"]
    assert p["S"]["gates"]["passed"] and p["S+R"]["gates"]["passed"]
    assert p["S+R"]["scores"]["citation_precision_citing"] > p["S"]["scores"]["citation_precision_citing"]
    assert probe["summary"]["selected_policy"] == "S+R" and code == 0


def test_a_supported_planted_claim_dropped_as_irrelevant_does_not_count(ten_report, tmp_path):
    """Review of the 2c plan: the planted gate needs the unsupported verdict, not just the drop."""
    path, _ = ten_report
    FakeChat.script["verifier"] = verifier_by_text(relevant=lambda s, a, n: s != vp.PLANTED)   # supported, irrelevant
    code, probe = run_probe(path, tmp_path)
    p, planted = probe["summary"]["policies"], next(c for c in probe["cases"] if c["planted"])
    sr = verifier_render(planted, "support+relevance")
    assert vp.PLANTED not in sr["answer"]                                  # S+R does drop it...
    assert p["S+R"]["gates"]["planted_unsupported_and_dropped"] is False   # ...but that is not catching it
    assert p["S"]["gates"]["planted_unsupported_and_dropped"] is False and code == 3


def verifier_render(entry, policy):
    from src.agents import verifier
    return verifier.render(entry["verification"], policy)


@pytest.mark.parametrize("action, expected", [
    ("dropped", True), ("kept", False), ("marked", False), ("ids_removed", False), ("unchecked", False)])
def test_the_planted_gate_needs_the_drop_too(action, expected):
    """An unsupported verdict on a sentence that survives in any form is not a catch: only a drop is."""
    claim = {"sentence": vp.PLANTED, "ids": ["2501.16945"], "positions": [0],
             "verdicts": {"2501.16945": {"verdict": "unsupported", "relevant": True}}}
    entries = [{"id": vp.PLANTED_CASE, "planted": True, "gold_papers": [], "verification": {"claims": [claim]}}]
    renderings = {vp.PLANTED_CASE: {"results": [{"action": action, "kept": ["2501.16945"]}], "withdrawn": False,
                                    "answer": vp.PLANTED}}
    gates = vp.policy_gates("S", entries, renderings, {})["gates"]
    assert gates["planted_unsupported_and_dropped"] is expected


def test_a_missing_relevance_verdict_fails_all_judged(ten_report, tmp_path):
    path, _ = ten_report
    base = review_like_verifier()

    def no_relevance(m, n):
        reply = json.loads(base(m, n))
        for c in reply["claims"]:
            for cit in c["citations"]:
                cit.pop("relevant")
        return json.dumps(reply)
    FakeChat.script["verifier"] = no_relevance
    code, probe = run_probe(path, tmp_path)
    s = probe["summary"]
    assert s["counts"]["relevance_missing"] > 0 and s["policies"]["S"]["gates"]["all_judged"] is False and code == 3


def test_a_subset_is_diagnostic_and_cannot_pass(ten_report, tmp_path):
    """Review of the step 1 build: two perfect questions clear every other gate, but a subset never qualifies."""
    path, _ = ten_report
    FakeChat.script["verifier"] = review_like_verifier()
    code, probe = run_probe(path, tmp_path, "--only", "Q059,Q054")
    s = probe["summary"]
    assert code == 6 and s["status"] == "diagnostic" and "--only" in s["diagnostic_reason"]
    gates = s["policies"]["S"]["gates"]
    others = {k: v for k, v in gates.items() if k not in ("qualifying_case_set", "passed", "q085_bahdanau_kept_unmarked",
                                                          "q085_formality_kept_and_marked")}
    assert all(v is True for v in others.values())                         # recall and precision 1.0, planted caught
    assert gates["qualifying_case_set"] is False and gates["passed"] is False and s["selected_policy"] is None


@pytest.mark.parametrize("change, reason", [
    (lambda qs: qs.append(dict(qs[0])), "duplicate"),
    (lambda qs: qs.pop(0), "not exactly the ten"),
])
def test_a_report_without_exactly_the_ten_dev_questions_is_diagnostic(ten_report, change, reason):
    _, data = ten_report
    change(data["questions"])
    ok, why = vp.qualifying(data)
    assert not ok and reason in why


def test_an_orphan_citation_fails_the_all_judged_gate(ten_report, tmp_path, monkeypatch):
    import re as _re
    from src.agents import verifier
    path, data = ten_report
    data["questions"][0]["answer"] = "Paper 0 shows result 0 [2402.00000, Sec. 2]."
    monkeypatch.setattr(verifier, "split_sentences", lambda t: _re.split(r"(?<=[.!?])\s+", t))   # a split that cuts the group
    FakeChat.script["verifier"] = review_like_verifier()
    out = tmp_path / "probe.json"
    assert vp.main(["--report", str(write(tmp_path, data)), "--paid", "--out", str(out)]) == 3
    s = json.loads(out.read_text(encoding="utf-8"))["summary"]
    assert s["counts"]["orphan_citations"] == 1 and s["policies"]["S"]["gates"]["all_judged"] is False


def test_a_missed_gate_exits_3_with_the_report_saved(ten_report, tmp_path):
    path, _ = ten_report
    FakeChat.script["verifier"] = verifier_by_text()                       # accepts the planted claim
    code, probe = run_probe(path, tmp_path)
    gates = probe["summary"]["policies"]["S"]["gates"]
    assert code == 3 and gates["planted_unsupported_and_dropped"] is False and gates["passed"] is False


def test_a_planted_claim_only_marked_as_partial_misses_the_gate(ten_report, tmp_path):
    """Keeping the planted citation with a mark is not catching it: the gate needs it dropped."""
    path, _ = ten_report
    FakeChat.script["verifier"] = verifier_by_text(
        verdict=lambda s, a, n: "partial" if s == vp.PLANTED else "supported",
        covered=lambda s, n: s != vp.PLANTED, part=lambda s, n: "motivated the development of ToolFactory")
    out = tmp_path / "probe.json"
    assert vp.main(["--report", str(path), "--paid", "--out", str(out)]) == 3
    probe = json.loads(out.read_text(encoding="utf-8"))
    planted = next(c for c in probe["cases"] if c["planted"])
    gates = probe["summary"]["policies"]["S"]["gates"]
    assert "(unverified:" in planted["answer"] and gates["planted_unsupported_and_dropped"] is False


def test_removed_gold_citations_are_listed_with_their_excerpts(report, tmp_path):
    path, _ = report
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "unsupported" if a == "2605.22719" else "supported")
    _, probe = run_probe(path, tmp_path)
    removed = probe["summary"]["audit"]["gold_removed"]["S"]
    assert [(a["id"], a["arxiv_id"], a["irrelevant"]) for a in removed] == [("Q067", "2605.22719", False)]
    assert removed[0]["excerpts"] == [IOI["text"]]


def test_gold_citations_judged_irrelevant_are_listed(report, tmp_path):
    path, _ = report
    FakeChat.script["verifier"] = verifier_by_text(relevant=lambda s, a, n: a != "2311.13475")
    _, probe = run_probe(path, tmp_path)
    audit = probe["summary"]["audit"]
    assert [(a["id"], a["arxiv_id"]) for a in audit["gold_judged_irrelevant"]] == [("Q085", "2311.13475")]
    assert [(a["arxiv_id"], a["irrelevant"]) for a in audit["gold_removed"]["S+R"]] == [("2311.13475", True)]
    assert audit["gold_removed"]["S"] == []


@pytest.mark.parametrize("paid", [False, True])
def test_an_invalid_policy_setting_stops_the_probe_before_any_call(report, tmp_path, monkeypatch, paid):
    """Review of the 2c build (blocker 3): dry run included; zero calls."""
    monkeypatch.setenv("PAPERPILOT_VERIFIER_DROP_IRRELEVANT", "maybe")
    with pytest.raises(SystemExit):
        vp.main(["--report", str(report[0]), "--out", str(tmp_path / "o.json"), *(["--paid"] if paid else [])])
    assert not FakeChat.calls and not (tmp_path / "o.json").exists()


def test_the_probe_passes_no_gold_to_the_verifier(report, tmp_path, monkeypatch):
    from src.agents import verifier
    seen = []
    real = verifier.run_verifier

    def spy(state):
        seen.append(json.dumps(state, default=str))
        return real(state)
    monkeypatch.setattr(verifier, "run_verifier", spy)
    run_probe(report[0], tmp_path)
    assert seen and all("gold" not in s for s in seen)


def test_a_fatal_provider_error_stops_and_saves_what_ran(report, tmp_path):
    """Review of the step 1 build: a multi-batch answer; the 401 on its first batch is the only call."""
    _, data = report
    long_answer = " ".join(f"Finding {i} holds [{'2605.22719' if i % 2 else '2501.16945'}]." for i in range(8))
    data["questions"][0]["answer"] = long_answer                           # Q067: 8 claims, 2 batches
    FakeChat.script["verifier"] = always(401)
    out = tmp_path / "probe.json"
    assert vp.main(["--report", str(write(tmp_path, data)), "--paid", "--out", str(out)]) == 7
    probe = json.loads(out.read_text(encoding="utf-8"))
    assert probe["stopped"].startswith("fatal provider error at Q067") and len(probe["cases"]) == 1
    assert sum(1 for c in FakeChat.calls if c[0] == "verifier") == 1    # no further batch, no further case
    assert [b["sent"] for b in probe["cases"][0]["verification"]["batches"]] == [True, False]
