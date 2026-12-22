import hashlib
import json
import time

from langchain_core.messages import SystemMessage, HumanMessage

from src.agents.llm_client import LLMUnavailable, get_llm, request_fingerprint
from src.agents.agent_utils import mark_degraded, parse_json_robust
from src.agents.schemas import CriticOutput, SubQuestionCriticResult
from src.agents.state import AgentState
from src.agents.synthesizer import render_excerpt, writer_slices


NOT_EVALUATED = "Sub-question not evaluated by critic"
DECISIONS = ("sufficient", "insufficient")
CRITIC_TEMPERATURE = 0.0
CRITIC_MAX_TOKENS = 1024        # eval/critic_probe.py checks a stored request against these

# Plan 4.5: the critic judges exactly the excerpts the writer will be shown (the writer's own
# selection, up to 6 x 800 characters per sub-question, 20 in all), not 2 x 500 characters plus
# titles. It is sent only the sub-questions it must judge: a sufficient verdict carries over while
# its excerpts are unchanged. Rule 5 (review of Stage C step 2, Q067): a sub-question about a
# relation is sufficient only if an excerpt states the relation, not just each topic on its own.
SYSTEM_PROMPT = """You are a retrieval quality critic for a scientific paper RAG system.

Your job is to evaluate whether the retrieved excerpts contain sufficient evidence to answer each sub-question.

For each sub-question you will receive:
- The sub-question index and text
- The excerpts the answer writer will be shown for it (arXiv ID, title, year, section, text)

Evaluation rules:
1. Mark "sufficient" if at least 1 excerpt contains DIRECT evidence for the sub-question's core claim
2. Mark "insufficient" if no excerpt contains direct evidence — generic background does not count
3. Direct evidence means: specific methods, results, comparisons, or mechanisms that directly address the sub-question
4. Topic drift counts as insufficient: excerpts about a related topic that don't answer the specific question
5. A relation needs evidence of the relation: if the sub-question asks how one thing motivated, caused, explains, influenced, enabled or relates to another, mark "sufficient" only if an excerpt states that connection. Evidence about each thing on its own is insufficient, even if both are present; name the missing connection in missing_evidence (e.g. "link between X and Y")
6. Be specific in your reasoning — state exactly what evidence was found or what is missing

Return ONLY valid JSON, no preamble, no markdown.

Return this EXACT structure — one result for every sub-question you receive, identified by sub_question_index (integer):
{
  "results": [
    {
      "sub_question_index": 0,
      "decision": "sufficient",
      "reason": "specific explanation of evidence found",
      "missing_evidence": []
    },
    {
      "sub_question_index": 1,
      "decision": "insufficient",
      "reason": "specific explanation of what is missing",
      "missing_evidence": ["concept A", "concept B"]
    }
  ]
}"""


def _format_excerpts_for_critic(index: int, sub_question: str, excerpts: list[dict]) -> str:
    """One sub-question's block: its excerpts exactly as the writer will see them (plan 4.5)."""
    if not excerpts:
        return f"[{index}] Sub-question: {sub_question}\nNo excerpts for this sub-question."
    return "\n".join([f"[{index}] Sub-question: {sub_question}", *(render_excerpt(c) for c in excerpts)])


def evidence_key(excerpts: list[dict]) -> str:
    """Fingerprint of a writer slice: its chunk IDs and excerpt texts, in order (plan 4.5)."""
    return hashlib.sha256(json.dumps([[c["chunk_id"], c["text"]] for c in excerpts]).encode("utf-8")).hexdigest()


def _parse_critic_response(raw: str) -> dict:
    return parse_json_robust(raw)


def _normalize_missing_evidence(raw: object) -> list[str]:
    """Normalize missing_evidence to list[str] regardless of LLM output format."""
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, list):
        return [str(m) for m in raw if m]
    return []


def _valid_index(idx, n: int):
    """
    A result's sub_question_index if it names one of the n sub-questions sent, else None. Only an
    integer (or a string of digits) counts: 1.7, True or -1 are not read as an index (review of
    Stage C step 1), so a malformed result can't fill another sub-question's slot.
    """
    if isinstance(idx, bool):
        return None
    if isinstance(idx, int):
        value = idx
    elif isinstance(idx, str) and idx.strip().isascii() and idx.strip().isdigit():
        value = int(idx.strip())          # ASCII digits only: "²" passes isdigit() but int() rejects it
    else:
        return None
    return value if 0 <= value < n else None


