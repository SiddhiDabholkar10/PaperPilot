"""
Tests for plan 4.7, the verifier with real teeth: every cited sentence checked in batches, a
verdict per citation on the writer's own excerpts, the sentence kept as written only when its kept
citations cover it (else marked or dropped), a missing verdict changing nothing, a withdrawn answer
never replaced by the draft, and the context-sensitive splitter's exact sentence-to-ID mapping.
No network, GPU or LLM: the fakes of test_agent_measurement.
"""
import json
import re

import pytest

from eval import agent_eval
from src.agents import graph, llm_client, synthesizer, verifier
from src.agents.citations import cited_ids
from tests import test_agent_measurement as tam
from tests.test_agent_measurement import FakeChat, _fakes, verifier_by_text  # noqa: F401 - fixture used by name
from tests.test_agent_reliability import always

# Run 1's Q067 excerpts, exactly as the writer saw them (eval/results/agent_v2_dev10_20261221T024613Z_75efe8.json)
TOOLFACTORY = {
    "chunk_id": "2501.16945::parent::0003", "arxiv_id": "2501.16945",
    "title": "ToolFactory: Automating Tool Generation by Leveraging LLM to Understan", "year": 2025,
    "section": "INTRODUCTION",
    "text": ("To address the limitations in tool agent development, we propose an open-source pipeline, ToolFactory 1 "
             "(Figure 2 ), which autonomously generates tools from any REST API documentation written in natural "
             "language, eliminating the need for human intervention. To demonstrate our approach, we also introduced "
             "an API Extraction Benchmark specifically constructed for automatic tool generation:\n• Data collection: "
             "We gathered 167 free API documentations from APIList.com. Unlike previous benchmarks, we focused on APIs "
             "with diverse documentation formats (see Figure 1 for examples). This deliberate choice was made to ensure "
             "generalizability of our approach, as relying too heavily on APIs with uniform schemas (e.g., Ope-nAPI "
             "spec, RapidAPI schema) could limit the applicability of our approach. Document..."),
    "truncated": True}
IOI = {
    "chunk_id": "2605.22719::parent::0007", "arxiv_id": "2605.22719",
    "title": "Reading Task Failure Off the Activations: A Sparse-Feature Audit of GP", "year": 2026,
    "section": "B. INDIRECT OBJECT IDENTIFICATION",
    "text": ("The Indirect Object Identification (IOI) task was introduced by Wang et al. [14] as a tractable benchmark "
             "for mechanistic interpretability of GPT-2 small. GPT-2 small reaches roughly 80% accuracy on the task; "
             "our run reaches 79.7%, within the expected range."),
    "truncated": False}
IOI_SENTENCE = "GPT-2 small achieves only about 80% accuracy on this task [2605.22719]."
PLANTED = ("The limitations of language models on the Indirect Object Identification task motivated the "
           "development of ToolFactory [2501.16945].")
CONTROL = "ToolFactory autonomously generates tools from REST API documentation written in natural language [2501.16945]."


def ex(aid, n, text="text", title=None):
    return {"chunk_id": f"{aid}::parent::{n:04d}", "arxiv_id": aid, "title": title or f"Title of {aid}",
            "year": 2024, "section": "Results", "text": text, "truncated": False}


def groups(*per_sq):
    return [{"sub_question": f"sq{i}", "status": "SUFFICIENT", "chunks": list(chunks)} for i, chunks in enumerate(per_sq)]


def run(draft, evidence, question="What is going on?"):
    return verifier.run_verifier({"original_query": question, "max_iterations": 2, "current_iteration": 0,
                                  "draft_answer": draft, "synthesis_evidence": evidence, "reasoning_trace": []})


def prompts():
    return [c[3][1].content for c in FakeChat.calls if c[0] == "verifier"]


def sent_claims(prompt):
    return [s for _, s in re.findall(r"^\[(\d+)\] Sentence: (.*)$", prompt, re.M)]


def mapping(text):
    return [(s, cited_ids(s)) for s in verifier.split_sentences(text)]


def claim(out, sentence):
    (c,) = [c for c in out["verification"]["claims"] if c["sentence"] == sentence]
    return c


# ── The splitter: exact sentence-to-ID mapping (review blocker 3) ────────────

def test_a_capitalized_word_after_et_al_starts_a_new_sentence():
    assert mapping("We follow Bahdanau et al. Luong et al. found lower AER [1508.04025].") == [
        ("We follow Bahdanau et al.", []), ("Luong et al. found lower AER [1508.04025].", ["1508.04025"])]


def test_a_lowercase_word_after_et_al_continues_the_sentence():
    text = "The foundational work by Bahdanau et al. introduced a neural alignment model [1409.0473]."
    assert mapping(text) == [(text, ["1409.0473"])]


def test_et_al_then_a_citation_then_a_lowercase_verb_is_one_sentence():
    assert mapping("It is jointly trained. Bahdanau et al. [1409.0473] introduced soft alignment.") == [
        ("It is jointly trained.", []), ("Bahdanau et al. [1409.0473] introduced soft alignment.", ["1409.0473"])]


def test_et_al_then_a_citation_then_a_capital_gives_the_citation_to_the_et_al_sentence():
    assert mapping("It was proposed by Bahdanau et al. [1409.0473] Luong et al. found lower AER [1508.04025].") == [
        ("It was proposed by Bahdanau et al. [1409.0473]", ["1409.0473"]),
        ("Luong et al. found lower AER [1508.04025].", ["1508.04025"])]


def test_a_bracket_after_a_period_goes_back_before_a_capital_or_the_end():
    assert mapping("X holds. [2401.00001] Y holds [2401.00002].") == [
        ("X holds. [2401.00001]", ["2401.00001"]), ("Y holds [2401.00002].", ["2401.00002"])]
    assert mapping("Y holds [2401.00002]. X holds. [2401.00001]") == [
        ("Y holds [2401.00002].", ["2401.00002"]), ("X holds. [2401.00001]", ["2401.00001"])]


