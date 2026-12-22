import time

from langchain_core.messages import SystemMessage, HumanMessage

from src.agents.llm_client import LLMUnavailable, get_llm
from src.agents.agent_utils import mark_degraded, parse_json_robust
from src.agents.citations import cited_ids, remove_ids
from src.agents.schemas import SynthesizerOutput
from src.agents.state import AgentState
from src.config import (
    OPENROUTER_API_KEY, SYNTHESIZER_MAX_TOKENS, SYNTHESIZER_RETRY_MAX_TOKENS, synthesizer_reasoning,
)

# Max chars per chunk passed to synthesizer
MAX_CHUNK_CHARS = 800
# Max chunks per sub-question passed to synthesizer
MAX_CHUNKS_PER_SQ = 6

SYSTEM_PROMPT = """You are a scientific research synthesizer for a paper retrieval system.

Your job is to write a grounded, cited answer to a research question using retrieved paper chunks.

You will receive:
- The original research question
- Sub-questions with their sufficiency status
- Retrieved chunks per sub-question (with paper titles, years, and text)

Rules:
1. Every factual claim MUST be cited inline as [arxiv_id] immediately after the claim
2. Cite a paper only for a sentence that its excerpt supports and that helps answer the user's question. This test applies to every citation. You do not need to mention every paper shown: a paper whose excerpts are about a different topic is left out (a shared word is not relevance)
3. Read every sub-question's excerpts, including those marked INSUFFICIENT: the marks are preliminary, and such a group can still hold evidence for part of the question
4. Address every part of the question
5. When a part of the question asks how two things connect, or assumes that one thing motivated, caused or explains another, and no excerpt states that connection: do not state the connection as fact anywhere in the answer, cited or uncited, including the opening sentence. State what the excerpts do show, with citations, and say in one uncited sentence that the papers do not state the connection
6. A cited sentence states only what its excerpt shows: do not open it with, or add to it, a framing, motivation or connection that the excerpt does not state (for example, do not write "Regarding the use of X for Y, ..." when the excerpt is only about Y). Put an unstated connection in the separate uncited sentence of rule 5
7. Write in clear academic prose — not bullet points
8. Citations go inline immediately after the claim they support: "X was shown [1706.03762]"
9. Return ONLY valid JSON, no preamble, no markdown
10. Do NOT mention any technique or finding not explicitly in the provided chunks
11. If an excerpt only names a technique without details, cite it only for a sentence that states just that, and only if that sentence helps answer the question

Return this exact structure:
{
  "answer": "Full answer text with inline [arxiv_id] citations",
  "citations": ["arxiv_id_1", "arxiv_id_2", ...]
}

Citation format: [arxiv_id] e.g. [1706.03762]
The citations list should contain all unique arxiv_ids cited in the answer."""

# Hard cap on chunks across all sub-questions
MAX_TOTAL_CHUNKS = 20

# synthesis_status values (plan 4.0): the eval counts anything but "ok" as a failed answer
SYNTHESIS_OK = "ok"
SYNTHESIS_FAILED = "failed"            # every attempt failed; the answer is the "Unable to synthesize" text
SYNTHESIS_NO_EVIDENCE = "no_evidence"  # nothing was retrieved, so no LLM call was made


def _select_synthesis_evidence(
    sub_questions: list[str],
    retrieved_chunks: dict,
    critic_results: dict,
    max_chunks: int = MAX_CHUNKS_PER_SQ,
    max_chars: int = MAX_CHUNK_CHARS
) -> list[dict]:
    """
    The evidence the synthesizer is shown, exactly as shown (plan 4.0): one group per
    sub-question, in order, with its sufficiency status and the chunks sent. Only hybrid
    chunks are sent (abstract supplements are not), at most max_chunks per sub-question
    and MAX_TOTAL_CHUNKS in all, each cut to max_chars ("..." added when cut).
    _format_chunks_for_synthesis renders these groups as the prompt text, so the record
    and the prompt come from the same data.
    """
    groups = []
    total_chunks_sent = 0

    for sq in sub_questions:
        if total_chunks_sent >= MAX_TOTAL_CHUNKS:
            break

        result = critic_results.get(sq, {})
        decision = result.get("decision", "unknown")
        status = "SUFFICIENT" if decision == "sufficient" else "INSUFFICIENT"
        group = {"sub_question": sq, "status": status, "chunks": []}
        groups.append(group)

        chunks = retrieved_chunks.get(sq, [])
        hybrid = [c for c in chunks if c.retrieval_method == "hybrid"]

        for chunk in hybrid[:max_chunks]:
            if total_chunks_sent >= MAX_TOTAL_CHUNKS:
                break
            text = chunk.text[:max_chars].strip()
            truncated = len(chunk.text) > max_chars
            if truncated:
                text += "..."
            group["chunks"].append({
                "chunk_id": chunk.chunk_id,
                "arxiv_id": chunk.arxiv_id,
                "title": chunk.title[:70],
                "year": chunk.year,
                "section": chunk.section[:50],
                "text": text,
                "truncated": truncated,
            })
            total_chunks_sent += 1

    return groups