def _index_map(parsed: dict, sub_questions: list[str]) -> dict:
    """
    The reply's results by sub-question index (the dict form keyed by text is accepted too).
    Only unambiguous results count: an invalid index is dropped, and an index given more than once
    with different decisions is dropped altogether (the first of identical duplicates is kept).
    A dropped sub-question is then unjudged: defaulted to insufficient, and the round incomplete.
    """
    raw_results = parsed.get("results", [])

    # Handle backward-compatible dict format from LLM
    if isinstance(raw_results, dict):
        converted = []
        for i, sq in enumerate(sub_questions):
            match = raw_results.get(sq)
            if match and isinstance(match, dict):
                match["sub_question_index"] = i
                converted.append(match)
        raw_results = converted

    # Build index → results, then keep only the unambiguous ones
    by_index = {}
    for item in raw_results if isinstance(raw_results, list) else []:
        if isinstance(item, dict):
            idx = _valid_index(item.get("sub_question_index"), len(sub_questions))
            if idx is not None:
                by_index.setdefault(idx, []).append(item)
    return {idx: items[0] for idx, items in by_index.items()
            if len({str(i.get("decision")) for i in items}) == 1}


def _unjudged(parsed: dict, sub_questions: list[str]) -> list[int]:
    """
    Indexes of the sub-questions sent without an explicit, valid verdict (plan 4.5): no result,
    no decision, or a decision other than "sufficient" / "insufficient". The validator defaults
    each of these to insufficient, so a round with any of them is not a complete judgement.
    """
    index_map = _index_map(parsed, sub_questions)
    return [i for i in range(len(sub_questions))
            if not isinstance(index_map.get(i), dict) or index_map[i].get("decision") not in DECISIONS]


def _validate_critic_output(
    parsed: dict,
    sub_questions: list[str]
) -> CriticOutput:
    """
    Validate parsed critic output against schema.
    Uses index-based matching — robust to LLM text paraphrasing.
    Falls back to insufficient for any missing evaluation. The overall decision is computed
    here from the verdicts (plan 4.5: the reply no longer carries one).
    """
    index_map = _index_map(parsed, sub_questions)

    validated_results = {}
    for i, sq in enumerate(sub_questions):
        item = index_map.get(i)
        if item:
            decision = item.get("decision", "insufficient")
            if decision not in ("sufficient", "insufficient"):
                decision = "insufficient"

            missing_evidence = _normalize_missing_evidence(
                item.get("missing_evidence", [])
            )

            validated_results[sq] = SubQuestionCriticResult(
                decision=decision,
                reason=item.get("reason", "No reason provided"),
                missing_evidence=missing_evidence
            )
        else:
            # Missing from LLM response — mark insufficient
            validated_results[sq] = SubQuestionCriticResult(
                decision="insufficient",
                reason=NOT_EVALUATED,
                missing_evidence=["evaluation missing"]
            )

    # Overall: insufficient if any sub-question is insufficient
    any_insufficient = any(
        r.decision == "insufficient"
        for r in validated_results.values()
    )
    overall = "insufficient" if any_insufficient else "sufficient"

    return CriticOutput(
        results=validated_results,
        overall_decision=overall
    )