def test_a_bracket_after_a_period_before_a_lowercase_verb_is_the_next_sentences_subject():
    # 20 such cases in the saved writer answers ("... blind spots. [2605.22719] conducted ...")
    assert mapping("Studies examined failures. [2605.22719] conducted a sparse-feature audit [2605.22719].") == [
        ("Studies examined failures.", []),
        ("[2605.22719] conducted a sparse-feature audit [2605.22719].", ["2605.22719"])]


def test_e_g_and_fig_numbers_never_split():
    text = "Models (e.g. GPT-2) fail on IOI, as Fig. 3 shows [2605.22719]. Probes, i.e. linear maps, help [2401.00001]."
    assert mapping(text) == [("Models (e.g. GPT-2) fail on IOI, as Fig. 3 shows [2605.22719].", ["2605.22719"]),
                             ("Probes, i.e. linear maps, help [2401.00001].", ["2401.00001"])]


def test_a_citation_bracket_is_never_split():
    """Review of the step 1 build: "Sec." inside a group must not end the sentence."""
    first = "The paper reports X [2501.16945, Sec. 2; 2605.22719]."
    assert mapping(f"{first} Next one holds [2401.00001].") == [
        (first, ["2501.16945", "2605.22719"]), ("Next one holds [2401.00001].", ["2401.00001"])]


def test_a_grouped_citation_with_a_section_note_is_checked_in_full():
    first = "The paper reports X [2501.16945, Sec. 2; 2605.22719]."
    out = run(first, groups([TOOLFACTORY], [IOI]))
    (prompt,) = prompts()
    assert sent_claims(prompt) == [first] and "    Citations: 2501.16945, 2605.22719" in prompt
    assert out["verification"]["counts"]["citations"] == 2 and out["verification"]["orphan_citations"] == []
    assert out["verification_status"] == "passed"


def test_a_citation_outside_every_claim_keeps_the_answer_from_passing(monkeypatch):
    """If a split ever cut a citation group, the cut citations are reported, never silently passed."""
    monkeypatch.setattr(verifier, "split_sentences", lambda t: re.split(r"(?<=[.!?])\s+", t))   # the old naive split
    draft = "The paper reports X [2501.16945, Sec. 2; 2605.22719]."
    out = run(draft, groups([TOOLFACTORY], [IOI]))
    assert not prompts()                                                   # no claim was found to send
    v = out["verification"]
    assert v["orphan_citations"] == ["2501.16945", "2605.22719"] and v["counts"]["orphan_citations"] == 2
    assert out["verified_answer"] == draft and not v["withdrawn"]
    assert out["verification_status"] == "needs_revision"
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]


def test_orphan_citations_block_a_withdrawal(monkeypatch):
    """Every checked claim dropped, but unchecked citations remain: not withdrawn, the orphans stay visible."""
    monkeypatch.setattr(verifier, "split_sentences", lambda t: re.split(r"(?<=[.!?])\s+", t))
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "unsupported")
    orphan = "The paper reports X [2501.16945, Sec. 2; 2605.22719]."
    out = run(f"A shows it [2401.00001]. {orphan}", groups([ex("2401.00001", 1)], [TOOLFACTORY], [IOI]))
    assert claim(out, "A shows it [2401.00001].")["action"] == "dropped"
    assert not out["verification"]["withdrawn"] and out["verified_answer"] == orphan
    assert out["verification_status"] == "failed"                         # a sentence was dropped


def test_the_uncited_count_includes_short_factual_sentences():
    out = run("The model failed. A shows it [2401.00001].", groups([ex("2401.00001", 1)]))
    assert out["verification"]["uncited_sentences"] == 1
    # the no-citation status keeps its inherited cutoff (more than 20 characters)
    assert verifier._check_no_citation_answer("The model failed.")[0] == "passed"


def test_the_split_is_lossless():
    text = ("We follow Bahdanau et al. Luong et al. found it [1508.04025]. X holds. [2401.00001] Y holds. "
            "[2605.22719] conducted an audit. Models (e.g. GPT-2) fail? Yes!")
    assert " ".join(verifier.split_sentences(text)) == text
    assert " ".join(verifier.split_sentences("  a  b.\n\nC d.  ")) == "a b. C d."


# ── The planted claim (plan 4.7's done-when) ─────────────────────────────────

def test_the_planted_claim_is_dropped_and_the_supported_control_stays():
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "unsupported" if s == PLANTED else "supported")
    draft = f"{IOI_SENTENCE} {PLANTED} {CONTROL}"
    out = run(draft, groups([IOI], [TOOLFACTORY]), question="What IOI limitations motivated ToolFactory?")
    (prompt,) = prompts()
    assert synthesizer.render_excerpt(TOOLFACTORY) in prompt            # the excerpt exactly as the writer saw it
    assert PLANTED in sent_claims(prompt) and "    Citations: 2501.16945" in prompt
    assert out["verified_answer"] == f"{IOI_SENTENCE} {CONTROL}"         # the planted sentence is gone
    assert out["unsupported_claims"] == [PLANTED]
    assert out["verification_status"] == "failed"                        # no downgrade: the paper was retrieved
    assert claim(out, PLANTED)["action"] == "dropped" and claim(out, PLANTED)["removed"] == ["2501.16945"]
    v = out["verification"]
    assert [c["action"] for c in v["claims"]] == ["kept", "dropped", "kept"]
    assert out["citations"] == ["2501.16945", "2605.22719"] == cited_ids(out["verified_answer"])
    assert v["draft_answer"] == draft and not v["withdrawn"]


# ── Every cited sentence, in batches ─────────────────────────────────────────

def test_every_cited_sentence_is_checked_in_batches_of_six_with_request_keys_recorded():
    ids = [f"2401.{i:05d}" for i in range(1, 19)]
    sentences = [f"Paper {i} shows result {i} [{aid}]." for i, aid in enumerate(ids)]
    sentences[4] = f"This aspect is not addressed by prior work, but paper 4 shows result 4 [{ids[4]}]."   # a cited gap sentence
    draft = " ".join(sentences[:9] + ["An uncited factual remark about everything here."] + sentences[9:])
    with llm_client.track_usage() as calls:
        out = run(draft, groups([ex(a, 1) for a in ids]))
    batches = [sent_claims(p) for p in prompts()]
    assert [len(b) for b in batches] == [6, 6, 6]
    assert sorted(s for b in batches for s in b) == sorted(sentences)     # each cited sentence exactly once
    assert sentences[4] in batches[0]                                     # the gap sentence is checked
    v = out["verification"]
    assert v["counts"]["claims"] == 18 and v["counts"]["claims_complete"] == 18 and v["uncited_sentences"] == 1
    assert [b["request_key"] for b in v["batches"]] == [c["request_key"] for c in calls if c["node"] == "verifier"]
    assert out["verified_answer"] == draft and out["verification_status"] == "passed"