def render_excerpt(chunk: dict) -> str:
    """One selected excerpt as prompt text. The critic shows its excerpts the same way (plan 4.5)."""
    return (
        f"\n[{chunk['arxiv_id']}] {chunk['title']} ({chunk['year']})"
        f"\nSection: {chunk['section']}"
        f"\nText: {chunk['text']}"
    )


def writer_slices(sub_questions: list[str], retrieved_chunks: dict) -> dict:
    """
    Per sub-question, the excerpts the writer would be shown now (plan 4.5): the writer's own
    selection over all sub-questions, in order, with the 20-excerpt cap applied first. A
    sub-question the cap leaves out gets []. So an earlier sub-question gaining chunks can shrink
    a later one's slice even when the later one's chunks are untouched.
    """
    slices = {sq: [] for sq in sub_questions}
    for group in _select_synthesis_evidence(sub_questions, retrieved_chunks, {}):
        slices[group["sub_question"]] = group["chunks"]
    return slices


def _render_synthesis_evidence(groups: list[dict]) -> str:
    """The prompt text for the selected evidence groups."""
    lines = []
    for group in groups:
        lines.append(f"\n--- Sub-question [{group['status']}]: {group['sub_question']} ---")
        if not group["chunks"]:
            lines.append("No chunks retrieved for this sub-question.")
            continue
        for chunk in group["chunks"]:
            lines.append(render_excerpt(chunk))
    return "\n".join(lines)


def _format_chunks_for_synthesis(
    sub_questions: list[str],
    retrieved_chunks: dict,
    critic_results: dict,
    max_chunks: int = MAX_CHUNKS_PER_SQ,
    max_chars: int = MAX_CHUNK_CHARS
) -> str:
    """
    Format all retrieved chunks for the synthesizer prompt.
    Groups by sub-question with sufficiency status.
    Only includes hybrid chunks — abstracts supplement context silently.
    """
    return _render_synthesis_evidence(
        _select_synthesis_evidence(sub_questions, retrieved_chunks, critic_results, max_chunks, max_chars)
    )

class EmptyAnswer(ValueError):
    """The reply's answer field is empty (a blank answer: plan 4.3 retries it with a bigger budget)."""


# Plan 4.3: what was wrong with a reply, and which single retry it gets
TRUNCATED = "truncated"                    # finish_reason length: cut off, even if what came back parses
BLANK = "blank"                            # no text, or an empty answer field
BLANK_AFTER_CLEANUP = "blank_after_cleanup"   # citation cleanup left nothing
MALFORMED = "malformed"                    # complete, but not valid JSON or not a valid answer
UNAVAILABLE = "unavailable"                # the client gave up (plan 4.1): no retry here
BIGGER_BUDGET = {TRUNCATED, BLANK, BLANK_AFTER_CLEANUP}   # retried with SYNTHESIZER_RETRY_MAX_TOKENS
DEGRADED_KIND = {TRUNCATED: "truncated", BLANK: "blank_answer", BLANK_AFTER_CLEANUP: "blank_answer",
                 MALFORMED: "malformed", UNAVAILABLE: "fallback"}


def _reasoning_body():
    """The request's reasoning setting (plan 4.3): none for "default" (the model's own), else the effort."""
    effort = synthesizer_reasoning()
    return None if effort == "default" else {"reasoning": {"effort": effort}}


def _check_reply(response, retrieved_chunks: dict):
    """
    (output, problem, error) for one reply. finish_reason is checked before anything is accepted:
    a reply cut off at the budget can still hold parseable JSON (parse_json_robust trims to the
    last brace), so it is never accepted (review of Stage B).
    """
    finish = (getattr(response, "response_metadata", None) or {}).get("finish_reason")
    raw = response.content.strip() if isinstance(response.content, str) else ""
    if finish == "length":
        return None, TRUNCATED, f"finish_reason=length ({len(raw)} chars came back)"
    if not raw:
        return None, BLANK, "empty reply"
    try:
        output = _validate_synthesizer_output(_parse_synthesizer_response(raw), retrieved_chunks)
    except EmptyAnswer as exc:
        return None, BLANK, f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        return None, MALFORMED, f"{type(exc).__name__}: {exc}"
    if not output.answer.strip():
        # non-empty before citation cleanup, empty after it (e.g. "[7]", or only papers not retrieved)
        return None, BLANK_AFTER_CLEANUP, "ValueError: answer empty after citation cleanup"
    return output, None, ""


