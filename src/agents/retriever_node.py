from src.retrieval.retriever import HybridRetriever, database_path
from src.agents.agent_utils import mark_degraded
from src.agents.state import AgentState
from src.config import AGENT_INCLUDE_ABSTRACTS as INCLUDE_ABSTRACTS, agent_retrieval, index_layout

# Singleton — load once, reuse across all nodes
_retriever_instance = None


def get_retriever() -> HybridRetriever:
    """
    Lazy singleton — initialize retriever once and reuse.
    Avoids reloading BGE model and BM25 index on every call.

    Built for the active index (PAPERPILOT_INDEX, else config.DEFAULT_INDEX) with that index's agent
    configuration (plan 3.10 rollout): on v2 the parent BM25 with RRF 1:1, as measured at Checkpoint 3.
    """
    global _retriever_instance
    if _retriever_instance is None:
        layout = index_layout()
        _progress(f"  Initializing HybridRetriever (first call, index {layout.name})...")
        _retriever_instance = HybridRetriever(layout, **agent_retrieval(layout.name)["retriever"])
    return _retriever_instance


_database_paths = {}   # index name -> its resolved database (resolving v2's hashes the file)


def active_layout():
    """The agent's active index: the built retriever's, else the one get_retriever() would build."""
    return _retriever_instance.layout if _retriever_instance is not None else index_layout()


def active_database():
    """
    The SQLite database of the agent's active index (review of the 3.10 rollout): the built
    retriever's own file, else the file get_retriever() would open (same index, same resolver,
    retriever.database_path). The API reads paper details, citation cards and stats from it.
    """
    if _retriever_instance is not None:
        return _retriever_instance.db_path
    layout = active_layout()
    if layout.name not in _database_paths:
        _database_paths[layout.name] = database_path(layout)
    return _database_paths[layout.name]


def pass_budgets(index_name: str, retrieval_iterations: int) -> dict:
    """The first pass's budgets on iteration 0, the retry's after (top_k, top_k_dense, top_k_bm25)."""
    return agent_retrieval(index_name)["first" if retrieval_iterations == 0 else "retry"]


ABSTRACT_SUPPLEMENT = "abstract_supplement"


def _progress(text: str) -> None:
    """
    Print a progress line; a character the console can't encode never raises. On Windows,
    Python's output redirected to a file is cp1252, which has no "→" (Checkpoint 4, attempt 1);
    such a line is printed with backslash escapes instead.
    """
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "backslashreplace").decode("ascii"))


def merge_retrievals(previous: list, new: list) -> list:
    """
    Union of two retrievals for one sub-question, keyed by chunk_id, sorted by RRF score so the
    critic sees the best evidence first. On an ID collision the newer chunk wins, except that a
    metadata abstract supplement never replaces a ranked hit: a ranked abstract and its
    supplement share the ID "<paper>::abstract" (review of Stage B, D4).
    """
    merged = {}
    for chunk in [*previous, *new]:
        kept = merged.get(chunk.chunk_id)
        if (kept is not None and chunk.retrieval_method == ABSTRACT_SUPPLEMENT
                and kept.retrieval_method != ABSTRACT_SUPPLEMENT):
            continue
        merged[chunk.chunk_id] = chunk
    return sorted(merged.values(), key=lambda c: c.rrf_score, reverse=True)