# ── Grouped citations and sentence coverage (review blocker 2) ───────────────

GROUPED_ONE = "X improves Y [2401.00001, 2401.00002]."
GROUPED_TWO = ("ToolFactory generates tools from REST API documentation and was motivated by the limitations "
               "seen on the IOI task [2501.16945, 2605.22719].")
PART = "was motivated by the limitations seen on the IOI task"


def test_a_one_claim_group_keeps_the_covering_id_unmarked():
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "unsupported" if a == "2401.00002" else "supported")
    out = run(GROUPED_ONE, groups([ex("2401.00001", 1), ex("2401.00002", 1)]))
    assert out["verified_answer"] == "X improves Y [2401.00001]."
    assert out["citations"] == ["2401.00001"] and claim(out, GROUPED_ONE)["action"] == "ids_removed"
    assert out["verification_status"] == "failed" and out["unsupported_claims"] == []


def test_a_group_with_no_supporting_id_is_dropped_and_the_answer_withdrawn():
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "unsupported")
    out = run(GROUPED_ONE, groups([ex("2401.00001", 1), ex("2401.00002", 1)]))
    assert claim(out, GROUPED_ONE)["action"] == "dropped"
    assert out["verified_answer"] == verifier.WITHDRAWN_ANSWER and out["verification"]["withdrawn"]


def test_a_two_claim_group_keeps_the_partial_id_and_marks_the_unsupported_part():
    FakeChat.script["verifier"] = verifier_by_text(
        verdict=lambda s, a, n: "partial" if a == "2501.16945" else "unsupported",
        covered=lambda s, n: False, part=lambda s, n: PART)
    out = run(GROUPED_TWO, groups([TOOLFACTORY], [IOI]))
    assert out["verified_answer"] == (
        "ToolFactory generates tools from REST API documentation and was motivated by the limitations seen on the "
        f'IOI task [2501.16945] (unverified: "{PART}").')
    assert out["citations"] == ["2501.16945"] and claim(out, GROUPED_TWO)["action"] == "marked"
    assert out["unsupported_claims"] == [GROUPED_TWO] and out["verification_status"] == "failed"


def test_a_quoted_part_not_in_the_sentence_gets_the_generic_mark():
    FakeChat.script["verifier"] = verifier_by_text(
        verdict=lambda s, a, n: "partial" if a == "2501.16945" else "unsupported",
        covered=lambda s, n: False, part=lambda s, n: "words the sentence never used")
    out = run(GROUPED_TWO, groups([TOOLFACTORY], [IOI]))
    assert out["verified_answer"].endswith(f"[2501.16945] (unverified: {verifier.GENERIC_MARK}).")


def test_a_missing_covered_changes_nothing_and_degrades_the_run():
    def reply(m, n):
        return json.dumps({"claims": [{"claim_index": 0, "citations": [
            {"arxiv_id": "2501.16945", "verdict": "partial", "reason": "r"},
            {"arxiv_id": "2605.22719", "verdict": "unsupported", "reason": "r"}]}]})
    FakeChat.script["verifier"] = reply
    out = run(GROUPED_TWO, groups([TOOLFACTORY], [IOI]))
    assert out["verified_answer"] == GROUPED_TWO and claim(out, GROUPED_TWO)["action"] == "unchecked"
    assert out["verification_status"] == "needs_revision"
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]


def test_a_single_partial_id_claimed_as_covered_is_still_marked():
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "partial")
    out = run(CONTROL, groups([TOOLFACTORY]))
    assert out["verified_answer"] == CONTROL[:-1] + f" (unverified: {verifier.GENERIC_MARK})."
    assert claim(out, CONTROL)["action"] == "marked" and out["citations"] == ["2501.16945"]


# ── Q085's regression cases (review) ─────────────────────────────────────────

BAHDANAU = ("The foundational work by Bahdanau et al. introduced a neural alignment model that computes a soft "
            "alignment between source words and target words, which is jointly trained with the translation model [1409.0473].")
FORMALITY = ("Regarding the application of interpretable alignment to control formality features in machine "
             "translation, research has shown that multilingual models outperform bilingual models in formality "
             "control settings, particularly for English to Hindi translation [2311.13475].")
FRAMING = "Regarding the application of interpretable alignment to control formality features in machine translation"


def test_q085_bahdanau_stays_as_written_and_the_formality_sentence_keeps_its_gold_citation_marked():
    FakeChat.script["verifier"] = verifier_by_text(
        verdict=lambda s, a, n: "partial" if a == "2311.13475" else "supported",
        covered=lambda s, n: s != FORMALITY, part=lambda s, n: FRAMING if s == FORMALITY else "")
    out = run(f"{BAHDANAU} {FORMALITY}", groups([ex("1409.0473", 1)], [ex("2311.13475", 1)]))
    assert claim(out, BAHDANAU)["action"] == "kept" and claim(out, BAHDANAU)["final"] == BAHDANAU
    f = claim(out, FORMALITY)
    assert f["action"] == "marked" and f["kept"] == ["2311.13475"] and f["final"].endswith(
        f'[2311.13475] (unverified: "{FRAMING}").')
    assert out["citations"] == ["1409.0473", "2311.13475"]


# ── Evidence = what the writer saw ───────────────────────────────────────────

