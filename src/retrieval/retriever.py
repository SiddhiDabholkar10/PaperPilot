import json
import pickle
import sqlite3
import time
import numpy as np
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Optional
from sentence_transformers import SentenceTransformer
from pinecone import Pinecone
from src.config import (
    PINECONE_API_KEY, IndexLayout, index_layout,
    EMBED_MODEL, BGE_QUERY_PREFIX, get_device,
    TOP_K_DENSE, TOP_K_BM25, TOP_K_FINAL, RRF_K,
)
from src.retrieval.retriever_utils import tokenize
from src.tracing import capture_content, get_tracer

DEVICE = get_device()

# Plan 3.0: one span per retrieve() call, with a child span for each step. The names are
# what the retrieval eval times; every call emits all five steps.
RETRIEVE_SPAN = "retriever.retrieve"
STEP_SPANS = (
    "retriever.embed_query",
    "retriever.dense_search",
    "retriever.bm25_search",
    "retriever.rrf_fusion",
    "retriever.sqlite_lookup",
)


# Span timestamps come from the wall clock, which on Windows (Python 3.11) ticks in steps of up
# to 15.6 ms: too coarse for steps that take a few ms. Each span therefore also carries its
# duration from perf_counter, which the retrieval eval uses.
ELAPSED_ATTRIBUTE = "retrieval.elapsed_ms"


@contextmanager
def _timed_span(tracer, name):
    """A span whose precise duration (perf_counter) is recorded as ELAPSED_ATTRIBUTE."""
    with tracer.start_as_current_span(name) as span:
        started = time.perf_counter()
        try:
            yield span
        finally:
            if span.is_recording():
                span.set_attribute(ELAPSED_ATTRIBUTE, (time.perf_counter() - started) * 1000)


def _score_attributes(results: list[dict], requested: int) -> dict:
    """Counts and score range of one search's results, for its span (trace-only work)."""
    attrs = {"retrieval.requested": int(requested), "retrieval.returned": len(results)}
    if results:
        scores = [float(r["score"]) for r in results]
        attrs["retrieval.score.max"] = max(scores)
        attrs["retrieval.score.min"] = min(scores)
    return attrs


@dataclass
class RetrievedChunk:
    """A retrieved chunk with full context."""
    chunk_id: str
    arxiv_id: str
    title: str
    section: str
    section_heading: str
    year: int
    text: str
    char_count: int
    parent_chunk_id: str
    extraction_method: str
    citation_count: int
    influential_citation_count: int
    dense_score: float = 0.0
    bm25_score: float = 0.0
    rrf_score: float = 0.0
    retrieval_method: str = "hybrid"
    s2_tldr: str = ""


