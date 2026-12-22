from typing import TypedDict, Any, Literal

try:
    from typing import Required, NotRequired
except ImportError:
    from typing_extensions import Required, NotRequired


class SubQuestionCriticResultDict(TypedDict, total=False):
    """Mirrors SubQuestionCriticResult Pydantic schema as a plain TypedDict."""
    decision: str
    reason: str
    missing_evidence: list[str]


class AgentState(TypedDict, total=False):
    """
    Shared state passed through all agent nodes in the LangGraph pipeline.
    total=False means all fields are optional by default.
    Required fields must always be present.
    """

    # --- Required input fields ---
    original_query: Required[str]
    max_iterations: Required[int]
    current_iteration: Required[int]

    # --- Budget control ---
    last_reformulation_iteration: int  # set by reformulator when new queries generated; -1 when cleared

    # --- Decomposer output ---
    sub_questions: list[str]
    question_type: Literal[
        "bridge", "comparison", "aggregation", "causal", "definition"
    ]

    # --- Retrieval ---
    retrieved_chunks: dict[str, list[Any]]  # sub_question -> list[RetrievedChunk]
    retrieval_iterations: int

    # --- Critic output ---
    critic_results: dict[str, SubQuestionCriticResultDict]
    critic_decision: Literal["sufficient", "insufficient"]
    # Plan 4.5: per sub-question, the fingerprint of the writer slice its verdict is based on (a
    # sufficient verdict carries over only while it is unchanged); whether every sub-question sent
    # got an explicit, valid verdict; and how many went from insufficient to sufficient this round
    critic_evidence_keys: dict[str, str]
    critic_complete: bool
    critic_upgrades: int

    # --- Reformulator output ---
    reformulated_queries: dict[str, str]
    tried_queries: dict[str, list[str]]

    # --- Synthesizer output ---
    draft_answer: str
    citations: list[str]
    # Plan 4.0: what the synthesizer was shown, exactly (per sub-question: status and the chunk
    # excerpts sent, with chunk IDs), and whether it produced an answer ("ok", "failed",
    # "no_evidence") with the last error when it failed. Declared here, or LangGraph drops them.
    synthesis_evidence: list[dict]
    # Plan 4.4: the sub-questions the critic judged insufficient, as one sentence ("" if none).
    # Was written by the synthesizer but undeclared, so LangGraph dropped it.
    evidence_gaps: str
    synthesis_status: Literal["ok", "failed", "no_evidence"]
    synthesis_error: str

    # --- Verifier output ---
    verified_answer: str
    verification_status: Literal["passed", "needs_revision", "failed"]
    unsupported_claims: list[str]  # plan 4.7: the sentences dropped or marked
    # Plan 4.7: the verifier's record: the draft, per claim the verdicts and what was done, the
    # batches with their request keys, counts, and whether the answer was withdrawn
    verification: dict

    # --- Reasoning trace ---
    reasoning_trace: list[dict]

    # --- Fallbacks (plan 4.1): one {node, kind, reason} per node that fell back ---
    degraded: list[dict]