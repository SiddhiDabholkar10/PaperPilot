"""
Tests for plan 4.7 step 2d: the writer's citation rule and eval/writer_probe.py (the current writer
prompt on a run's exact stored writer requests, with production-equivalent cleanup and the existing
writer gate per pass). No network or LLM: the fakes of test_agent_measurement.
"""
import json
import re

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from eval import writer_probe as wp
from src.agents import llm_client, synthesizer
from tests import test_agent_measurement as tam
from tests.test_agent_measurement import FakeChat, _fakes  # noqa: F401 - fixture used by name
from tests.test_agent_reliability import HTTPError, always

DEV_IDS = ["Q059", "Q054", "Q013", "Q005", "Q067", "Q075", "Q039", "Q030", "Q081", "Q085"]
OLD_PROMPT = "The writer prompt the run used."


def question_text(qid):
    return f"What does {qid} ask?"


def context_for(qid, shown):
    excerpts = "".join(f"\n[{a}] Title of {a} (2024)\nSection: S\nText: excerpt of {a}" for a in shown)
    return (f"Original question: {question_text(qid)}\n\nEvidence coverage: 1/1 sub-questions have sufficient "
            f"evidence.\n\nRetrieved evidence:\n\n--- Sub-question [SUFFICIENT]: sq ---{excerpts}")


def store(cache, context, system=OLD_PROMPT, ask=None, settings_llm=None):
    """Store a writer request as the run's cache would; returns its key."""
    llm = settings_llm or synthesizer.writer_llm()
    request = llm.request([SystemMessage(content=system), HumanMessage(content=(ask or synthesizer.FIRST_ASK) + context)])
    key = llm_client.request_fingerprint(request)
    cache.put(key, request, {"content": "{}", "response_metadata": {}})
    return key


def make_world(tmp_path, ids=DEV_IDS, shown=None, retrieved_extra=("2409.99999",)):
    """A report and a cache: each question shown one gold paper; retrieved also holds a hidden paper."""
    cache = llm_client.LLMCache(tmp_path / "run.sqlite")
    questions = []
    for qid in ids:
        gold = gold_of(qid)
        show = list(shown.get(qid, [gold])) if shown else [gold]
        key = store(cache, context_for(qid, show))
        questions.append({
            "id": qid, "question": question_text(qid), "answer": f"Old answer cites [{gold}].",
            "synthesis_status": "ok", "verification_status": "passed", "gold_papers": [gold],
            "evidence": {"synthesizer": [{"sub_question": "sq", "status": "SUFFICIENT",
                                          "chunks": [{"chunk_id": f"{a}::p1", "arxiv_id": a} for a in show]}],
                         "retrieved": {"sq": [{"arxiv_id": a} for a in show + list(retrieved_extra)]}},
            "llm_calls": [{"node": "synthesizer", "attempt": 1, "request_key": key, "cost": 0.0004}]})
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"questions": questions}), encoding="utf-8")
    return report, tmp_path / "run.sqlite", questions


def writer_by_question(answer_for):
    """A writer reply chosen by the question in the message: answer_for(qid) -> answer text."""
    def script(m, n):
        qid = re.search(r"Original question: What does (Q\d+) ask\?", m[1].content).group(1)
        answer = answer_for(qid)
        return json.dumps({"answer": answer, "citations": sorted(set(re.findall(r"\d{4}\.\d{5}", answer)))})
    return script


def gold_of(qid):
    """Each question's one gold paper; Q085's is the formality paper the probe's gate looks for."""
    return wp.Q085_FORMALITY if qid == "Q085" else f"2408.{DEV_IDS.index(qid):05d}"


def run_probe(report, cache, tmp_path, *extra):
    out = tmp_path / "probe.json"
    code = wp.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(out), *extra])
    return code, (json.loads(out.read_text(encoding="utf-8")) if out.exists() else None)


def writer_calls():
    return [c for c in FakeChat.calls if c[0] == "synthesizer"]


# ── The prompt ───────────────────────────────────────────────────────────────