class HybridRetriever:
    """
    Hybrid retriever combining dense (Pinecone) and sparse (BM25)
    search with Reciprocal Rank Fusion.
    """

    def __init__(self, layout: Optional[IndexLayout] = None):
        """
        `layout` picks the index version (plan 2.0). Without one, PAPERPILOT_INDEX decides,
        else config.DEFAULT_INDEX (v1 until Phase 3 shows v2 retrieves better).
        """
        self.layout = layout or index_layout()
        print(f"Initializing HybridRetriever (index {self.layout.name})...")

        self.model = SentenceTransformer(EMBED_MODEL, device=DEVICE)
        print(f"  Embedding model loaded on {DEVICE}")

        pc = Pinecone(api_key=PINECONE_API_KEY)
        self.index = pc.Index(self.layout.pinecone_index)
        print(f"  Pinecone connected: {self.layout.pinecone_index}")

        bm25_index, bm25_ids, self.db_path = self._local_files()
        self.bm25_path = bm25_index  # recorded by the retrieval eval's report
        with open(bm25_index, "rb") as f:
            self.bm25 = pickle.load(f)
        with open(bm25_ids, encoding="utf-8") as f:
            self.bm25_chunk_ids = json.load(f)
        print(f"  BM25 loaded: {len(self.bm25_chunk_ids)} documents")

        print(f"  SQLite: {self.db_path.name}")
        print("HybridRetriever ready\n")

    def _local_files(self):
        """
        The BM25 index, its ID list and the database. A frozen layout (v1) has them at fixed
        paths. A built layout (v2) writes each rebuild into a new version folder, so only the
        versions build.json records are opened, hash-checked (review of Stage B: a rebuild
        that stopped halfway must never be read).
        """
        if self.layout.root is None:
            return self.layout.bm25_index, self.layout.bm25_ids, self.layout.db_path
        from src.retrieval import bm25_index, database, index_build
        manifest = index_build.read_manifest(self.layout)
        def committed(stage, path):
            return index_build.committed_file(self.layout, manifest, stage, path.name)
        return (committed(bm25_index.STAGE, self.layout.bm25_index), committed(bm25_index.STAGE, self.layout.bm25_ids),
                committed(database.STAGE, self.layout.db_path))

    def _get_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _embed_query(self, query: str) -> np.ndarray:
        """Embed a query with BGE query prefix."""
        bge_query = f"{BGE_QUERY_PREFIX}{query}"
        return self.model.encode(
            bge_query,
            normalize_embeddings=True,
            convert_to_numpy=True
        )

    def _dense_search(
        self,
        query_emb: np.ndarray,
        top_k: int = TOP_K_DENSE,
        retries: int = 2
    ) -> list[dict]:
        """Search Pinecone with dense embeddings."""
        for attempt in range(retries):
            try:
                results = self.index.query(
                    vector=query_emb.tolist(),
                    top_k=top_k,
                    include_metadata=True
                )
                return [
                    {
                        "chunk_id": m.id,
                        "score": m.score,
                        "metadata": m.metadata
                    }
                    for m in results.matches
                ]
            except Exception as e:
                if attempt < retries - 1:
                    print(f"  Pinecone query attempt {attempt+1} failed: {e}, retrying...")
                    time.sleep(2)
                else:
                    raise
        return []



    def _bm25_search(
        self,
        query: str,
        top_k: int = TOP_K_BM25
    ) -> list[dict]:
        """Search BM25 index with keyword matching."""
        tokens = tokenize(query)
        scores = self.bm25.get_scores(tokens)
        top_idx = np.argsort(scores)[::-1][:top_k]

        return [
            {
                "chunk_id": self.bm25_chunk_ids[idx],
                "score": float(scores[idx])
            }
            for idx in top_idx
            if scores[idx] > 0
        ]

    def _reciprocal_rank_fusion(
        self,
        dense_results: list[dict],
        bm25_results: list[dict],
        k: int = RRF_K
    ) -> dict[str, float]:
        """
        Combine dense and BM25 results using Reciprocal Rank Fusion.
        RRF score = sum(1 / (k + rank)) for each result list.
        """
        rrf_scores = {}

        # Dense gets 2x weight
        for rank, result in enumerate(dense_results):
            chunk_id = result["chunk_id"]
            rrf_scores[chunk_id] = rrf_scores.get(chunk_id, 0) + 2.0 / (k + rank + 1)

        # BM25 gets 1x weight
        for rank, result in enumerate(bm25_results):
            chunk_id = result["chunk_id"]
            rrf_scores[chunk_id] = rrf_scores.get(chunk_id, 0) + 1.0 / (k + rank + 1)

        return rrf_scores

    def _fetch_child_chunk_from_db(
        self,
        conn: sqlite3.Connection,
        chunk_id: str
    ) -> Optional[dict]:
        """
        Fallback: fetch chunk metadata from SQLite
        when dense search didn't return it (BM25-only result).
        """
        cursor = conn.cursor()

        # Try parent_chunks table first
        cursor.execute(
            """SELECT chunk_id, arxiv_id, title, section,
                      section_heading, year, text, char_count,
                      extraction_method, parent_chunk_id
               FROM parent_chunks WHERE chunk_id = ?""",
            (chunk_id,)
        )
        row = cursor.fetchone()
        if row:
            return dict(row)

        # Derive from stable ID format
        parts = chunk_id.split("::")
        if len(parts) >= 3:
            arxiv_id = parts[0]
            parent_chunk_id = ""
            if "child" in parts:
                child_pos = parts.index("child")
                parent_chunk_id = "::".join(parts[:child_pos])

            if parent_chunk_id:
                cursor.execute(
                    """SELECT chunk_id, arxiv_id, title, section,
                              section_heading, year, text, char_count,
                              extraction_method
                       FROM parent_chunks WHERE chunk_id = ?""",
                    (parent_chunk_id,)
                )
                parent_row = cursor.fetchone()
                if parent_row:
                    result = dict(parent_row)
                    result["parent_chunk_id"] = parent_chunk_id
                    return result

            # Minimal fallback
            return {
                "chunk_id": chunk_id,
                "arxiv_id": arxiv_id,
                "title": "",
                "section": "",
                "section_heading": "",
                "year": 0,
                "text": "",
                "char_count": 0,
                "extraction_method": "",
                "parent_chunk_id": parent_chunk_id
            }

        return None

    def _fetch_parent_chunk(
        self,
        conn: sqlite3.Connection,
        parent_chunk_id: str
    ) -> Optional[dict]:
        """Fetch parent chunk from SQLite."""
        if not parent_chunk_id:
            return None

        cursor = conn.cursor()
        cursor.execute(
            """SELECT chunk_id, arxiv_id, title, section,
                      section_heading, year, text, char_count,
                      extraction_method
               FROM parent_chunks WHERE chunk_id = ?""",
            (parent_chunk_id,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def _fetch_paper_metadata(
        self,
        conn: sqlite3.Connection,
        arxiv_id: str
    ) -> dict:
        """Fetch paper metadata from SQLite."""
        cursor = conn.cursor()
        cursor.execute(
            """SELECT citation_count, influential_citation_count, s2_tldr, abstract
               FROM papers WHERE arxiv_id = ?""",
            (arxiv_id,)
        )
        row = cursor.fetchone()
        return dict(row) if row else {
            "citation_count": 0,
            "influential_citation_count": 0,
            "s2_tldr": "",
            "abstract": ""
        }

    def _fetch_abstract_for_paper(
        self,
        conn: sqlite3.Connection,
        arxiv_id: str
    ) -> Optional[RetrievedChunk]:
        cursor = conn.cursor()
        cursor.execute(
            """SELECT title, abstract, citation_count,
                    influential_citation_count, s2_tldr, year
            FROM papers WHERE arxiv_id = ?""",
            (arxiv_id,)
        )
        row = cursor.fetchone()
        if not row or not row["abstract"]:
            return None

        return RetrievedChunk(
            chunk_id=f"{arxiv_id}::abstract",
            arxiv_id=arxiv_id,
            title=row["title"] or "",
            section="ABSTRACT",
            section_heading="Abstract",
            year=int(row["year"] or 0),        # ← fixed
            text=row["abstract"] or "",
            char_count=len(row["abstract"] or ""),
            parent_chunk_id="",
            extraction_method="metadata",
            citation_count=int(row["citation_count"] or 0),
            influential_citation_count=int(
                row["influential_citation_count"] or 0
            ),
            dense_score=0.0,
            bm25_score=0.0,
            rrf_score=0.0,
            retrieval_method="abstract_supplement",
            s2_tldr=row["s2_tldr"] or ""
        )
    
    def retrieve(
        self,
        query: str,
        top_k: int = TOP_K_FINAL,
        top_k_dense: int = TOP_K_DENSE,
        top_k_bm25: int = TOP_K_BM25,
        use_parent: bool = True,
        include_abstracts: bool = False
    ) -> list[RetrievedChunk]:
        """
        Full hybrid retrieval pipeline.

        1. Embed query
        2. Dense search (Pinecone) — TOP_K_DENSE results
        3. BM25 search — TOP_K_BM25 results
        4. RRF fusion
        5. Fetch parent chunks from SQLite
        6. Return top_k RetrievedChunk objects

        Traced (plan 3.0): a "retriever.retrieve" span with one child span per step
        (STEP_SPANS). Spans cost nothing while tracing is off; the query text is attached
        only when content capture is on.
        """
        tracer = get_tracer(__name__)
        with _timed_span(tracer, RETRIEVE_SPAN) as root_span:
            if root_span.is_recording():
                root_span.set_attributes({
                    "retrieval.index": self.layout.name,
                    "retrieval.pinecone_index": self.layout.pinecone_index,
                    "retrieval.top_k": int(top_k),
                    "retrieval.top_k_dense": int(top_k_dense),
                    "retrieval.top_k_bm25": int(top_k_bm25),
                    "retrieval.use_parent": bool(use_parent),
                    "retrieval.include_abstracts": bool(include_abstracts),
                })
                if capture_content():
                    root_span.set_attribute("retrieval.query", query)
            retrieved = self._retrieve_steps(
                tracer, query, top_k, top_k_dense, top_k_bm25, use_parent, include_abstracts
            )
            if root_span.is_recording():
                root_span.set_attribute("retrieval.results", len(retrieved))
                root_span.set_attribute("retrieval.papers", len({r.arxiv_id for r in retrieved}))
        return retrieved

    def _retrieve_steps(self, tracer, query, top_k, top_k_dense, top_k_bm25,
                        use_parent, include_abstracts) -> list[RetrievedChunk]:
        """The body of retrieve(), unchanged apart from a span around each step."""
        conn = self._get_db()

        try:
            with _timed_span(tracer, "retriever.embed_query") as span:
                query_emb = self._embed_query(query)
                if span.is_recording():
                    span.set_attribute("retrieval.embedding_dim", int(len(query_emb)))

            with _timed_span(tracer, "retriever.dense_search") as span:
                dense_results = self._dense_search(query_emb, top_k=top_k_dense)
                if span.is_recording():
                    span.set_attributes(_score_attributes(dense_results, top_k_dense))
            dense_score_map = {r["chunk_id"]: r["score"] for r in dense_results}
            dense_meta_map = {r["chunk_id"]: r["metadata"] for r in dense_results}

            with _timed_span(tracer, "retriever.bm25_search") as span:
                bm25_results = self._bm25_search(query, top_k=top_k_bm25)
                if span.is_recording():
                    span.set_attributes(_score_attributes(bm25_results, top_k_bm25))
            bm25_score_map = {r["chunk_id"]: r["score"] for r in bm25_results}

            with _timed_span(tracer, "retriever.rrf_fusion") as span:
                rrf_scores = self._reciprocal_rank_fusion(dense_results, bm25_results)
                sorted_ids = sorted(
                    rrf_scores.items(),
                    key=lambda x: x[1],
                    reverse=True
                )
                if span.is_recording():
                    span.set_attribute("retrieval.candidates", len(sorted_ids))
                    span.set_attribute("retrieval.in_both", len(dense_score_map.keys() & bm25_score_map.keys()))
                    if sorted_ids:
                        span.set_attribute("retrieval.score.max", float(sorted_ids[0][1]))
                        span.set_attribute("retrieval.score.min", float(sorted_ids[-1][1]))

            with _timed_span(tracer, "retriever.sqlite_lookup") as span:
                retrieved, counts = self._assemble(
                    conn, sorted_ids, top_k, use_parent, include_abstracts,
                    dense_score_map, dense_meta_map, bm25_score_map,
                )
                if span.is_recording():
                    span.set_attributes({f"retrieval.{k}": v for k, v in counts.items()})
        finally:
            conn.close()

        return retrieved

    def _assemble(self, conn, sorted_ids, top_k, use_parent, include_abstracts,
                  dense_score_map, dense_meta_map, bm25_score_map):
        """
        Walk the fused ranking, apply the paper and parent dedup, and fetch the parents and
        paper metadata from SQLite. Returns the chunks and step counts for the span.
        """
        counts = {
            "candidates_seen": 0, "bm25_only": 0, "bm25_only_unresolved": 0,
            "skipped_paper_cap": 0, "skipped_same_parent": 0,
            "parent_lookups": 0, "paper_lookups": 0, "abstracts_added": 0,
        }
        retrieved = []
        seen_parents = set()
        seen_paper_counts = {}

        for chunk_id, rrf_score in sorted_ids:
            if len(retrieved) >= top_k:
                break
            counts["candidates_seen"] += 1

            # Get metadata from dense results or fall back to SQLite
            dense_meta = dense_meta_map.get(chunk_id)

            if dense_meta:
                arxiv_id = dense_meta.get("arxiv_id", chunk_id.split("::")[0])
                parent_chunk_id = dense_meta.get("parent_chunk_id", "")
                title = dense_meta.get("title", "")
                section = dense_meta.get("section", "")
                section_heading = dense_meta.get("section_heading", "")
                year = int(dense_meta.get("year", 0) or 0)
                extraction_method = dense_meta.get("extraction_method", "")
            else:
                # BM25-only result — fall back to SQLite
                counts["bm25_only"] += 1
                db_chunk = self._fetch_child_chunk_from_db(conn, chunk_id)
                if not db_chunk:
                    counts["bm25_only_unresolved"] += 1
                    continue
                arxiv_id = db_chunk.get("arxiv_id", chunk_id.split("::")[0])
                parent_chunk_id = db_chunk.get("parent_chunk_id", "")
                title = db_chunk.get("title", "")
                section = db_chunk.get("section", "")
                section_heading = db_chunk.get("section_heading", "")
                year = int(db_chunk.get("year", 0) or 0)
                extraction_method = db_chunk.get("extraction_method", "")

            # Deduplicate by paper. The comment used to say "max 2 chunks per paper", but the
            # code allows 1; plan 3.2 makes it a setting and measures both.
            arxiv_count = seen_paper_counts.get(arxiv_id, 0)
            if arxiv_count >= 1:
                counts["skipped_paper_cap"] += 1
                continue

            # Also deduplicate by parent
            if use_parent and parent_chunk_id:
                if parent_chunk_id in seen_parents:
                    counts["skipped_same_parent"] += 1
                    continue
                seen_parents.add(parent_chunk_id)

            seen_paper_counts[arxiv_id] = arxiv_count + 1

            # Fetch parent chunk for full context
            if use_parent and parent_chunk_id:
                counts["parent_lookups"] += 1
                parent = self._fetch_parent_chunk(conn, parent_chunk_id)
                text = parent["text"] if parent else ""
                char_count = parent["char_count"] if parent else 0
                if parent:
                    section = parent.get("section", section)
                    section_heading = parent.get(
                        "section_heading", section_heading
                    )
            else:
                # No parent — likely an abstract chunk
                # Fall back to abstract text from papers table
                counts["paper_lookups"] += 1
                paper = self._fetch_paper_metadata(conn, arxiv_id)
                text = paper.get("abstract", "") or ""
                char_count = len(text)

            counts["paper_lookups"] += 1
            paper_meta = self._fetch_paper_metadata(conn, arxiv_id)

            retrieved.append(RetrievedChunk(
                chunk_id=chunk_id,
                arxiv_id=arxiv_id,
                title=title,
                section=section,
                section_heading=section_heading,
                year=year,
                text=text,
                char_count=char_count,
                parent_chunk_id=parent_chunk_id,
                extraction_method=extraction_method,
                citation_count=int(
                    paper_meta.get("citation_count", 0) or 0
                ),
                influential_citation_count=int(
                    paper_meta.get("influential_citation_count", 0) or 0
                ),
                dense_score=dense_score_map.get(chunk_id, 0.0),
                bm25_score=bm25_score_map.get(chunk_id, 0.0),
                rrf_score=rrf_score,
                s2_tldr=paper_meta.get("s2_tldr", "") or ""
            ))
        # Optionally supplement with abstract chunks
        if include_abstracts:
            seen_arxiv = {r.arxiv_id for r in retrieved}
            for arxiv_id in seen_arxiv:
                abstract = self._fetch_abstract_for_paper(conn, arxiv_id)
                if abstract:
                    retrieved.append(abstract)
                    counts["abstracts_added"] += 1

        counts["results"] = len(retrieved)
        return retrieved, counts


if __name__ == "__main__":
    retriever = HybridRetriever()

    test_queries = [
        "how does the attention mechanism work in transformers",
        "what are the trade-offs between LoRA and full fine-tuning",
        "how did BERT improve on previous language models",
    ]

    for query in test_queries:
        print(f"\n{'='*60}")
        print(f"Query: {query}")
        print(f"{'='*60}")

        results = retriever.retrieve(query, top_k=3, include_abstracts=True)

        for i, chunk in enumerate(results):
            print(f"\n[{i+1}] {chunk.title[:55]}")
            print(f"     Section: {chunk.section_heading[:50]}")
            print(f"     Year: {chunk.year} | Citations: {chunk.citation_count}")
            print(f"     RRF: {chunk.rrf_score:.4f} | Dense: {chunk.dense_score:.4f} | BM25: {chunk.bm25_score:.4f}")
            print(f"     Text ({chunk.char_count} chars): {chunk.text[:150]}")
