import threading
from dataclasses import asdict
from typing import Literal, Optional

from langgraph.graph import StateGraph, END

from src.agents.state import AgentState
from src.agents.decomposer import run_decomposer
from src.agents.retriever_node import run_retriever_node
from src.agents.critic import run_critic
from src.agents.reformulator import run_reformulator
from src.agents.synthesizer import run_synthesizer
from src.agents.verifier import run_verifier
from src.tracing import capture_content, get_tracer, record_error

# Module-level default — overridden by state["max_iterations"] at runtime
MAX_ITERATIONS = 2

# Plan 4.0: one span per graph node ("agent.<node>"), under one "agent.run" span per question.
# The LLM client's "llm.call" spans nest under the node that made the call.
NODES = {
    "decomposer": run_decomposer,
    "retriever": run_retriever_node,
    "critic": run_critic,
    "reformulator": run_reformulator,
    "synthesizer": run_synthesizer,
    "verifier": run_verifier,
}


def traced_node(name: str, fn):
    """Run a graph node inside its own span. The tracer is looked up per call, so tracing
    turned on after the graph was compiled still records."""
    def node(state: AgentState) -> AgentState:
        with get_tracer(__name__).start_as_current_span(f"agent.{name}", record_exception=False, set_status_on_exception=False) as span:
            span.set_attribute("agent.node", name)
            span.set_attribute("agent.iteration", state.get("current_iteration", 0))
            span.set_attribute("agent.retrieval_iterations", state.get("retrieval_iterations", 0))
            try:
                updated = fn(state)
            except Exception as exc:
                record_error(span, exc)      # the type always; the message only with content capture
                raise
            if name == "synthesizer" and updated.get("synthesis_status"):
                span.set_attribute("agent.synthesis_status", updated["synthesis_status"])
            if name == "critic" and updated.get("critic_decision"):
                span.set_attribute("agent.critic_decision", updated["critic_decision"])
            if name == "verifier" and updated.get("verification_status"):
                span.set_attribute("agent.verification_status", updated["verification_status"])
            return updated
    node.__name__ = f"traced_{name}"
    return node


def route_after_critic(state: AgentState) -> Literal["reformulator", "synthesizer"]:
    """
    Routing decision after critic evaluation.

    Rules:
    - If budget exhausted → synthesizer (forced)
    - If all sub-questions sufficient → synthesizer
    - If a repeat round (after a reformulation) was judged completely and turned no sub-question
      sufficient → synthesizer (plan 4.5: no progress). An incomplete judgement (a critic
      fallback, or a reply missing a verdict) never counts as no progress.
    - Otherwise → reformulator

    Uses state["max_iterations"] for budget, falls back to module constant.
    """
    critic_decision = state.get("critic_decision", "insufficient")
    current_iteration = state.get("current_iteration", 0)
    max_iterations = state.get("max_iterations", MAX_ITERATIONS)

    # Budget exhausted — force synthesis regardless of critic decision
    if current_iteration >= max_iterations:
        print(f"\n  Budget exhausted ({current_iteration}/{max_iterations} iterations) — proceeding to synthesis")
        return "synthesizer"

    # All sufficient — proceed to synthesis
    if critic_decision == "sufficient":
        print(f"\n  All sub-questions sufficient — proceeding to synthesis")
        return "synthesizer"

    # A complete repeat round with no upgrade: another round is unlikely to help (plan 4.5)
    if current_iteration > 0 and state.get("critic_complete") is True and state.get("critic_upgrades", 0) == 0:
        print(f"\n  No sub-question became sufficient this round (iteration {current_iteration}) — proceeding to synthesis")
        return "synthesizer"

    # Insufficient and budget remaining — reformulate
    print(f"\n  Insufficient evidence (iteration {current_iteration}/{max_iterations}) — reformulating")
    return "reformulator"


def route_after_reformulator(state: AgentState) -> Literal["retriever", "synthesizer"]:
    """
    Routing decision after reformulator.

    Checks last_reformulation_iteration against current_iteration to detect
    whether reformulator actually generated new queries THIS iteration.
    Stale reformulated_queries from prior iterations are ignored because
    reformulator explicitly clears them (sets last_reformulation_iteration=-1)
    when no new queries are generated.

    If new queries generated this iteration → re-retrieve
    If reformulator made no changes → synthesize with what we have
    """
    current_iteration = state.get("current_iteration", 0)
    last_reform_iter = state.get("last_reformulation_iteration", -1)
    reformulated_queries = state.get("reformulated_queries", {})

    # New queries generated this iteration — re-retrieve
    if last_reform_iter == current_iteration and reformulated_queries:
        print(f"\n  {len(reformulated_queries)} new reformulated queries (iteration {current_iteration}) — re-retrieving")
        return "retriever"

    # No new queries — proceed to synthesis
    print(f"\n  No new queries from reformulator this iteration — proceeding to synthesis")
    return "synthesizer"