def test_the_writer_prompt_has_one_citation_test_and_the_recall_guards():
    p = synthesizer.SYSTEM_PROMPT
    for gone in ("Cite EVERY paper", "write at least one sentence about what it says", "positively and confidently",
                 "FORBIDDEN", "cite the paper and state only what the chunk says"):
        assert gone not in p
    assert "Cite a paper only for a sentence that its excerpt supports and that helps answer the user's question" in p
    assert "This test applies to every citation" in p and "a shared word is not relevance" in p
    assert "including those marked INSUFFICIENT" in p and "Address every part of the question" in p
    assert "say in one uncited sentence that the papers do not state the connection" in p
    assert "cite it only for a sentence that states just that, and only if that sentence helps answer the question" in p
    assert "Every factual claim MUST be cited" in p and '"citations": ["arxiv_id_1"' in p


def test_the_writer_prompt_keeps_unstated_connections_out_of_every_sentence():
    """Review of the framing diagnostic: tighten the writer, not the verifier."""
    p = synthesizer.SYSTEM_PROMPT
    assert "or assumes that one thing motivated, caused or explains another" in p
    assert "do not state the connection as fact anywhere in the answer, cited or uncited, including the opening sentence" in p
    assert "6. A cited sentence states only what its excerpt shows" in p
    assert '(for example, do not write "Regarding the use of X for Y, ..." when the excerpt is only about Y)' in p
    assert "11. If an excerpt only names a technique" in p                        # the later rules renumbered
    for case in ("Q085", "Q067", "formality", "ToolFactory", "IOI", "Indirect Object"):
        assert case not in p                                                         # no dev-set case in the prompt


def test_the_writer_messages_are_unchanged_by_the_refactor():
    first, strict = synthesizer.writer_messages("CTX")
    assert first[1].content == "Synthesize an answer:\n\nCTX"
    assert strict[1].content == "Synthesize answer. Return ONLY valid JSON with answer and citations fields. No markdown.\n\nCTX"


# ── Checks before anything is paid ───────────────────────────────────────────

def test_a_dry_run_checks_and_calls_nothing(tmp_path, capsys):
    report, cache, _ = make_world(tmp_path)
    assert wp.main(["--report", str(report), "--cache", str(cache), "--out", str(tmp_path / "o.json")]) == 5
    out = capsys.readouterr().out
    assert "10 stored writer request(s)" in out and "qualifying" in out and "$0.0040" in out
    assert not FakeChat.calls and not (tmp_path / "o.json").exists()


def tamper(questions, cache_path):
    import sqlite3
    conn = sqlite3.connect(cache_path)
    key = questions[0]["llm_calls"][0]["request_key"]
    (req,) = conn.execute("SELECT request FROM responses WHERE key = ?", (key,)).fetchone()
    conn.execute("UPDATE responses SET request = ? WHERE key = ?", (req.replace("excerpt of", "EXCERPT OF"), key))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("case, message", [
    ("tampered", "does not hash to its key"),
    ("missing", "is not in the cache"),
    ("settings", "settings differ"),
    ("retry message", "not the writer's first-try message"),
    ("not answered", "no written answer"),
    ("no retrieved", "no retrieved evidence"),
    ("two first attempts", "not exactly one first writer attempt"),
])
def test_checks_refuse_before_any_call(tmp_path, capsys, case, message):
    report, cache_path, questions = make_world(tmp_path)
    q = questions[0]
    cache = llm_client.LLMCache(cache_path)
    if case == "tampered":
        tamper(questions, cache_path)
    elif case == "missing":
        q["llm_calls"][0]["request_key"] = "0" * 64
    elif case == "settings":
        q["llm_calls"][0]["request_key"] = store(cache, context_for(q["id"], [gold_of(q["id"])]),
                                                 settings_llm=synthesizer.writer_llm().with_max_tokens(1234))
    elif case == "retry message":
        q["llm_calls"][0]["request_key"] = store(cache, context_for(q["id"], [gold_of(q["id"])]), ask=synthesizer.STRICT_ASK)
    elif case == "not answered":
        q["synthesis_status"] = "failed"
    elif case == "no retrieved":
        q["evidence"]["retrieved"] = {}
    elif case == "two first attempts":
        q["llm_calls"].append(dict(q["llm_calls"][0]))
    report.write_text(json.dumps({"questions": questions}), encoding="utf-8")
    assert wp.main(["--report", str(report), "--cache", str(cache_path), "--paid", "--out", str(tmp_path / "o.json")]) == 2
    assert message in capsys.readouterr().err and not FakeChat.calls