def test_the_evidence_is_exactly_the_writers_excerpts_of_the_cited_papers():
    a1, a2, c1 = ex("2401.00001", 1, "first A excerpt"), ex("2401.00001", 2, "second A excerpt"), ex("2401.00003", 1, "C text")
    out = run("A shows it [2401.00001].", groups([a1, c1], [a1, a2]))
    (prompt,) = prompts()
    assert prompt.count(synthesizer.render_excerpt(a1)) == 1                # from two sub-questions, shown once
    assert synthesizer.render_excerpt(a2) in prompt
    assert "C text" not in prompt and "2401.00003" not in prompt           # an uncited paper is not shown
    assert out["verification_status"] == "passed"


def test_a_cited_id_with_no_excerpt_is_unsupported_without_a_call():
    out = run("A shows it [2401.00001]. B shows more [2401.00009].", groups([ex("2401.00001", 1)]))
    (prompt,) = prompts()
    assert sent_claims(prompt) == ["A shows it [2401.00001]."]             # only the claim with an excerpt was sent
    b = claim(out, "B shows more [2401.00009].")
    assert b["no_excerpt"] == ["2401.00009"] and b["action"] == "dropped"
    assert out["verified_answer"] == "A shows it [2401.00001]." and out["verification_status"] == "failed"


# ── Step 2c: tightened coverage, relevance, and the two policies ────────────

QUESTION = "How does X improve speed and reduce memory?"


@pytest.fixture
def relevance_on(monkeypatch):
    monkeypatch.setenv("PAPERPILOT_VERIFIER_DROP_IRRELEVANT", "1")


def test_the_prompt_states_the_framing_and_relevance_rules():
    assert "including its introductory framing" in verifier.SYSTEM_PROMPT
    assert '"Regarding the application of X to Y, research has shown Z"' in verifier.SYSTEM_PROMPT
    assert '"question_part": ""' in verifier.SYSTEM_PROMPT and "covered_relevant" in verifier.SYSTEM_PROMPT
    assert "Q085" not in verifier.SYSTEM_PROMPT and "formality" not in verifier.SYSTEM_PROMPT   # no dev-set case in the prompt


# ── Framing versus claim (review of full run 1) ──────────────────────────────

# Full run 1's live Q085 sentence and its one excerpt (eval/results/agent_v2_dev10_20261222T023220Z_a38f13.json)
LIVE_FRAMING = ("Regarding the application of interpretable alignment to control formality features in machine "
                "translation outputs")
LIVE_FORMALITY = (LIVE_FRAMING + ", the retrieved evidence shows that formality control strategies have been successfully "
                  "adopted in multilingual models for low-resource languages, with multilingual models outperforming "
                  "bilingual models for English-to-Hindi translation [2311.13475].")
FORMALITY_EXCERPT = ex("2311.13475", 34, (
    "Our study demonstrates the successful adoption and efficacy of formality control strategies in machine translation "
    "for Low-Resource Languages. Returning to our hypothesis stated in the Introduction section, we can now confirm that "
    "multilingual models outperform bilingual models in formality control settings, particularly for English to Hindi "
    "translation."), title="Machine Translation to Control Formality Features in the Target Langua")


def test_rule_4_framing_versus_claim_stays_reverted():
    """Measured and not kept (diagnostic of the framing fix): the planted claim was only marked under it."""
    p = verifier.SYSTEM_PROMPT
    assert "Framing versus claim" not in p
    assert "the judgement of rule 5 made again" in p and "only when rule 7 applies" in p
    assert "Q085" not in p and "formality" not in p and "Hindi" not in p                     # no dev-set case in the prompt


def test_a_supported_finding_under_an_unsupported_framing_is_kept_and_marked():
    """When the model does judge such a sentence `partial` and not covered, the citation stays and the
    framing is marked (full run 1's live Q085 sentence and excerpt)."""
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "partial", covered=lambda s, n: False,
                                                   part=lambda s, n: LIVE_FRAMING)
    out = run(LIVE_FORMALITY, groups([FORMALITY_EXCERPT]))
    (prompt,) = prompts()
    assert synthesizer.render_excerpt(FORMALITY_EXCERPT) in prompt and LIVE_FORMALITY in sent_claims(prompt)
    c = claim(out, LIVE_FORMALITY)
    assert c["action"] == "marked" and c["kept"] == ["2311.13475"] and out["citations"] == ["2311.13475"]
    assert out["verified_answer"].endswith(f'[2311.13475] (unverified: "{LIVE_FRAMING}").')


def test_relevance_is_recorded_only_with_the_filter_off():
    FakeChat.script["verifier"] = verifier_by_text(relevant=lambda s, a, n: False)
    out = run(CONTROL, groups([TOOLFACTORY]))
    assert out["verified_answer"] == CONTROL and out["verification"]["policy"] == "support"
    assert claim(out, CONTROL)["verdicts"]["2501.16945"]["relevant"] is False
    assert out["verification"]["counts"]["irrelevant"] == 1 and not out.get("degraded")


def test_with_the_filter_on_an_irrelevant_citation_is_removed_and_its_sentence_dropped(relevance_on):
    FakeChat.script["verifier"] = verifier_by_text(relevant=lambda s, a, n: s != CONTROL)
    out = run(f"{IOI_SENTENCE} {CONTROL}", groups([IOI], [TOOLFACTORY]))
    assert out["verification"]["policy"] == "support+relevance"
    c = claim(out, CONTROL)
    assert c["action"] == "dropped" and c["removed_irrelevant"] == ["2501.16945"]
    assert out["verified_answer"] == IOI_SENTENCE and out["verification_status"] == "failed"


TRIPLE = "X improves speed and reduces memory [2401.00001, 2401.00002, 2401.00003]."
TRIPLE_EVIDENCE = [ex("2401.00001", 1), ex("2401.00002", 1), ex("2401.00003", 1)]


def triple_verifier(covered_relevant=lambda s, n: False):
    """A and B (relevant) support the first assertion; C (irrelevant) is the only support for the second."""
    return verifier_by_text(verdict=lambda s, a, n: "partial", covered=lambda s, n: True,
                            relevant=lambda s, a, n: a != "2401.00003",
                            covered_relevant=covered_relevant, part_relevant=lambda s, n: "reduces memory")