def build_graph() -> StateGraph:
    """
    Build the PaperPilot agent graph.

    Flow:
    START -> decomposer -> retriever -> critic -> [route_after_critic]
                                           |
                              sufficient --+--> synthesizer -> verifier -> END
                                           |
                             insufficient --+--> reformulator -> [route_after_reformulator]
                                                      |
                                         new queries --+--> retriever (loop back)
                                                      |
                                           exhausted --+--> synthesizer -> verifier -> END
    """
    graph = StateGraph(AgentState)

    # Add nodes, each inside its own span (plan 4.0)
    for name, fn in NODES.items():
        graph.add_node(name, traced_node(name, fn))

    # Entry point
    graph.set_entry_point("decomposer")

    # Fixed edges
    graph.add_edge("decomposer", "retriever")
    graph.add_edge("retriever", "critic")
    graph.add_edge("synthesizer", "verifier")
    graph.add_edge("verifier", END)

    # Conditional edges
    graph.add_conditional_edges(
        "critic",
        route_after_critic,
        {
            "reformulator": "reformulator",
            "synthesizer": "synthesizer"
        }
    )

    graph.add_conditional_edges(
        "reformulator",
        route_after_reformulator,
        {
            "retriever": "retriever",
            "synthesizer": "synthesizer"
        }
    )

    return graph


_compiled = None
_compile_lock = threading.Lock()


def compiled_graph():
    """The compiled agent graph, built once per process (plan 4.8) instead of on every query."""
    global _compiled
    if _compiled is None:
        with _compile_lock:
            if _compiled is None:
                _compiled = build_graph().compile()
    return _compiled


def retrieved_evidence(retrieved_chunks: dict) -> dict:
    """Every chunk the agent retrieved, per sub-question, with its text (plan 4.0)."""
    return {
        sq: [asdict(c) if hasattr(c, "__dataclass_fields__") else dict(c) for c in chunks]
        for sq, chunks in (retrieved_chunks or {}).items()
    }