def run_critic(state: AgentState) -> AgentState:
    """
    Evaluate retrieval sufficiency per sub-question.

    Strategy (plan 4.5):
    - The writer's own selection is computed over all sub-questions, in order, with its
      20-excerpt cap applied first (writer_slices). Each sub-question's slice is what the critic
      sees, exactly as the writer will see it.
    - A sufficient verdict from the last round carries over, and its sub-question is not sent,
      only while its slice is identical (evidence_key); otherwise it is judged again. Under 4.6 a
      sub-question that isn't reformulated keeps its chunks, but the cap can still shrink its slice.
    - Use indexed schema to avoid key-matching fragility
    - Mark sufficient if at least 1 excerpt has direct evidence
    - Retry once on parse failure
    - On total failure, the sub-questions sent default to insufficient; carried verdicts stay

    Updates state with:
    - critic_results, critic_decision (sufficient only if every sub-question is)
    - critic_evidence_keys: per sub-question, the slice its verdict is based on
    - critic_complete: every sub-question sent got an explicit, valid verdict (no fallback, no
      partial reply); the loop stops early on "no progress" only after a complete round
    - critic_upgrades: sub-questions insufficient in the last round and judged sufficient now
    - reasoning_trace entry
    """
    sub_questions = state.get("sub_questions", [])
    retrieved_chunks = state.get("retrieved_chunks", {})
    retrieval_iterations = state.get("retrieval_iterations", 0)

    if not sub_questions:
        print("  WARNING: No sub-questions to critique")
        updated = dict(state)
        updated["critic_decision"] = "sufficient"
        updated["critic_results"] = {}
        return updated

    previous = state.get("critic_results") or {}
    previous_keys = state.get("critic_evidence_keys") or {}
    slices = writer_slices(sub_questions, retrieved_chunks)
    keys = {sq: evidence_key(slices[sq]) for sq in sub_questions}
    carried = [sq for sq in sub_questions
               if previous.get(sq, {}).get("decision") == "sufficient" and previous_keys.get(sq) == keys[sq]]
    to_judge = [sq for sq in sub_questions if sq not in carried]

    results = {
        sq: SubQuestionCriticResult(
            decision="sufficient",
            reason=previous[sq].get("reason") or "Carried over: the excerpts are unchanged",
            missing_evidence=previous[sq].get("missing_evidence") or [],
        )
        for sq in carried
    }
    complete = True
    degraded = None          # (kind, reason)
    request_key = None       # the request whose reply gave this round's verdicts (review of Stage C step 1)
    attempt_keys = []        # every request sent this round, in order

    if to_judge:
        llm = get_llm("critic", temperature=CRITIC_TEMPERATURE, max_tokens=CRITIC_MAX_TOKENS)

        # Build evidence blocks — separator between each block; indexes are those of the list sent
        separator = "\n\n" + "=" * 50 + "\n\n"
        evidence_text = separator.join(
            _format_excerpts_for_critic(i, sq, slices[sq]) for i, sq in enumerate(to_judge))

        output = None
        unjudged = []
        last_error = None

        for attempt in range(2):
            try:
                if attempt == 0:
                    messages = [
                        SystemMessage(content=SYSTEM_PROMPT),
                        HumanMessage(
                            content=f"Evaluate retrieval sufficiency:\n\n{evidence_text}"
                        )
                    ]
                else:
                    print(f"  Retrying critic (attempt 2)...")
                    time.sleep(1)
                    messages = [
                        SystemMessage(content=SYSTEM_PROMPT),
                        HumanMessage(content=(
                            f"Evaluate retrieval sufficiency. "
                            f"Return ONLY valid JSON with indexed results array. "
                            f"No markdown, no explanation.\n\n{evidence_text}"
                        ))
                    ]

                key = request_fingerprint(llm.request(messages))   # the same key the client logs
                attempt_keys.append(key)
                response = llm.invoke(messages)
                raw = response.content.strip()
                parsed = _parse_critic_response(raw)
                output = _validate_critic_output(parsed, to_judge)
                unjudged = _unjudged(parsed, to_judge)
                request_key = key
                break

            except LLMUnavailable as e:
                # The client already retried (plan 4.1): fall back now, without a second request
                last_error = str(e)
                print(f"  Critic: LLM unavailable [{type(e).__name__}]: {e}")
                break
            except Exception as e:
                # A malformed reply: one stricter retry
                last_error = f"{type(e).__name__}: {str(e)}"
                print(f"  Critic attempt {attempt + 1} failed [{type(e).__name__}]: {e}")

        if output is None:
            # Fallback — the sub-questions sent default to insufficient; carried verdicts stay
            complete = False
            kept = f", {len(carried)} carried verdict(s) kept" if carried else ""
            degraded = ("fallback", f"all {len(to_judge)} sub-questions sent defaulted to insufficient{kept}: {last_error}")
            print(f"  Critic fallback — marking the {len(to_judge)} sub-question(s) sent insufficient")
            print(f"  Last error: {last_error}")
            for sq in to_judge:
                results[sq] = SubQuestionCriticResult(
                    decision="insufficient",
                    reason="Critic evaluation failed — defaulting to insufficient",
                    missing_evidence=["critic evaluation failed"]
                )
        else:
            results.update(output.results)
            if unjudged:
                # No result, no decision or an invalid one: defaulted to insufficient, a partial fallback
                complete = False
                degraded = ("partial", f"{len(unjudged)} of {len(to_judge)} sub-questions not judged "
                                       f"(indexes {unjudged}), defaulted to insufficient")

    results = {sq: results[sq] for sq in sub_questions}
    overall = "sufficient" if all(r.decision == "sufficient" for r in results.values()) else "insufficient"
    upgrades = sum(1 for sq in to_judge
                   if previous.get(sq, {}).get("decision") == "insufficient" and results[sq].decision == "sufficient")

    # Build trace entry: this round's actual verdicts, what each was based on, and which request
    # gave them (the cache keeps only the first reply to a repeated request, so it can't stand in)
    trace_entry = {
        "step": "critic",
        "iteration": retrieval_iterations,
        "overall_decision": overall,
        "judged": list(to_judge),
        "carried": list(carried),
        "complete": complete,
        "upgrades": upgrades,
        "request_key": request_key,
        "attempt_keys": attempt_keys,
        "evidence": {sq: {"chunk_ids": [c["chunk_id"] for c in slices[sq]], "evidence_key": keys[sq]}
                     for sq in sub_questions},
        "per_question_results": {
            sq: {
                "decision": r.decision,
                "reason": r.reason,
                "missing_evidence": r.missing_evidence,
                "carried": sq in carried,
            }
            for sq, r in results.items()
        }
    }

    # Convert Pydantic results to plain dicts for state
    critic_results_dict = {
        sq: {
            "decision": r.decision,
            "reason": r.reason,
            "missing_evidence": r.missing_evidence
        }
        for sq, r in results.items()
    }

    # Update state
    updated_state = dict(state)
    updated_state["critic_results"] = critic_results_dict
    updated_state["critic_decision"] = overall
    updated_state["critic_evidence_keys"] = keys
    updated_state["critic_complete"] = complete
    updated_state["critic_upgrades"] = upgrades
    updated_state["reasoning_trace"] = state.get("reasoning_trace", []) + [trace_entry]
    if degraded:
        kind, reason = degraded
        mark_degraded(updated_state, state, "critic", reason, kind=kind)

    # Print summary
    print(f"\n  Critic decision: {overall.upper()}"
          f" ({len(to_judge)} judged, {len(carried)} carried{'' if complete else ', incomplete'})")
    for sq, result in results.items():
        icon = "[OK]" if result.decision == "sufficient" else "[FAIL]"
        print(f"  {icon} {sq[:65]}{'  (carried)' if sq in carried else ''}")
        print(f"     {result.reason[:120]}")
        if result.missing_evidence:
            print(f"     Missing: {result.missing_evidence}")

    return updated_state


if __name__ == "__main__":
    from src.agents.decomposer import run_decomposer
    from src.agents.retriever_node import run_retriever_node

    test_queries = [
        # Should be sufficient — both papers in corpus
        "How did rotary position embeddings introduced in RoFormer influence later work on linear attention mechanisms?",
        # Likely insufficient on first pass — vocabulary mismatch
        "How do retrieval-based methods for LLM memory compare to parametric memory approaches?",
    ]

    for query in test_queries:
        print(f"\n{'='*60}")
        print(f"Query: {query}")
        print(f"{'='*60}")

        state: AgentState = {
            "original_query": query,
            "max_iterations": 3,
            "current_iteration": 0,
            "reasoning_trace": []
        }

        state = run_decomposer(state)
        state = run_retriever_node(state)
        state = run_critic(state)

        print(f"\n  Final decision: {state['critic_decision']}")
        print(f"\n  Insufficient sub-questions:")
        for sq, result in state["critic_results"].items():
            if result["decision"] == "insufficient":
                print(f"    - {sq[:65]}")
                print(f"      Missing: {result['missing_evidence']}")