def test_removing_the_sole_support_of_an_assertion_marks_it(relevance_on):
    """Review of the 2c plan (blocker 1): the full set covers the sentence, the survivors do not."""
    FakeChat.script["verifier"] = triple_verifier()
    out = run(TRIPLE, groups(TRIPLE_EVIDENCE), question=QUESTION)
    c = claim(out, TRIPLE)
    assert c["covered"] is True and c["covered_relevant"] is False
    assert c["action"] == "marked" and c["removed_irrelevant"] == ["2401.00003"]
    assert out["verified_answer"] == 'X improves speed and reduces memory [2401.00001, 2401.00002] (unverified: "reduces memory").'


def test_the_same_triple_with_the_filter_off_stays_as_written():
    FakeChat.script["verifier"] = triple_verifier()
    out = run(TRIPLE, groups(TRIPLE_EVIDENCE), question=QUESTION)
    assert out["verified_answer"] == TRIPLE and claim(out, TRIPLE)["action"] == "kept"


def test_a_missing_covered_relevant_gives_the_support_result_and_degrades(relevance_on):
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "partial",
                                                   relevant=lambda s, a, n: a != "2401.00003")   # no covered_relevant
    out = run(TRIPLE, groups(TRIPLE_EVIDENCE), question=QUESTION)
    c = claim(out, TRIPLE)
    assert c["relevance_ok"] is False and c["relevance_applied"] is False and c["action"] == "kept"
    assert out["verified_answer"] == TRIPLE
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]
    assert "relevance not applied" in out["degraded"][0]["reason"]


def test_a_relevant_gold_and_an_irrelevant_other_in_one_group(relevance_on):
    FakeChat.script["verifier"] = verifier_by_text(relevant=lambda s, a, n: a == "2401.00001",
                                                   covered_relevant=lambda s, n: True)
    out = run(GROUPED_ONE, groups([ex("2401.00001", 1), ex("2401.00002", 1)]))
    assert out["verified_answer"] == "X improves Y [2401.00001]." and claim(out, GROUPED_ONE)["action"] == "ids_removed"


BAD_RELEVANCE = {
    "negative naming a part": {"relevant": False, "question_part": "What is going on?"},
    "negative without a part": {"relevant": False},
    "positive without a part": {"relevant": True, "question_part": ""},
    "non-bool": {"relevant": "yes", "question_part": "What is going on?"},
    "part not in the question": {"relevant": True, "question_part": "something else entirely"},
}


@pytest.mark.parametrize("case", sorted(BAD_RELEVANCE))
@pytest.mark.parametrize("filter_on", [False, True])
def test_an_invalid_relevance_verdict_never_filters(monkeypatch, case, filter_on):
    """Review of the 2c plan (blocker 3)."""
    if filter_on:
        monkeypatch.setenv("PAPERPILOT_VERIFIER_DROP_IRRELEVANT", "1")
    FakeChat.script["verifier"] = lambda m, n: json.dumps({"claims": [{"claim_index": 0, "covered": True, "citations": [
        {"arxiv_id": "2501.16945", "verdict": "supported", "reason": "r", **BAD_RELEVANCE[case]}]}]})
    out = run(CONTROL, groups([TOOLFACTORY]))
    c = claim(out, CONTROL)
    assert c["verdicts"]["2501.16945"]["relevant"] is None and c["action"] == "kept" and out["verified_answer"] == CONTROL
    assert out["verification"]["counts"]["relevance_missing"] == 1
    assert [(d["node"], d["kind"]) for d in out.get("degraded", [])] == ([("verifier", "partial")] if filter_on else [])


def duplicate_reply(verdict, second_verdict=None):
    """One citation given twice: the same support verdict (or another), conflicting relevance."""
    return lambda m, n: json.dumps({"claims": [{"claim_index": 0, "covered": True, "citations": [
        {"arxiv_id": "2501.16945", "verdict": verdict, "relevant": True, "question_part": "What is going on?"},
        {"arxiv_id": "2501.16945", "verdict": second_verdict or verdict, "relevant": False, "question_part": ""}]}]})


def test_a_relevance_conflict_keeps_the_agreed_support_verdict():
    """Review of the 2c build (blocker 1): an unsupported sentence is dropped, not left unchecked, filter off."""
    FakeChat.script["verifier"] = duplicate_reply("unsupported")
    out = run(CONTROL, groups([TOOLFACTORY]))                              # one claim: claim_index 0
    c = claim(out, CONTROL)
    assert c["action"] == "dropped" and c["verdicts"]["2501.16945"]["relevant"] is None
    assert out["verification"]["counts"]["relevance_missing"] >= 1 and not out.get("degraded")


def test_a_relevance_conflict_on_a_kept_citation_with_the_filter_on_gives_the_support_result(relevance_on):
    FakeChat.script["verifier"] = duplicate_reply("supported")
    out = run(CONTROL, groups([TOOLFACTORY]))
    c = claim(out, CONTROL)
    assert c["action"] == "kept" and c["relevance_applied"] is False and out["verified_answer"] == CONTROL
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]


def entry(verdict, relevant, covered=True, part="", **extra):
    """One claim entry for CONTROL's citation, as a separate item of the reply's claims list."""
    return {"claim_index": 0, "covered": covered, "unsupported_part": part, **extra, "citations": [
        {"arxiv_id": "2501.16945", "verdict": verdict, "relevant": relevant,
         "question_part": "What is going on?" if relevant else ""}]}


def test_two_entries_for_one_claim_keep_the_agreed_support_verdict():
    """Re-review of the 2c build: the same index twice, both unsupported, relevance differing only."""
    FakeChat.script["verifier"] = lambda m, n: json.dumps({"claims": [entry("unsupported", True), entry("unsupported", False)]})
    out = run(CONTROL, groups([TOOLFACTORY]))
    c = claim(out, CONTROL)
    assert c["action"] == "dropped" and c["verdicts"]["2501.16945"]["relevant"] is None   # dropped, not unchecked
    assert out["verification"]["counts"]["relevance_missing"] == 1 and not out.get("degraded")