def run_retriever_node(state: AgentState) -> AgentState:
    """
    Retrieve chunks for each sub-question.

    Strategy:
    - Run hybrid retrieval per sub-question independently
    - First round: every sub-question. A repeat round (plan 4.6): only the reformulated
      sub-questions, merged with their earlier chunks; every other sub-question keeps its chunks
      untouched (it is not searched again, so good evidence can't be replaced)
    - Budgets per index and pass (pass_budgets: the first pass's, then the retry's), with abstracts
    - Track retrieval iteration count for budget control

    Updates state with:
    - retrieved_chunks (dict: sub_question → list[RetrievedChunk])
    - retrieval_iterations (incremented)
    - reasoning_trace entry per sub-question
    """
    retriever = get_retriever()

    sub_questions = state.get("sub_questions", [])
    reformulated_queries = state.get("reformulated_queries", {})
    retrieval_iterations = state.get("retrieval_iterations", 0)

    # Budgets per index version and pass (plan 3.10 rollout); a retry never shrinks the search
    budgets = pass_budgets(retriever.layout.name, retrieval_iterations)
    top_k_dense = budgets["top_k_dense"]
    top_k_bm25 = budgets["top_k_bm25"]
    top_k_final = budgets["top_k"]

    _progress(f"\n  Retrieval iteration {retrieval_iterations + 1} | index {retriever.layout.name} "
          f"| dense={top_k_dense} bm25={top_k_bm25} final={top_k_final}")

    if not sub_questions:
        _progress("  WARNING: No sub-questions in state, skipping retrieval")
        return state

    # Start from existing retrieved_chunks if re-retrieving
    retrieved_chunks = dict(state.get("retrieved_chunks", {}))
    trace_entries = []
    degradations = []   # (kind, reason): recorded once the state is built (plan 4.1)

    # Plan 4.6: a repeat round searches only what the reformulator rewrote
    to_search = sub_questions if retrieval_iterations == 0 else [sq for sq in sub_questions if sq in reformulated_queries]
    _progress(f"  Sub-questions to retrieve: {len(to_search)} of {len(sub_questions)}")
    for sq in sub_questions:
        if sq not in to_search:
            _progress(f"  [kept]         {sq[:70]} ({len(retrieved_chunks.get(sq, []))} chunks)")

    for sq in to_search:
        # Use reformulated query if available for this sub-question
        query = reformulated_queries.get(sq, sq)
        is_reformulated = sq in reformulated_queries

        if is_reformulated:
            _progress(f"  [reformulated] {query[:70]}")
        else:
            _progress(f"  [original]     {query[:70]}")

        # Progress lines are printed after the try block, so a print can't be mistaken for a
        # retrieval error or lose the chunks just retrieved (Checkpoint 4, attempt 1)
        notes = []
        try:
            previous_chunks = retrieved_chunks.get(sq, [])
            chunks = retriever.retrieve(
                query=query,
                top_k=top_k_final,
                top_k_dense=top_k_dense,
                top_k_bm25=top_k_bm25,
                use_parent=True,
                include_abstracts=INCLUDE_ABSTRACTS
            )
            
            # Fall back to previous if new retrieval returns nothing
            if not chunks and previous_chunks:
                notes.append(f"    WARNING: empty retrieval, keeping previous {len(previous_chunks)} chunks")
                degradations.append(("empty_retrieval", f"empty retrieval for {query[:80]!r}; kept the previous {len(previous_chunks)} chunks"))
                chunks = previous_chunks
            elif is_reformulated and previous_chunks:
                n_previous, n_new = len(previous_chunks), len(chunks)
                chunks = merge_retrievals(previous_chunks, chunks)
                notes.append(f"    → merged {n_previous} previous + {n_new} new = {len(chunks)} unique chunks (re-ranked)")

            # Store under original sub-question key for critic consistency
            retrieved_chunks[sq] = chunks

            # Summarize retrieved papers for trace
            papers_found = list({c.arxiv_id for c in chunks if c.retrieval_method == "hybrid"})
            abstract_papers = list({c.arxiv_id for c in chunks if c.retrieval_method == "abstract_supplement"})

            notes.append(f"    → {len(chunks)} chunks | {len(papers_found)} papers | {len(abstract_papers)} abstracts")

            trace_entries.append({
                "step": "retrieve",
                "iteration": retrieval_iterations + 1,
                "sub_question": sq,
                "query_used": query,
                "is_reformulated": is_reformulated,
                "chunks_found": len(chunks),
                "papers_found": papers_found,
                "abstract_papers": abstract_papers,
                "index": retriever.layout.name,
                "budgets": dict(budgets),
            })

        except Exception as e:
            notes.append(f"  ERROR retrieving for sub-question: {e}")
            degradations.append(("retrieval_error", f"{type(e).__name__}: {e} (sub-question {sq[:80]!r}; kept {len(retrieved_chunks.get(sq, []))} earlier chunks)"))
            retrieved_chunks[sq] = retrieved_chunks.get(sq, [])  # keep previous on error
            trace_entries.append({
                "step": "retrieve",
                "iteration": retrieval_iterations + 1,
                "sub_question": sq,
                "query_used": query,
                "error": str(e),
                "chunks_found": 0,
                "papers_found": []
            })

        for note in notes:
            _progress(note)


    # ── Cross-encoder rerank ───────────────────────────────────────────────────
    # After all sub-questions are retrieved, rerank each sub-question's
    # chunk pool using the cross-encoder for more accurate relevance scoring.
    # Only rerank if we have more chunks than the final top_k.
    # try:
    #     from src.retrieval.reranker import get_reranker
    #     reranker = get_reranker()
    #     original_query = state.get("original_query", "")

    #     for sq in sub_questions:
    #         chunks = retrieved_chunks.get(sq, [])
    #         if len(chunks) > top_k_final:
    #             # Convert chunks to dicts for reranker
    #             chunk_dicts = [
    #                 {
    #                     "chunk_id": c.chunk_id,
    #                     "arxiv_id": c.arxiv_id,
    #                     "title": c.title,
    #                     "year": c.year,
    #                     "text": c.text or "",
    #                     "section": getattr(c, "section", ""),
    #                     "rrf_score": c.rrf_score,
    #                     "retrieval_method": c.retrieval_method,
    #                     "citation_count": getattr(c, "citation_count", 0),
    #                 }
    #                 for c in chunks
    #             ]

    #             # Rerank using the sub-question (more specific than original query)
    #             reranked_dicts = reranker.rerank(
    #                 query=sq,
    #                 chunks=chunk_dicts,
    #                 top_k=top_k_final,
    #                 text_field="text",
    #                 score_field="rerank_score"
    #             )

    #             # Convert back to RetrievedChunk objects
    #             # Keep original chunk objects but in reranked order
    #             reranked_ids = {d["chunk_id"]: d["rerank_score"] for d in reranked_dicts}
    #             reranked_chunks = [
    #                 c for c in chunks
    #                 if c.chunk_id in reranked_ids
    #             ]
    #             reranked_chunks.sort(
    #                 key=lambda c: reranked_ids.get(c.chunk_id, 0.0),
    #                 reverse=True
    #             )
    #             retrieved_chunks[sq] = reranked_chunks

    #     print(f"  Cross-encoder reranking applied")

    # except Exception as e:
    #     print(f"  Reranker unavailable — skipping ({e})")
    #     # Pipeline continues without reranking — graceful degradation

    # ── Update state ───────────────────────────────────────────────────────────
    updated_state = dict(state)
    updated_state["retrieved_chunks"] = retrieved_chunks
    updated_state["retrieval_iterations"] = retrieval_iterations + 1
    updated_state["reasoning_trace"] = state.get("reasoning_trace", []) + trace_entries
    for kind, reason in degradations:
        mark_degraded(updated_state, updated_state, "retriever", reason, kind=kind)

    this_iteration_chunks = sum(
        len(retrieved_chunks.get(sq, []))
        for sq in sub_questions
    )
    _progress(f"\n  Chunks retrieved this iteration: {this_iteration_chunks} across {len(sub_questions)} sub-questions")
    return updated_state



if __name__ == "__main__":
   
    from src.agents.decomposer import run_decomposer

    test_queries = [
        "How did rotary position embeddings introduced in RoFormer influence later work on linear attention mechanisms?",
        "What are the trade-offs between LoRA and full fine-tuning for parameter efficiency?",
    ]

    for query in test_queries:
        print(f"\n{'='*60}")
        print(f"Query: {query}")
        print(f"{'='*60}")

        # Start state
        state: AgentState = {
            "original_query": query,
            "max_iterations": 3,
            "current_iteration": 0,
            "reasoning_trace": []
        }

        # Step 1: Decompose
        state = run_decomposer(state)

        # Step 2: Retrieve
        state = run_retriever_node(state)

        # Show results
        print(f"\n  Results per sub-question:")
        for sq, chunks in state["retrieved_chunks"].items():
            print(f"\n  Sub-Q: {sq[:60]}")
            print(f"  Chunks: {len(chunks)}")
            seen = set()
            for c in chunks:
                if c.arxiv_id not in seen:
                    seen.add(c.arxiv_id)
                    print(f"    [{c.rrf_score:.4f}] {c.title[:50]} ({c.year})")