def test_an_existing_output_path_is_refused_before_anything(tmp_path):
    report, cache, _ = make_world(tmp_path)
    existing = tmp_path / "exists.json"
    existing.write_text("keep", encoding="utf-8")
    with pytest.raises(SystemExit):
        wp.main(["--report", str(report), "--cache", str(cache), "--paid", "--out", str(existing)])
    assert existing.read_text(encoding="utf-8") == "keep" and not FakeChat.calls


# ── A pass ───────────────────────────────────────────────────────────────────

def test_only_the_system_prompt_is_replaced(tmp_path):
    report, cache, questions = make_world(tmp_path)
    FakeChat.script["synthesizer"] = writer_by_question(lambda qid: f"It holds [{gold_of(qid)}].")
    code, probe = run_probe(report, cache, tmp_path)
    first = writer_calls()[0]
    assert first[3][0].content == synthesizer.SYSTEM_PROMPT != OLD_PROMPT
    assert first[3][1].content == synthesizer.FIRST_ASK + context_for("Q059", [gold_of("Q059")])   # the stored user message
    assert first[2] == synthesizer.writer_llm().settings                                            # the writer's settings
    assert probe["questions"][0]["request_key_old"] != probe["questions"][0]["request_key_new"]
    assert code == 0 and probe["summary"]["gates"]["passed_automatic"]


def test_the_cleanup_keeps_a_retrieved_hidden_id_and_removes_a_never_retrieved_one(tmp_path):
    """Review of the 2d plan (blocker 1): cleanup against every retrieved paper, not the shown ones."""
    report, cache, _ = make_world(tmp_path)
    FakeChat.script["synthesizer"] = writer_by_question(
        lambda qid: f"It holds [{gold_of(qid)}]. Hidden support [2409.99999]. Invented [2410.11111].")
    code, probe = run_probe(report, cache, tmp_path)
    q = probe["questions"][0]
    assert "2409.99999" in q["cited"] and "2409.99999" not in q["shown"]      # retrieved, hidden from the writer: kept
    assert "2410.11111" not in q["cited"] and q["unretrieved_ids_removed"] == ["2410.11111"]   # never retrieved: removed


def test_a_qualifying_pass_scores_and_lists_q085_for_reading(tmp_path):
    report, cache, _ = make_world(tmp_path, shown={"Q085": ["2311.13475", "1409.0473"]})

    def answer(qid):
        if qid == "Q085":
            return ("Multilingual models outperform bilingual ones in formality control [2311.13475]. "
                    "The papers do not state how interpretable alignment connects to formality control.")
        if qid == "Q067":
            return (f"A pipeline addresses limitations in tool agent development [{gold_of(qid)}]. "
                    "The papers do not state that task failures motivated it.")
        return f"It holds [{gold_of(qid)}]."
    FakeChat.script["synthesizer"] = writer_by_question(answer)
    code, probe = run_probe(report, cache, tmp_path, "--label", "pass1")
    s = probe["summary"]
    assert code == 0 and probe["label"] == "pass1" and s["status"] == "qualifying"
    q67 = s["q067_for_reading"]
    assert q67["opening"].startswith("A pipeline addresses") and q67["ioi_link_not_asserted"].startswith("check by reading")
    assert q67["uncited_sentences"] == ["The papers do not state that task failures motivated it."]
    assert s["q085_for_reading"]["formality_stated_on_its_own"].startswith("check by reading")
    assert s["writer_gate"]["passed"] and s["gates"]["q085_cites_2311_13475"]
    assert s["q085_for_reading"]["uncited_sentences"] == [
        "The papers do not state how interpretable alignment connects to formality control."]
    assert s["q085_for_reading"]["missing_link_named"].startswith("check by reading")
    assert s["run_inline_same_questions"]["citation_recall_all"] == 1.0    # the old answers cite their gold paper
    assert s["inline"]["citation_recall_all"] == 1.0 and s["per_question"][-1]["uncited_sentences"] == 1