def test_two_entries_differing_on_relevance_with_the_filter_on_give_the_support_result(relevance_on):
    FakeChat.script["verifier"] = lambda m, n: json.dumps({"claims": [entry("supported", True), entry("supported", False)]})
    out = run(CONTROL, groups([TOOLFACTORY]))
    c = claim(out, CONTROL)
    assert c["action"] == "kept" and c["relevance_applied"] is False and out["verified_answer"] == CONTROL
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]


@pytest.mark.parametrize("second", [
    entry("unsupported", True),                                   # another support verdict
    entry("supported", True, covered=False, part="ToolFactory"),  # another coverage
    {"claim_index": 0, "citations": []},                          # an incomplete entry
])
def test_two_entries_that_disagree_on_support_or_coverage_stay_a_conflict(second):
    FakeChat.script["verifier"] = lambda m, n: json.dumps({"claims": [entry("supported", True), second]})
    out = run(CONTROL, groups([TOOLFACTORY]))
    assert claim(out, CONTROL)["action"] == "unchecked" and out["verified_answer"] == CONTROL


def test_two_entries_differing_on_covered_relevant_treat_it_as_missing(relevance_on):
    def reply(m, n):
        base = json.loads(triple_verifier()(m, n))["claims"][0]
        other = dict(base, covered_relevant=True, unsupported_part_relevant="")
        return json.dumps({"claims": [base, other]})
    FakeChat.script["verifier"] = reply
    out = run(TRIPLE, groups(TRIPLE_EVIDENCE), question=QUESTION)
    c = claim(out, TRIPLE)
    assert c["covered_relevant"] is None and c["relevance_applied"] is False and out["verified_answer"] == TRIPLE
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]


def test_differing_support_verdicts_for_one_citation_still_conflict():
    FakeChat.script["verifier"] = duplicate_reply("supported", "unsupported")
    out = run(CONTROL, groups([TOOLFACTORY]))
    assert claim(out, CONTROL)["action"] == "unchecked" and out["verified_answer"] == CONTROL


@pytest.mark.parametrize("extra", [{}, {"unsupported_part_relevant": ""}, {"unsupported_part_relevant": "   "},
                                   {"unsupported_part_relevant": 7}])
def test_covered_relevant_false_needs_the_unsupported_part(relevance_on, extra):
    """Review of the 2c build (blocker 2): an incomplete coverage judgement removes nothing."""
    def reply(m, n):
        cits = [{"arxiv_id": a, "verdict": "partial", "relevant": a != "2401.00003",
                 "question_part": QUESTION if a != "2401.00003" else ""} for a in ("2401.00001", "2401.00002", "2401.00003")]
        return json.dumps({"claims": [{"claim_index": 0, "citations": cits, "covered": True,
                                       "covered_relevant": False, **extra}]})
    FakeChat.script["verifier"] = reply
    out = run(TRIPLE, groups(TRIPLE_EVIDENCE), question=QUESTION)
    c = claim(out, TRIPLE)
    assert c["relevance_ok"] is False and c["relevance_applied"] is False and c["removed_irrelevant"] == []
    assert out["verified_answer"] == TRIPLE                                # C not removed, no generic mark
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]


def test_covered_relevant_true_needs_no_part(relevance_on):
    FakeChat.script["verifier"] = triple_verifier(covered_relevant=lambda s, n: True)
    out = run(TRIPLE, groups(TRIPLE_EVIDENCE), question=QUESTION)
    assert out["verified_answer"] == "X improves speed and reduces memory [2401.00001, 2401.00002]."
    assert claim(out, TRIPLE)["action"] == "ids_removed" and not out.get("degraded")


def test_an_invalid_policy_setting_makes_no_call(monkeypatch):
    """Review of the 2c build (blocker 3): the policy is resolved before the first request."""
    monkeypatch.setenv("PAPERPILOT_VERIFIER_DROP_IRRELEVANT", "maybe")
    with pytest.raises(ValueError, match="PAPERPILOT_VERIFIER_DROP_IRRELEVANT"):
        run(CONTROL, groups([TOOLFACTORY]))
    assert not prompts()


@pytest.mark.parametrize("argv", [["--index", "v2", "--gold", "dev10"], ["--index", "v2", "--gold", "dev10", "--paid"]])
def test_the_agent_eval_refuses_an_invalid_policy_before_anything(monkeypatch, argv):
    monkeypatch.setenv("PAPERPILOT_VERIFIER_DROP_IRRELEVANT", "maybe")
    with pytest.raises(SystemExit):
        agent_eval.main(argv, hooks=tam.hooks())
    assert not FakeChat.calls


@pytest.mark.parametrize("draft", [
    "",                                                            # empty: failed
    "The model failed badly on every benchmark tested.",          # uncited, factual: needs_revision
    "This aspect is not addressed.",                               # uncited gap statement: passed
    f"{IOI_SENTENCE} {CONTROL}",                                   # cited
])
def test_render_matches_the_agents_status_and_text(draft):
    """Review of the 2c build (nitpick): status parity, not only text."""
    out = run(draft, groups([IOI], [TOOLFACTORY]))
    v = out["verification"]
    r = verifier.render(v, v["policy"])
    assert (r["answer"], r["status"]) == (out["verified_answer"], out["verification_status"])


def test_a_relevant_part_is_matched_after_whitespace_normalization():
    assert verifier.read_relevance({"relevant": True, "question_part": "  going   on "}, "What is going on?") == (True, "going on")


@pytest.mark.parametrize("filter_on", [False, True])
def test_render_reproduces_the_agents_answer(monkeypatch, filter_on):
    if filter_on:
        monkeypatch.setenv("PAPERPILOT_VERIFIER_DROP_IRRELEVANT", "1")
    FakeChat.script["verifier"] = triple_verifier()
    out = run(f"{TRIPLE} {CONTROL}", groups(TRIPLE_EVIDENCE + [TOOLFACTORY]), question=QUESTION)
    v = out["verification"]
    r = verifier.render(v, v["policy"])
    assert (r["answer"], r["status"]) == (out["verified_answer"], out["verification_status"])
    other = "support" if filter_on else "support+relevance"
    assert verifier.render(v, other)["answer"] != out["verified_answer"]     # the other policy differs here