def _parse_synthesizer_response(raw: str) -> dict:
    """Parse LLM response to JSON with robust fallback strategies."""
    return parse_json_robust(raw)

def _validate_synthesizer_output(
    parsed: dict,
    retrieved_chunks: dict
) -> SynthesizerOutput:
    """
    Validate synthesizer output.
    - Ensure answer is non-empty
    - Fix malformed citations (space inside brackets, missing closing bracket)
    - Remove non-arxiv numeric citations
    - Extract citations from answer text if citations list is missing
    - Verify citations reference papers actually in retrieved chunks
    """
    import re

    answer = parsed.get("answer", "").strip()
    if not answer:
        raise EmptyAnswer("Synthesizer returned empty answer")

    # Step 1: Remove non-arxiv numeric citations like [7], [17], [1, 2]
    answer = re.sub(r'\[(\d{1,3}(?:,\s*\d{1,3})*)\]', '', answer)

    # Step 1b: Fix malformed arxiv citations
    # Case A: space inside brackets e.g. [2503.11108 ] → [2503.11108]
    answer = re.sub(r'\[(\d{4}\.\d{4,5})\s+\]', r'[\1]', answer)
    # Case B: missing closing bracket e.g. [2503.11108 . → [2503.11108].
    # Only an unclosed bracket: no "]" before the next "[" or the end. "[A , B]" and "[A and B]"
    # are closed groups, left whole for the citation reader (plan 4.2)
    answer = re.sub(r'\[(\d{4}\.\d{4,5})\s+(?=[^\[\]]*(?:\[|$))', r'[\1] ', answer)

    answer = re.sub(r'\s+', ' ', answer).strip()

    # Step 2: Extract arxiv IDs from cleaned answer, every ID of a grouped citation included
    cited_in_text = set(cited_ids(answer))

    # Get citations list from LLM or derive from text
    raw_citations = parsed.get("citations", [])
    if isinstance(raw_citations, list) and raw_citations:
        citations = [str(c).strip() for c in raw_citations if c]
    else:
        citations = list(cited_in_text)

    # Add any citations found in text but missing from list
    all_citations = list(set(citations) | cited_in_text)

    # Verify citations are from retrieved chunks
    valid_arxiv_ids = set()
    for chunks in retrieved_chunks.values():
        for chunk in chunks:
            valid_arxiv_ids.add(chunk.arxiv_id)

    verified_citations = [c for c in all_citations if c in valid_arxiv_ids]
    invalid = [c for c in all_citations if c not in valid_arxiv_ids]

    if invalid:
        print(f"  WARNING: {len(invalid)} citations not in retrieved chunks: {invalid}")
        # In a group only the unsupported IDs go; the supported ones stay (plan 4.2)
        answer = remove_ids(answer, invalid)
        answer = re.sub(r'\s+', ' ', answer).strip()
    return SynthesizerOutput(
        answer=answer,
        citations=verified_citations,
        removed_unretrieved=sorted(invalid),
    )

def _evidence_gaps(sub_questions: list[str], critic_results: dict) -> str:
    """
    The sub-questions the critic judged insufficient, as one sentence ("" when there are none).
    Plan 4.4: stored in state as `evidence_gaps` (now declared) and returned by run_agent; it is
    not added to the answer.
    """
    return _ensure_gaps_acknowledged("", sub_questions, critic_results)[1]


def _ensure_gaps_acknowledged(
    answer: str,
    sub_questions: list[str],
    critic_results: dict
) -> tuple[str, str]:
    """
    Returns (clean_answer, gap_text) separately.
    Gap text is stored in state but NOT appended to answer.
    """
    insufficient = [
        sq for sq in sub_questions
        if critic_results.get(sq, {}).get("decision") == "insufficient"
    ]

    if not insufficient:
        return answer, ""

    gap_text = (
        "Evidence was insufficient for the following aspects: "
        + "; ".join(sq[:80] for sq in insufficient)
        + ". These aspects could not be fully addressed from the available papers."
    )

    return answer, gap_text