def test_q085_without_the_formality_citation_misses_its_gate(tmp_path):
    report, cache, _ = make_world(tmp_path)
    FakeChat.script["synthesizer"] = writer_by_question(
        lambda qid: "The papers do not cover formality control." if qid == "Q085" else f"It holds [{gold_of(qid)}].")
    code, probe = run_probe(report, cache, tmp_path)
    assert code == 3 and probe["summary"]["gates"]["q085_cites_2311_13475"] is False


def test_low_precision_misses_the_gate(tmp_path):
    report, cache, questions = make_world(tmp_path, retrieved_extra=("2409.99999", "2409.88888", "2409.77777"))
    FakeChat.script["synthesizer"] = writer_by_question(
        lambda qid: f"It holds [{gold_of(qid)}]. Also [2409.99999]. And [2409.88888]. Plus [2409.77777].")
    code, probe = run_probe(report, cache, tmp_path)
    assert code == 3 and probe["summary"]["gates"]["precision_citing_at_least_0.30"] is False


# ── The writer gate per pass (review of the 2d plan, blocker 3) ──────────────

def test_a_recovered_429_misses_the_writer_gate_and_stops_the_pass(tmp_path):
    report, cache, _ = make_world(tmp_path)
    good = writer_by_question(lambda qid: f"It holds [{gold_of(qid)}].")

    def flaky(m, n):
        if n == 0:
            raise HTTPError(429)
        return good(m, n)
    FakeChat.script["synthesizer"] = flaky
    code, probe = run_probe(report, cache, tmp_path)
    assert code == 3 and probe["stopped"].startswith("writer gate missed at Q059")
    assert len(probe["questions"]) == 1 and probe["questions"][0]["accepted"]   # ten usable replies would not save it
    assert len(writer_calls()) == 2                                            # the failed try and its recovery; no Q054
    assert probe["summary"]["gates"]["writer_gate"] is False


def test_a_cut_off_first_reply_misses_the_gate_even_when_the_retry_succeeds(tmp_path, monkeypatch):
    report, cache, _ = make_world(tmp_path)
    real, seen = tam.usage_metadata, []

    def first_cut(model, **kw):
        seen.append(1)
        return real(model, finish="length" if len(seen) == 1 else "stop")
    monkeypatch.setattr(tam, "usage_metadata", first_cut)
    FakeChat.script["synthesizer"] = writer_by_question(lambda qid: f"It holds [{gold_of(qid)}].")
    code, probe = run_probe(report, cache, tmp_path)
    q = probe["questions"][0]
    assert [a["max_tokens"] for a in q["attempts"]] == [synthesizer.SYNTHESIZER_MAX_TOKENS,
                                                       synthesizer.SYNTHESIZER_RETRY_MAX_TOKENS]   # production's retry
    assert q["accepted"] and code == 3 and "ended 'length'" in probe["stopped"]


def test_a_malformed_first_reply_gets_the_stricter_retry_and_passes_as_in_production(tmp_path):
    report, cache, _ = make_world(tmp_path)
    good = writer_by_question(lambda qid: f"It holds [{gold_of(qid)}].")
    FakeChat.script["synthesizer"] = lambda m, n: "not json" if n == 0 else good(m, n)
    code, probe = run_probe(report, cache, tmp_path)
    assert writer_calls()[1][3][1].content.startswith(synthesizer.STRICT_ASK)
    assert code == 0 and len(probe["questions"][0]["attempts"]) == 2 and probe["summary"]["writer_gate"]["passed"]


def test_a_fatal_provider_error_stops_after_one_call(tmp_path):
    report, cache, _ = make_world(tmp_path)
    FakeChat.script["synthesizer"] = always(401)
    code, probe = run_probe(report, cache, tmp_path)
    assert code == 7 and probe["stopped"].startswith("fatal provider error at Q059")
    assert len(writer_calls()) == 1 and len(probe["questions"]) == 1


def test_a_subset_is_diagnostic(tmp_path):
    report, cache, _ = make_world(tmp_path)
    FakeChat.script["synthesizer"] = writer_by_question(lambda qid: f"It holds [{gold_of(qid)}].")
    code, probe = run_probe(report, cache, tmp_path, "--only", "Q059,Q054")
    assert code == 6 and probe["summary"]["status"] == "diagnostic"
    assert probe["summary"]["gates"]["qualifying_case_set"] is False and not probe["summary"]["gates"]["passed_automatic"]