def test_no_uncited_gold_reaches_the_verifier():
    item = {"id": "Q1", "question": "What is A?", "type": "bridge", "difficulty": "easy", "hops": 1,
            "required_papers": ["2401.00001", "2401.07777"]}
    agent_eval.evaluate_question(item, graph.run_agent, llm_client.track_usage, {"2401.00001", "2401.07777"}, "run")
    for p in prompts():
        assert "2401.07777" not in p and "gold" not in p.lower()


# ── Incomplete replies remove nothing ────────────────────────────────────────

GOOD = {"claim_index": 0, "citations": [{"arxiv_id": "2401.00001", "verdict": "unsupported", "reason": "r"}]}
BAD_SECOND = {
    "no entry": [GOOD],
    "invalid verdict": [GOOD, {"claim_index": 1, "citations": [{"arxiv_id": "2401.00002", "verdict": "weak"}], "covered": True}],
    "foreign id": [GOOD, {"claim_index": 1, "citations": [{"arxiv_id": "2401.00002", "verdict": "unsupported"},
                                                          {"arxiv_id": "2401.00001", "verdict": "unsupported"}]}],
    "float index": [GOOD, {"claim_index": 1.7, "citations": [{"arxiv_id": "2401.00002", "verdict": "unsupported"}]}],
    "bool index": [GOOD, {"claim_index": True, "citations": [{"arxiv_id": "2401.00002", "verdict": "unsupported"}]}],
    "conflicting duplicates": [GOOD, {"claim_index": 1, "citations": [{"arxiv_id": "2401.00002", "verdict": "unsupported"}]},
                               {"claim_index": 1, "citations": [{"arxiv_id": "2401.00002", "verdict": "supported"}], "covered": True}],
    "missing verdict": [GOOD, {"claim_index": 1, "citations": []}],
}


@pytest.mark.parametrize("case", sorted(BAD_SECOND))
def test_an_incomplete_verdict_changes_nothing_and_degrades_the_run(case):
    FakeChat.script["verifier"] = lambda m, n: json.dumps({"claims": BAD_SECOND[case]})
    first, second = "A shows it [2401.00001].", "B shows it [2401.00002]."
    out = run(f"{first} {second}", groups([ex("2401.00001", 1), ex("2401.00002", 1)]))
    assert claim(out, first)["action"] == "dropped"                       # the complete one still counts
    assert claim(out, second)["action"] == "unchecked" and out["verified_answer"] == second
    assert out["verification"]["counts"]["unchecked_citations"] == 1
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]


@pytest.mark.parametrize("value", [
    {"unrelated": "2501.16945"}, ["2501.16945"], 2501.16945, "see 2501.16945 here", "[2501.16945", None,
    "2501.16945, 2605.22719",
])
def test_a_malformed_citation_id_never_authorizes_a_deletion(value):
    """Review of the step 1 build: only a string that is exactly one ID names it."""
    FakeChat.script["verifier"] = lambda m, n: json.dumps({"claims": [
        {"claim_index": 0, "citations": [{"arxiv_id": value, "verdict": "unsupported", "reason": "r"}]}]})
    out = run(PLANTED, groups([TOOLFACTORY]))
    assert out["verified_answer"] == PLANTED and claim(out, PLANTED)["action"] == "unchecked"
    assert out["verification_status"] == "needs_revision"
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "partial")]


@pytest.mark.parametrize("value", ["2501.16945", "2501.16945v2", "[2501.16945]", " [ 2501.16945v1 ] "])
def test_an_exact_id_string_is_read(value):
    FakeChat.script["verifier"] = lambda m, n: json.dumps({"claims": [
        {"claim_index": 0, "citations": [{"arxiv_id": value, "verdict": "unsupported", "reason": "r"}]}]})
    out = run(PLANTED, groups([TOOLFACTORY]))                             # one claim: claim_index 0
    assert claim(out, PLANTED)["action"] == "dropped" and not out.get("degraded")


def test_identical_duplicate_entries_count_once():
    entry = {"claim_index": 0, "citations": [{"arxiv_id": "2401.00001", "verdict": "supported", "reason": "r"}], "covered": True}
    FakeChat.script["verifier"] = lambda m, n: json.dumps({"claims": [entry, entry]})
    out = run("A shows it [2401.00001].", groups([ex("2401.00001", 1)]))
    assert out["verification_status"] == "passed" and not out.get("degraded")


def test_a_provider_failure_leaves_the_answer_unchecked_and_unchanged():
    FakeChat.script["verifier"] = always(503)
    draft = f"{IOI_SENTENCE} {PLANTED}"
    out = run(draft, groups([IOI], [TOOLFACTORY]))
    assert out["verified_answer"] == draft and out["verification_status"] == "needs_revision"
    assert {c["action"] for c in out["verification"]["claims"]} == {"unchecked"}
    assert all(c["problem"].startswith("batch failed") for c in out["verification"]["claims"])
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "fallback")]
    assert out["citations"] == ["2501.16945", "2605.22719"]


def test_a_fatal_provider_error_stops_the_remaining_batches():
    """Review of the step 1 build: after a 401 no further batch is sent; the rest are unsent and unchecked."""
    FakeChat.script["verifier"] = always(401)
    ids = [f"2401.{i:05d}" for i in range(1, 19)]
    draft = " ".join(f"Paper {i} shows result {i} [{aid}]." for i, aid in enumerate(ids))
    out = run(draft, groups([ex(a, 1) for a in ids]))
    assert len(prompts()) == 1                                            # one request, none after it
    v = out["verification"]
    assert v["fatal"] == "HTTP 401" and [b["sent"] for b in v["batches"]] == [True, False, False]
    assert {c["action"] for c in v["claims"]} == {"unchecked"}
    assert all(c["problem"].startswith("not sent") for c in v["claims"][6:])
    assert out["verified_answer"] == draft and out["verification_status"] == "needs_revision"
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "fallback")]