FIRST_ASK = "Synthesize an answer:\n\n"
STRICT_ASK = "Synthesize answer. Return ONLY valid JSON with answer and citations fields. No markdown.\n\n"


def writer_messages(prompt_context: str) -> tuple[list, list]:
    """The writer's first-try and stricter-retry messages for one prompt context."""
    return ([SystemMessage(content=SYSTEM_PROMPT), HumanMessage(content=FIRST_ASK + prompt_context)],
            [SystemMessage(content=SYSTEM_PROMPT), HumanMessage(content=STRICT_ASK + prompt_context)])


def write_with_retries(llm, first_messages: list, stricter_messages: list, retrieved_chunks: dict):
    """
    Plan 4.3: at most one retry. A reply cut off (finish_reason length) or blank (also blank after
    citation cleanup) is re-sent unchanged with the bigger budget; a complete but malformed reply
    gets the stricter instructions; an unavailable provider falls back at once (4.1). Shared by
    run_synthesizer and eval/writer_probe.py (plan 4.7 step 2d), so the probe writes as the agent does.
    Returns (output or None, problem, last_error, attempts).
    """
    output = None
    last_error = None
    problem = None
    attempts = []
    for attempt in (1, 2):
        if attempt == 1:
            client, messages = llm, first_messages
        elif problem in BIGGER_BUDGET:
            print(f"  Retrying synthesizer with {SYNTHESIZER_RETRY_MAX_TOKENS} tokens ({problem})...")
            client, messages = llm.with_max_tokens(SYNTHESIZER_RETRY_MAX_TOKENS), first_messages
        else:
            print(f"  Retrying synthesizer with stricter instructions ({problem})...")
            time.sleep(1)
            client, messages = llm, stricter_messages
        try:
            response = client.invoke(messages)
        except LLMUnavailable as e:
            # The client already retried (plan 4.1): fall back now, without a second request
            problem, last_error = UNAVAILABLE, str(e)
            attempts.append({"attempt": attempt, "max_tokens": client.settings["max_tokens"], "problem": UNAVAILABLE})
            print(f"  Synthesizer: LLM unavailable [{type(e).__name__}]: {e}")
            break
        output, problem, error = _check_reply(response, retrieved_chunks)
        attempts.append({"attempt": attempt, "max_tokens": client.settings["max_tokens"],
                         "finish_reason": (response.response_metadata or {}).get("finish_reason"),
                         "problem": problem})
        if output is not None:
            break
        last_error = error
        print(f"  Synthesizer attempt {attempt} failed ({problem}): {error}")
    return output, problem, last_error, attempts


def writer_llm():
    """The writer's client with its settings (plan 4.3); the writer probe checks stored requests against it."""
    return get_llm("synthesizer", temperature=0.1, max_tokens=SYNTHESIZER_MAX_TOKENS, extra_body=_reasoning_body())


