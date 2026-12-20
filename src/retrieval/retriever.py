import json
import logging
import pickle
import sqlite3
import time
import numpy as np
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from sentence_transformers import SentenceTransformer
from pinecone import Pinecone
from src.config import (
    PINECONE_API_KEY, IndexLayout, index_layout,
    EMBED_MODEL, get_device,
    TOP_K_DENSE, TOP_K_BM25, TOP_K_FINAL, RRF_K, RRF_WEIGHTS, MAX_CHUNKS_PER_PAPER, BM25_LEVELS,
)
from src.ingestion.ids import make_abstract_id
from src.retrieval.retriever_utils import tokenize
from src.tracing import capture_content, get_tracer, record_error

DEVICE = get_device()
logger = logging.getLogger(__name__)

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
    """A span whose precise duration (perf_counter) is recorded as ELAPSED_ATTRIBUTE. An error is
    recorded without its message unless content capture is on (review of Stage B, 4.1)."""
    with tracer.start_as_current_span(name, record_exception=False, set_status_on_exception=False) as span:
        started = time.perf_counter()
        try:
            yield span
        except BaseException as exc:
            record_error(span, exc)
            raise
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


def database_path(layout: IndexLayout, manifest: Optional[dict] = None) -> Path:
    """
    The SQLite database the retriever opens for `layout`: a frozen layout's (v1) fixed path, a
    built layout's (v2) version that build.json records, hash-checked. The retriever and the API
    (paper details, citation cards, stats) both call this, so they read the same file (review of
    the 3.10 rollout).
    """
    if layout.root is None:
        return layout.db_path
    from src.retrieval import database, index_build
    manifest = manifest if manifest is not None else index_build.read_manifest(layout)
    return index_build.committed_file(layout, manifest, database.STAGE, layout.db_path.name)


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

    def __init__(self, layout: Optional[IndexLayout] = None,
                 max_chunks_per_paper: int = MAX_CHUNKS_PER_PAPER,
                 bm25_level: str = "child",
                 rrf_weights: tuple[float, float] = RRF_WEIGHTS,
                 top_k_dense: int = TOP_K_DENSE,
                 top_k_bm25: int = TOP_K_BM25):
        """
        `layout` picks the index version (plan 2.0). Without one, PAPERPILOT_INDEX decides,
        else config.DEFAULT_INDEX (v2 since Phase 3). The constructor's own defaults are not the
        app's configuration: the agent passes config.agent_retrieval(name)["retriever"]. The query
        prefix comes from the layout (plan 3.1); `max_chunks_per_paper` caps the results per
        paper (plan 3.2).

        `bm25_level` (plan 3.9): "child" (the default) is the keyword search over the child
        chunks, fused chunk by chunk. "parent" makes the parent BM25 the only keyword input and
        fuses at parent level: each list is cut to its chunk budget and collapsed to keys (a
        child -> its parent ID, an abstract keeps its ID), then RRF. Only a built layout (v2)
        has a parent BM25.

        `rrf_weights` (dense, BM25) and the chunk budgets `top_k_dense` / `top_k_bm25` are this
        retriever's settings (plan 3.10): retrieve() uses them unless a call passes its own
        budgets, and settings() reports them, so a report names what produced its results.
        Weights other than RRF_WEIGHTS (2:1) are opt-in and need bm25_level="parent".
        """
        if isinstance(max_chunks_per_paper, bool) or not isinstance(max_chunks_per_paper, int) \
                or max_chunks_per_paper < 1:
            raise ValueError(f"max_chunks_per_paper must be a whole number of at least 1, got {max_chunks_per_paper!r}")
        if bm25_level not in BM25_LEVELS:
            raise ValueError(f"bm25_level must be one of {BM25_LEVELS}, got {bm25_level!r}")
        self.rrf_weights = self._check_weights(rrf_weights)
        if self.rrf_weights != tuple(RRF_WEIGHTS) and bm25_level != "parent":
            raise ValueError(f"rrf_weights {rrf_weights!r} need bm25_level='parent': other weights than "
                             f"{RRF_WEIGHTS} are opt-in for parent-level fusion only (plan 3.10)")
        for name, value in (("top_k_dense", top_k_dense), ("top_k_bm25", top_k_bm25)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a whole number of at least 1, got {value!r}")
        self.top_k_dense = top_k_dense
        self.top_k_bm25 = top_k_bm25
        self.layout = layout or index_layout()
        self.query_prefix = self.layout.query_prefix
        self.max_chunks_per_paper = max_chunks_per_paper
        self.bm25_level = bm25_level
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
        print(f"  BM25 loaded ({self.bm25_level} chunks): {len(self.bm25_chunk_ids)} documents")

        # v2's database stores every child chunk and the exact abstract text that was embedded
        # (plan 2.3). v1's has neither table, so v1 keeps its old fallbacks (and its baseline).
        conn = sqlite3.connect(self.db_path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.has_child_chunks = "child_chunks" in tables
        self.has_abstract_chunks = "abstract_chunks" in tables

        print(f"  SQLite: {self.db_path.name}")
        print("HybridRetriever ready\n")

    @staticmethod
    def _check_weights(weights) -> tuple[float, float]:
        """Two finite, positive numbers (dense, BM25), as floats."""
        try:
            dense, bm25 = weights
        except (TypeError, ValueError):
            raise ValueError(f"rrf_weights must be two numbers (dense, BM25), got {weights!r}") from None
        out = []
        for w in (dense, bm25):
            if isinstance(w, bool) or not isinstance(w, (int, float)) or not np.isfinite(w) or w <= 0:
                raise ValueError(f"rrf_weights must be two finite positive numbers, got {weights!r}")
            out.append(float(w))
        return tuple(out)

    def settings(self) -> dict:
        """The settings this retriever actually uses, for reports (review of Stage B; plan 3.10:
        the weights and the chunk budgets are this instance's, not the module defaults)."""
        return {
            "query_prefix": self.query_prefix,
            "max_chunks_per_paper": self.max_chunks_per_paper,
            "top_k_dense_default": self.top_k_dense,
            "top_k_bm25_default": self.top_k_bm25,
            "rrf_k": RRF_K,
            "rrf_weights": {"dense": self.rrf_weights[0], "bm25": self.rrf_weights[1]},
            "bm25_level": self.bm25_level,
            "fusion": "parent" if self.bm25_level == "parent" else "chunk",
            # The table the selected mode reads its keyword hits from (review of 3.9: a parent run
            # reported child_chunks, which only the child mode reads)
            "bm25_only_lookup": ("parent_chunks (every fused key is a parent or an abstract)"
                                 if self.bm25_level == "parent"
                                 else "child_chunks" if self.has_child_chunks else "parent derived from the chunk ID"),
            "abstract_hit_text": ("abstract_chunks (the embedded text)" if self.has_abstract_chunks
                                  else "papers.abstract (metadata)"),
        }

    def _local_files(self):
        """
        The BM25 index, its ID list and the database. A frozen layout (v1) has them at fixed
        paths. A built layout (v2) writes each rebuild into a new version folder, so only the
        versions build.json records are opened, hash-checked (review of Stage B: a rebuild
        that stopped halfway must never be read).
        """
        if self.layout.root is None:
            if self.bm25_level == "parent":
                raise ValueError(f"index {self.layout.name} has no parent BM25 (plan 3.9 builds it for v2 only)")
            return self.layout.bm25_index, self.layout.bm25_ids, self.layout.db_path
        from src.retrieval import bm25_index, index_build
        manifest = index_build.read_manifest(self.layout)
        def committed(stage, name):
            return index_build.committed_file(self.layout, manifest, stage, name)
        stage = bm25_index.PARENT_STAGE if self.bm25_level == "parent" else bm25_index.STAGE
        return (committed(stage, bm25_index.INDEX_NAME), committed(stage, bm25_index.IDS_NAME),
                database_path(self.layout, manifest))

    def _get_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _embed_query(self, query: str) -> np.ndarray:
        """Embed a query with this index's query prefix (plan 3.1)."""
        bge_query = f"{self.query_prefix}{query}"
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
        w_dense, w_bm25 = self.rrf_weights   # always 2:1 here: other weights need parent-level fusion

        for rank, result in enumerate(dense_results):
            chunk_id = result["chunk_id"]
            rrf_scores[chunk_id] = rrf_scores.get(chunk_id, 0) + w_dense / (k + rank + 1)

        for rank, result in enumerate(bm25_results):
            chunk_id = result["chunk_id"]
            rrf_scores[chunk_id] = rrf_scores.get(chunk_id, 0) + w_bm25 / (k + rank + 1)

        return rrf_scores

    @staticmethod
    def fusion_key(chunk_id: str) -> str:
        """The shared key of parent-level fusion (plan 3.9): a child -> its parent ID; an abstract
        or a parent is its own key."""
        return chunk_id.split("::child")[0] if "::child" in chunk_id else chunk_id

    def _parent_level_fusion(self, dense_results: list[dict], bm25_results: list[dict],
                             k: int = RRF_K) -> tuple[dict[str, float], dict[str, tuple[str, float]]]:
        """
        Parent-level RRF (plan 3.9). Each list arrives cut to its chunk budget (dense: top_k_dense
        chunks; BM25: top_k_bm25 parents) and is collapsed to keys by first occurrence, so a
        parent ranks where its best child ranked. Then RRF over the keys with this retriever's
        weights (2:1 by default, 1:1 for plan 3.10), k=60, dense first, exactly as the Stage B
        replay. Keys are added dense first, and the caller's sort is stable, so an equal score
        keeps the dense key first, as in the replay (review of 3.10). Returns the scores and,
        per dense key, the chunk that gave it its rank and that chunk's score.
        """
        dense_keys: dict[str, tuple[str, float]] = {}
        for r in dense_results:
            dense_keys.setdefault(self.fusion_key(r["chunk_id"]), (r["chunk_id"], r["score"]))
        bm25_keys = list(dict.fromkeys(self.fusion_key(r["chunk_id"]) for r in bm25_results))
        w_dense, w_bm25 = self.rrf_weights
        rrf_scores: dict[str, float] = {}
        for rank, key in enumerate(dense_keys):
            rrf_scores[key] = rrf_scores.get(key, 0) + w_dense / (k + rank + 1)
        for rank, key in enumerate(bm25_keys):
            rrf_scores[key] = rrf_scores.get(key, 0) + w_bm25 / (k + rank + 1)
        return rrf_scores, dense_keys

    def _fetch_child_chunk_from_db(
        self,
        conn: sqlite3.Connection,
        chunk_id: str
    ) -> Optional[dict]:
        """
        Fallback: fetch chunk metadata from SQLite
        when dense search didn't return it (BM25-only result).

        v2 (plan 3.3): the child_chunks table holds every BM25 document, so the child is read
        from there; a child missing from it is unresolved (None). v1's database has no child
        table, so v1 keeps its original lookup below.
        """
        cursor = conn.cursor()

        if self.has_child_chunks:
            cursor.execute(
                """SELECT chunk_id, arxiv_id, title, section,
                          section_heading, year, text, char_count,
                          extraction_method, parent_chunk_id
                   FROM child_chunks WHERE chunk_id = ?""",
                (chunk_id,)
            )
            row = cursor.fetchone()
            return dict(row) if row else None

        # v1: try parent_chunks table first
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

    def _fetch_child_text(self, conn: sqlite3.Connection, chunk_id: str) -> Optional[str]:
        """A child chunk's own text (v2's child_chunks), or None."""
        if not self.has_child_chunks:
            return None
        row = conn.execute("SELECT text FROM child_chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
        return row["text"] if row else None

    def _abstract_hit_text(self, conn: sqlite3.Connection, arxiv_id: str, paper_meta: dict) -> Optional[str]:
        """
        The text for a ranked abstract hit (plan D4). v2 returns the exact text the encoder saw
        (abstract_chunks), which differs from the metadata abstract for 571 of 803 papers, or None
        when that row is missing: the metadata abstract is never substituted under a ranked v2 hit
        (review of Stage B). v1 has no such table and returns the metadata abstract, as before.
        """
        if self.has_abstract_chunks:
            row = conn.execute("SELECT text FROM abstract_chunks WHERE arxiv_id = ?", (arxiv_id,)).fetchone()
            return row["text"] if row else None
        return paper_meta.get("abstract", "") or ""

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
        top_k_dense: Optional[int] = None,
        top_k_bm25: Optional[int] = None,
        use_parent: bool = True,
        include_abstracts: bool = False
    ) -> list[RetrievedChunk]:
        """
        Full hybrid retrieval pipeline.

        1. Embed query
        2. Dense search (Pinecone) — top_k_dense results (default: this retriever's budget)
        3. BM25 search — top_k_bm25 results (default: this retriever's budget)
        4. RRF fusion
        5. Fetch parent chunks from SQLite
        6. Return top_k RetrievedChunk objects

        Traced (plan 3.0): a "retriever.retrieve" span with one child span per step
        (STEP_SPANS). Spans cost nothing while tracing is off; the query text is attached
        only when content capture is on.

        use_parent=False returns each body hit's own text, which only v2's database stores;
        on v1 it is refused rather than answered with other text (review of Stage B).
        """
        if not use_parent and not self.has_child_chunks:
            raise ValueError(f"use_parent=False needs the child texts, and index {self.layout.name}'s "
                             "database has no child_chunks table")
        if not use_parent and self.bm25_level == "parent":
            raise ValueError("use_parent=False returns child texts, but parent-level fusion ranks parents "
                             "(plan 3.9)")
        top_k_dense = self.top_k_dense if top_k_dense is None else top_k_dense
        top_k_bm25 = self.top_k_bm25 if top_k_bm25 is None else top_k_bm25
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
                    "retrieval.bm25_level": self.bm25_level,
                    "retrieval.rrf_weight.dense": self.rrf_weights[0],
                    "retrieval.rrf_weight.bm25": self.rrf_weights[1],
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

            parent_level = self.bm25_level == "parent"
            with _timed_span(tracer, "retriever.rrf_fusion") as span:
                if parent_level:
                    rrf_scores, dense_keys = self._parent_level_fusion(dense_results, bm25_results)
                    in_both = len(dense_keys.keys() & bm25_score_map.keys())
                else:
                    rrf_scores = self._reciprocal_rank_fusion(dense_results, bm25_results)
                    in_both = len(dense_score_map.keys() & bm25_score_map.keys())
                sorted_ids = sorted(
                    rrf_scores.items(),
                    key=lambda x: x[1],
                    reverse=True
                )
                if span.is_recording():
                    span.set_attribute("retrieval.candidates", len(sorted_ids))
                    span.set_attribute("retrieval.in_both", in_both)
                    if sorted_ids:
                        span.set_attribute("retrieval.score.max", float(sorted_ids[0][1]))
                        span.set_attribute("retrieval.score.min", float(sorted_ids[-1][1]))

            with _timed_span(tracer, "retriever.sqlite_lookup") as span:
                if parent_level:
                    retrieved, counts = self._assemble_keys(
                        conn, sorted_ids, top_k, include_abstracts, dense_keys, dense_meta_map, bm25_score_map,
                    )
                else:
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
            "parent_lookups": 0, "paper_lookups": 0, "abstract_hits": 0, "missing_text": 0,
            "abstracts_added": 0, "abstracts_already_ranked": 0, "missing_embedded_abstract": 0,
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

            # At most max_chunks_per_paper results per paper (plan 3.2; config default 1)
            arxiv_count = seen_paper_counts.get(arxiv_id, 0)
            if arxiv_count >= self.max_chunks_per_paper:
                counts["skipped_paper_cap"] += 1
                continue

            # Also deduplicate by parent
            if use_parent and parent_chunk_id:
                if parent_chunk_id in seen_parents:
                    counts["skipped_same_parent"] += 1
                    continue
                seen_parents.add(parent_chunk_id)

            seen_paper_counts[arxiv_id] = arxiv_count + 1

            # Paper metadata, fetched once per chunk (plan 3.4; it used to be fetched twice)
            counts["paper_lookups"] += 1
            paper_meta = self._fetch_paper_metadata(conn, arxiv_id)

            if chunk_id == make_abstract_id(arxiv_id):
                # A ranked abstract hit, recognised by its ID (plan D4), not by a missing parent
                counts["abstract_hits"] += 1
                text = self._abstract_hit_text(conn, arxiv_id, paper_meta)
                if text is None:
                    # v2 database without this paper's embedded abstract: report it, return no text
                    counts["missing_text"] += 1
                    counts["missing_embedded_abstract"] += 1
                    logger.warning("No abstract_chunks row for ranked hit %s; returned with empty text", chunk_id)
                    text = ""
                char_count = len(text)
            elif use_parent and parent_chunk_id:
                # Fetch parent chunk for full context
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
                # A body chunk without parent expansion: its own text, never the paper's
                # abstract (review of Stage B; the old code returned the abstract here)
                own = self._fetch_child_text(conn, chunk_id)
                if own is None:
                    counts["missing_text"] += 1
                text = own or ""
                char_count = len(text)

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
        if include_abstracts:
            self._add_supplements(conn, retrieved, counts)
        counts["results"] = len(retrieved)
        return retrieved, counts

    def _add_supplements(self, conn, retrieved: list, counts: dict) -> None:
        """
        Supplement with abstract chunks: one per retrieved paper, in rank order, except for a
        paper whose abstract is already a ranked hit. Both share the ID "<paper>::abstract",
        so the supplement would duplicate the ID and could replace the ranked hit wherever
        chunks are keyed by ID (review of Stage B).
        """
        ranked_ids = {r.chunk_id for r in retrieved}
        for arxiv_id in list(dict.fromkeys(r.arxiv_id for r in retrieved)):
            if make_abstract_id(arxiv_id) in ranked_ids:
                counts["abstracts_already_ranked"] += 1
                continue
            abstract = self._fetch_abstract_for_paper(conn, arxiv_id)
            if abstract:
                retrieved.append(abstract)
                counts["abstracts_added"] += 1

    def _assemble_keys(self, conn, sorted_keys, top_k, include_abstracts, dense_keys, dense_meta_map,
                       bm25_score_map):
        """
        The walk for parent-level fusion (plan 3.9): each fused key is a parent (returned with
        its text from parent_chunks) or an abstract (its embedded text, as D4). The per-paper cap
        applies as in _assemble; keys are distinct parents already, so there is no same-parent
        skip. A key missing from the database is counted and skipped, never answered with
        other text.
        """
        counts = {
            "candidates_seen": 0, "skipped_paper_cap": 0, "unresolved_keys": 0,
            "parent_lookups": 0, "paper_lookups": 0, "abstract_hits": 0, "missing_text": 0,
            "abstracts_added": 0, "abstracts_already_ranked": 0, "missing_embedded_abstract": 0,
        }
        retrieved = []
        seen_paper_counts = {}
        for key, rrf_score in sorted_keys:
            if len(retrieved) >= top_k:
                break
            counts["candidates_seen"] += 1
            arxiv_id = key.split("::")[0]
            if seen_paper_counts.get(arxiv_id, 0) >= self.max_chunks_per_paper:
                counts["skipped_paper_cap"] += 1
                continue

            if key == make_abstract_id(arxiv_id):
                meta = dense_meta_map.get(key) or {}   # abstracts come only from the dense list
                counts["abstract_hits"] += 1
                counts["paper_lookups"] += 1
                paper_meta = self._fetch_paper_metadata(conn, arxiv_id)
                text = self._abstract_hit_text(conn, arxiv_id, paper_meta)
                if text is None:
                    counts["missing_text"] += 1
                    counts["missing_embedded_abstract"] += 1
                    logger.warning("No abstract_chunks row for ranked hit %s; returned with empty text", key)
                    text = ""
                fields = {"title": meta.get("title", ""), "section": meta.get("section", "ABSTRACT"),
                          "section_heading": meta.get("section_heading", "Abstract"),
                          "year": int(meta.get("year", 0) or 0), "text": text, "char_count": len(text),
                          "parent_chunk_id": "", "extraction_method": meta.get("extraction_method", "")}
            else:
                counts["parent_lookups"] += 1
                parent = self._fetch_parent_chunk(conn, key)
                if parent is None:
                    counts["unresolved_keys"] += 1
                    counts["missing_text"] += 1
                    logger.warning("No parent_chunks row for fused key %s; skipped", key)
                    continue
                counts["paper_lookups"] += 1
                paper_meta = self._fetch_paper_metadata(conn, arxiv_id)
                fields = {"title": parent["title"] or "", "section": parent["section"] or "",
                          "section_heading": parent["section_heading"] or "", "year": int(parent["year"] or 0),
                          "text": parent["text"] or "", "char_count": int(parent["char_count"] or 0),
                          "parent_chunk_id": key, "extraction_method": parent["extraction_method"] or ""}

            seen_paper_counts[arxiv_id] = seen_paper_counts.get(arxiv_id, 0) + 1
            retrieved.append(RetrievedChunk(
                chunk_id=key, arxiv_id=arxiv_id, **fields,
                citation_count=int(paper_meta.get("citation_count", 0) or 0),
                influential_citation_count=int(paper_meta.get("influential_citation_count", 0) or 0),
                dense_score=float(dense_keys[key][1]) if key in dense_keys else 0.0,
                bm25_score=bm25_score_map.get(key, 0.0),
                rrf_score=rrf_score,
                s2_tldr=paper_meta.get("s2_tldr", "") or "",
            ))
        if include_abstracts:
            self._add_supplements(conn, retrieved, counts)
        counts["results"] = len(retrieved)
        return retrieved, counts


if __name__ == "__main__":
    # The app's configuration for the active index (the agent's first pass), not the bare defaults
    from src.config import agent_retrieval
    demo_layout = index_layout()
    demo_cfg = agent_retrieval(demo_layout.name)
    retriever = HybridRetriever(demo_layout, **demo_cfg["retriever"])
    demo_budgets = {k: v for k, v in demo_cfg["first"].items() if k != "top_k"}

    test_queries = [
        "how does the attention mechanism work in transformers",
        "what are the trade-offs between LoRA and full fine-tuning",
        "how did BERT improve on previous language models",
    ]

    for query in test_queries:
        print(f"\n{'='*60}")
        print(f"Query: {query}")
        print(f"{'='*60}")

        results = retriever.retrieve(query, top_k=3, include_abstracts=True, **demo_budgets)

        for i, chunk in enumerate(results):
            print(f"\n[{i+1}] {chunk.title[:55]}")
            print(f"     Section: {chunk.section_heading[:50]}")
            print(f"     Year: {chunk.year} | Citations: {chunk.citation_count}")
            print(f"     RRF: {chunk.rrf_score:.4f} | Dense: {chunk.dense_score:.4f} | BM25: {chunk.bm25_score:.4f}")
            print(f"     Text ({chunk.char_count} chars): {chunk.text[:150]}")