def test_a_non_fatal_failure_still_tries_the_next_batch():
    ids = [f"2401.{i:05d}" for i in range(1, 8)]
    draft = " ".join(f"Paper {i} shows result {i} [{aid}]." for i, aid in enumerate(ids))
    good = verifier_by_text()
    FakeChat.script["verifier"] = lambda m, n: always(503)(m, n) if n < 5 else good(m, n)   # the client's 5 tries
    out = run(draft, groups([ex(a, 1) for a in ids]))
    assert [b["sent"] for b in out["verification"]["batches"]] == [True, True]
    assert [b["ok"] for b in out["verification"]["batches"]] == [False, True]


def test_a_cut_off_reply_is_never_accepted(monkeypatch):
    real = tam.usage_metadata
    monkeypatch.setattr(tam, "usage_metadata", lambda model, **kw: real(model, finish="length"))
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "unsupported")
    out = run(PLANTED, groups([TOOLFACTORY]))
    assert len(prompts()) == 2                                            # the stricter retry, then the fallback
    assert out["verified_answer"] == PLANTED and claim(out, PLANTED)["action"] == "unchecked"
    assert [(d["node"], d["kind"]) for d in out["degraded"]] == [("verifier", "fallback")]


def test_a_malformed_reply_gets_one_stricter_retry():
    good = verifier_by_text(verdict=lambda s, a, n: "unsupported")
    FakeChat.script["verifier"] = lambda m, n: "not json at all" if n == 0 else good(m, n)
    out = run(f"{IOI_SENTENCE} {PLANTED}", groups([IOI], [TOOLFACTORY]))
    first, second = prompts()
    assert first.startswith(verifier.FIRST_ASK) and second.startswith(verifier.RETRY_ASK)
    assert out["verified_answer"] == verifier.WITHDRAWN_ANSWER and not out.get("degraded")
    assert out["verification"]["batches"][0]["request_key"] == out["verification"]["batches"][0]["attempt_keys"][1]


# ── A withdrawn answer through run_agent and scoring (review blocker 1) ──────

def withdrawing_world():
    FakeChat.script["synthesizer"] = lambda m, n: json.dumps({
        "answer": "Overall, both ideas matter for practical systems. A improves speed [2401.00001]. B reduces memory [2401.00002].",
        "citations": ["2401.00001", "2401.00002"]})
    FakeChat.script["verifier"] = verifier_by_text(verdict=lambda s, a, n: "unsupported")


def test_run_agent_returns_the_withdrawn_notice_never_the_draft():
    withdrawing_world()
    result = graph.run_agent("What do A and B do?")
    assert result["answer"] == verifier.WITHDRAWN_ANSWER                   # not the draft, not its uncited sentence
    assert "A improves speed" not in result["answer"] and result["citations"] == []
    assert result["verification"]["withdrawn"] and result["verification_status"] == "failed"
    assert "A improves speed [2401.00001]" in result["verification"]["draft_answer"]
    assert agent_eval.classify(result) == "withdrawn"
    assert agent_eval.credited_citations("withdrawn", result["citations"], result["answer"], "inline") == []


def test_a_withdrawn_answer_earns_nothing_and_its_draft_is_scored_apart(tmp_path):
    withdrawing_world()
    item = {"id": "Q1", "question": "What do A and B do?", "type": "bridge", "difficulty": "easy", "hops": 2,
            "required_papers": ["2401.00001", "2401.00003"]}
    record = agent_eval.evaluate_question(item, graph.run_agent, llm_client.track_usage,
                                          {"2401.00001", "2401.00002", "2401.00003"}, "run")
    assert record["outcome"] == "withdrawn" and record["cited_papers"] == [] and record["citation_recall"] == 0.0
    s = agent_eval.summarize([record])
    assert s["outcomes"]["withdrawn"] == 1 and s["outcomes"]["synthesis_failed"] == 0 and s["citing_answers"] == 0
    assert s["writer_gate"]["questions_with_live_synthesis"] == 1       # the writer did answer; the verifier withdrew it
    v = s["verifier"]
    assert v["withdrawn"] == 1 and v["dropped"] == 2
    assert v["draft_inline"]["citation_recall_all"] == 0.5 and v["draft_inline"]["papers_cited"] == 2
    assert v["final_inline"]["citation_recall_all"] == 0.0 and v["final_inline"]["papers_cited"] == 0
    assert v["papers_removed_gold"] == 1 and v["papers_removed_not_gold"] == 1
    path = tmp_path / "report.json"
    path.write_text(json.dumps({"questions": [record]}), encoding="utf-8")
    again = agent_eval.rescore(path, "inline")
    assert again["questions"][0]["outcome"] == "withdrawn" and again["questions"][0]["cited_papers"] == []
    assert again["summary"]["verifier"]["draft_inline"] == v["draft_inline"]
    assert again["summary"]["verifier"]["final_inline"] == v["final_inline"]


class _App:
    def __init__(self, state):
        self.state = state

    def invoke(self, initial):
        return dict(self.state)


@pytest.mark.parametrize("final, expected", [
    ({"draft_answer": "Draft [2401.00001]."}, "Draft [2401.00001]."),                       # no verifier result
    ({"draft_answer": "Draft [2401.00001].", "verified_answer": ""}, ""),                   # set, even if empty
    ({"draft_answer": "Draft [2401.00001].", "verified_answer": "Checked."}, "Checked."),
])
def test_only_a_missing_verifier_result_falls_back_to_the_draft(monkeypatch, final, expected):
    monkeypatch.setattr(graph, "compiled_graph", lambda: _App(final))
    assert graph.run_agent("q")["answer"] == expected


# ── The writer's removed unretrieved IDs are recorded (Q067's typo) ──────────

def test_the_writers_removed_unretrieved_ids_reach_the_report():
    FakeChat.script["synthesizer"] = lambda m, n: json.dumps({
        "answer": "A improves speed [2401.00001]. Tools help [2501.22719].", "citations": ["2401.00001"]})
    item = {"id": "Q1", "question": "What is A?", "type": "bridge", "difficulty": "easy", "hops": 1,
            "required_papers": ["2401.00001"]}
    record = agent_eval.evaluate_question(item, graph.run_agent, llm_client.track_usage, {"2401.00001"}, "run")
    assert record["synthesis_unretrieved_ids"] == ["2501.22719"]
    assert agent_eval.summarize([record])["verifier"]["writer_unretrieved_ids_removed"] == 1