def run_synthesizer(state: AgentState) -> AgentState:
   
    """
    Generate a grounded, cited answer from retrieved chunks.

    Strategy:
    - Use top MAX_CHUNKS_PER_SQ hybrid chunks per sub-question
    - Explicitly acknowledge gaps for insufficient sub-questions
    - Verify all citations reference retrieved papers
    - Retry once on parse failure
    - Fall back to structured unavailable message on total failure

    Updates state with:
    - draft_answer
    - citations
    - reasoning_trace entry
    """

    # Preflight check
    if not OPENROUTER_API_KEY:
        raise ValueError("OPENROUTER_API_KEY not found in .env — cannot run synthesizer")
    
    original_query = state["original_query"]
    sub_questions = state.get("sub_questions", [])
    retrieved_chunks = state.get("retrieved_chunks", {})
    critic_results = state.get("critic_results", {})
    retrieval_iterations = state.get("retrieval_iterations", 0)

    if not retrieved_chunks:
        print("  WARNING: No retrieved chunks — cannot synthesize")
        updated = dict(state)
        updated["draft_answer"] = "Insufficient evidence retrieved to answer this question."
        updated["citations"] = []
        updated["synthesis_evidence"] = []
        updated["synthesis_status"] = SYNTHESIS_NO_EVIDENCE
        updated["synthesis_error"] = ""
        updated["evidence_gaps"] = _evidence_gaps(sub_questions, critic_results)
        updated["reasoning_trace"] = state.get("reasoning_trace", []) + [{
            "step": "synthesize", "iteration": retrieval_iterations, "answer_length": len(updated["draft_answer"]),
            "citation_count": 0, "citations": [], "synthesis_status": SYNTHESIS_NO_EVIDENCE,
            "evidence_gaps": updated["evidence_gaps"],
        }]
        return updated

    # Plan 4.3: a budget well above answer + reasoning, and the reasoning setting from config
    llm = writer_llm()
    # Build evidence text (and keep exactly what is sent, plan 4.0)
    evidence_groups = _select_synthesis_evidence(sub_questions, retrieved_chunks, critic_results)
    evidence_text = _render_synthesis_evidence(evidence_groups)

    # Build sufficiency summary for prompt
    sufficient_count = sum(
        1 for sq in sub_questions
        if critic_results.get(sq, {}).get("decision") == "sufficient"
    )
    total_count = len(sub_questions)

    prompt_context = (
        f"Original question: {original_query}\n\n"
        f"Evidence coverage: {sufficient_count}/{total_count} sub-questions "
        f"have sufficient evidence.\n\n"
        f"Retrieved evidence:\n{evidence_text}"
    )

    first_messages, stricter_messages = writer_messages(prompt_context)
    output, problem, last_error, attempts = write_with_retries(llm, first_messages, stricter_messages, retrieved_chunks)

    synthesis_status = SYNTHESIS_OK if output is not None else SYNTHESIS_FAILED

    # Fallback
    if output is None:
        print(f"  Synthesizer fallback — minimal answer")
        print(f"  Last error: {last_error}")

        output = SynthesizerOutput(
            answer=(
                f"Unable to synthesize a complete answer for: {original_query}. "
                f"Evidence was retrieved but synthesis failed. "
                f"Please try rephrasing the question."
            ),
            citations=[]
        )

    gap_text = _evidence_gaps(sub_questions, critic_results)

    # Build trace entry
    trace_entry = {
        "step": "synthesize",
        "iteration": retrieval_iterations,
        "answer_length": len(output.answer),
        "citation_count": len(output.citations),
        "citations": output.citations,
        "coverage": f"{sufficient_count}/{total_count}",
        "synthesis_status": synthesis_status,
        "evidence_gaps": gap_text,
        "attempts": attempts,          # plan 4.3: budget, finish_reason and problem per attempt
        "unretrieved_ids_removed": output.removed_unretrieved,   # plan 4.7, record only
    }

    # Update state
    updated_state = dict(state)
    updated_state["draft_answer"] = output.answer
    updated_state["citations"] = output.citations
    updated_state["evidence_gaps"] = gap_text
    # Plan 4.4: the trace entry was built but never appended
    updated_state["reasoning_trace"] = state.get("reasoning_trace", []) + [trace_entry]
    updated_state["synthesis_evidence"] = evidence_groups
    updated_state["synthesis_status"] = synthesis_status
    updated_state["synthesis_error"] = last_error if synthesis_status == SYNTHESIS_FAILED else ""
    if synthesis_status == SYNTHESIS_FAILED:
        mark_degraded(updated_state, state, "synthesizer",
                      f"fallback answer ('Unable to synthesize') after {len(attempts)} attempt(s): {last_error}",
                      kind=DEGRADED_KIND.get(problem, "fallback"))

    print(f"\n  Answer ({len(output.answer)} chars, {len(output.citations)} citations):")
    print(f"  {output.answer[:300]}...")
    print(f"\n  Citations: {output.citations}")

    return updated_state


if __name__ == "__main__":
    from src.agents.decomposer import run_decomposer
    from src.agents.retriever_node import run_retriever_node
    from src.agents.critic import run_critic
    from src.agents.reformulator import run_reformulator

    test_queries = [
        # Q002 - should have sufficient evidence
        "How did rotary position embeddings introduced in RoFormer influence later work on linear attention mechanisms?",
        # Q011 - hard 3-hop, perfect recall in eval
        "What role does knowledge distillation play in making large language models more efficient?",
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

        # Decompose
        state = run_decomposer(state)

        # Retrieve
        state = run_retriever_node(state)

        # Critique
        state = run_critic(state)

        # Reformulate if needed (max 1 loop)
        if state["critic_decision"] == "insufficient":
            prev_iter = state.get("current_iteration", 0)
            state = run_reformulator(state)
            if state.get("current_iteration", 0) > prev_iter:
                state = run_retriever_node(state)
                state = run_critic(state)

        # Synthesize
        state = run_synthesizer(state)

        print(f"\n  Final answer:")
        print(f"  {state['draft_answer']}")
        print(f"\n  Citations ({len(state['citations'])}):")
        for c in state["citations"]:
            print(f"    [{c}]")