def run_agent(query: str, max_iterations: int = MAX_ITERATIONS, run_id: Optional[str] = None) -> dict:
    """
    Run the full PaperPilot agent on a query.
    Returns a clean result dict for the API layer.

    Args:
        query: The research question to answer
        max_iterations: Max reformulation loops before forcing synthesis
        run_id: Optional ID put on this question's root span, so one eval run's traces
            can be filtered together (plan 4.0)

    The result also carries the evidence (plan 4.0): `evidence.retrieved` holds every chunk
    retrieved per sub-question, and `evidence.synthesizer` exactly what the synthesizer was
    shown (per sub-question, the chunk excerpts sent, with chunk IDs). `synthesis_status` says
    whether an answer was written ("ok") or not ("failed", "no_evidence"), separately from the
    verifier's `verification_status`. An exception in the graph gives `error` and the status
    "not_run".
    """
    print(f"\n{'='*60}")
    print(f"PaperPilot Agent")
    print(f"Query: {query}")
    print(f"Max iterations: {max_iterations}")
    print(f"{'='*60}")

    app = compiled_graph()

    initial_state: AgentState = {
        "original_query": query,
        "max_iterations": max_iterations,
        "current_iteration": 0,
        "reasoning_trace": []
    }

    with get_tracer(__name__).start_as_current_span("agent.run", record_exception=False, set_status_on_exception=False) as span:
        span.set_attribute("agent.max_iterations", max_iterations)
        if run_id:
            span.set_attribute("paperpilot.run_id", run_id)
        if capture_content():
            span.set_attribute("agent.query", query)
        try:
            final_state = app.invoke(initial_state)
        except Exception as e:
            print(f"\n  Graph execution failed: {e}")
            record_error(span, e)
            return {
                "query": query,
                "answer": f"Agent execution failed: {str(e)}",
                "citations": [],
                "verification_status": "failed",
                "reasoning_trace": [],
                "iterations_used": 0,
                "error": str(e),
                "synthesis_status": "not_run",
                "synthesis_error": "",
                "evidence": {"retrieved": {}, "synthesizer": []},
                "evidence_gaps": "",
                "degraded": [],
                "verification": {},
                "synthesis_unretrieved_ids": [],
                "run_id": run_id,
            }
        span.set_attribute("agent.iterations_used", final_state.get("current_iteration", 0))
        span.set_attribute("agent.synthesis_status", final_state.get("synthesis_status", "unknown"))
        span.set_attribute("agent.verification_status", final_state.get("verification_status", "unknown"))
        span.set_attribute("agent.citation_count", len(final_state.get("citations", [])))
        span.set_attribute("agent.degraded_count", len(final_state.get("degraded", [])))

    # Build clean result dict for API layer. Plan 4.7 (review of its plan): the verified answer is
    # used whenever the verifier set it, even when empty or withdrawn; only a missing one falls
    # back to the draft, so rejected claims can never come back.
    answer = (final_state["verified_answer"] if "verified_answer" in final_state
              else final_state.get("draft_answer", ""))
    synth = [t for t in final_state.get("reasoning_trace", []) if t.get("step") == "synthesize"]
    result = {
        "query": query,
        "answer": answer,
        "citations": final_state.get("citations", []),
        "verification_status": final_state.get("verification_status", "unknown"),
        "reasoning_trace": final_state.get("reasoning_trace", []),
        "iterations_used": final_state.get("current_iteration", 0),
        "sub_questions": final_state.get("sub_questions", []),
        "question_type": final_state.get("question_type", ""),
        "critic_decision": final_state.get("critic_decision", ""),
        "unsupported_claims": final_state.get("unsupported_claims", []),
        "synthesis_status": final_state.get("synthesis_status", "unknown"),
        "synthesis_error": final_state.get("synthesis_error", ""),
        "evidence": {
            "retrieved": retrieved_evidence(final_state.get("retrieved_chunks", {})),
            "synthesizer": final_state.get("synthesis_evidence", []),
        },
        "evidence_gaps": final_state.get("evidence_gaps", ""),   # plan 4.4: what the evidence didn't cover
        "degraded": final_state.get("degraded", []),   # plan 4.1: every fallback, visible
        "verification": final_state.get("verification", {}),   # plan 4.7: the verifier's record
        # plan 4.7: unretrieved IDs the writer's citation cleanup removed (e.g. a mistyped ID)
        "synthesis_unretrieved_ids": synth[-1].get("unretrieved_ids_removed", []) if synth else [],
        "run_id": run_id,
    }

    print(f"\n{'='*60}")
    print(f"Agent complete")
    print(f"{'='*60}")
    print(f"  Verification: {result['verification_status']}")
    print(f"  Citations:    {len(result['citations'])}")
    print(f"  Iterations:   {result['iterations_used']}")
    print(f"  Answer ({len(result['answer'])} chars):")
    print(f"  {result['answer'][:400]}...")

    return result


if __name__ == "__main__":
    test_queries = [
    "What role does knowledge distillation play in making large language models more efficient?",
    "What are the trade-offs between memory efficiency and performance in KV-cache compression?",
]

    for query in test_queries:
        result = run_agent(query)

        print(f"\n  Sub-questions ({result['question_type']}):")
        for sq in result["sub_questions"]:
            print(f"    - {sq}")

        print(f"\n  Reasoning trace ({len(result['reasoning_trace'])} steps):")
        for step in result["reasoning_trace"]:
            print(f"    [{step['step']}]", end=" ")
            if step["step"] == "decompose":
                print(f"{len(step['sub_questions'])} sub-questions")
            elif step["step"] == "retrieve":
                print(f"{step['chunks_found']} chunks")
            elif step["step"] == "critic":
                print(f"{step['overall_decision']}")
            elif step["step"] == "reformulate":
                status = step.get("status", "")
                if status == "skipped" or status == "exhausted":
                    print(f"skipped - {step.get('reason', '')}")
                else:
                    print(f"{len(step.get('reformulations', {}))} reformulations")
            elif step["step"] == "synthesize":
                print(f"{step['answer_length']} chars, {step['citation_count']} citations")
            elif step["step"] == "verify":
                print(f"{step['verification_status']}, {step['claims_checked']} claims")
            else:
                print()