"""
The PaperPilot MCP server (plan 4.9): a thin wrapper over the agent and the retriever, which it
does not change.

Stdout is the stdio transport's protocol channel. The SDK (mcp 2.4.1) moves descriptor 1 to
stderr while it serves, and writes the protocol to a private duplicate, but only when run() is
given no stream of its own. So this module imports nothing that prints at import time; the agent
stack is loaded by the warm-up, which starts in the server's lifespan, after the transport owns
stdout.
"""
import os
import re
import sys
import threading
from contextlib import asynccontextmanager
from typing import Annotated, Callable, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

SERVER_NAME = "paperpilot"
INSTRUCTIONS = (
    "PaperPilot answers research questions over a fixed corpus of NLP/ML papers from arXiv. "
    "search_papers, get_paper and corpus_stats are free. ask_question runs the full agent "
    "(decompose, retrieve, critique, write, verify): it costs money (about $0.006) and takes about "
    "a minute, and each session allows only a few calls, so prefer search_papers for lookups."
)
ASK_LIMIT_ENV = "PAPERPILOT_MCP_ASK_LIMIT"
DEFAULT_ASK_LIMIT = 5
MAX_TOP_K = 20
EXCERPT_CHARS = 800           # the writer's excerpt size (plan 4.5)
WARM_UP_WAIT_S = 300.0        # how long a tool waits for the models to finish loading


def console_never_fails(streams=None) -> None:
    """
    Make printed diagnostics UTF-8 that never raises on a character (backslash escapes instead):
    the rule kept for the agent eval (review of the hardening fixes), here for stderr, where the
    agent's prints land while the server runs. A stream that can't be reconfigured is left as is.
    """
    for stream in streams if streams is not None else (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


class WarmUp:
    """
    Runs `load` once, in a background thread, so the MCP handshake isn't held up by model
    loading (plan 4.9, rule 4: load once, at start). Tools that need what it loads call wait();
    a failure is kept and raised to every waiter.
    """

    def __init__(self, load: Callable[[], object]):
        self._load = load
        self._started = False
        self._lock = threading.Lock()
        self._done = threading.Event()
        self.error: Optional[BaseException] = None
        self.result = None

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._run, name="paperpilot-warm-up", daemon=True).start()

    def _run(self) -> None:
        try:
            self.result = self._load()
        except BaseException as exc:   # noqa: BLE001 - kept for the tools to report
            self.error = exc
        finally:
            self._done.set()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout: Optional[float] = None):
        """The load's result; raises the load's error, or TimeoutError if it isn't finished."""
        self.start()
        if not self._done.wait(timeout):
            raise TimeoutError("PaperPilot is still loading its models; try again shortly")
        if self.error is not None:
            raise RuntimeError(f"PaperPilot failed to load: {type(self.error).__name__}: {self.error}") from self.error
        return self.result


def build_server(warm_up: WarmUp, instructions: Optional[str] = None) -> MCPServer:
    """An MCP server whose lifespan starts `warm_up` once serving has begun. Tools are added by the caller."""

    @asynccontextmanager
    async def lifespan(server):
        warm_up.start()
        try:
            yield {}
        finally:
            # Still inside the transport, where descriptor 1 is stderr: a print left in the
            # buffer (a line without its newline) must not reach the protocol pipe the SDK
            # restores when it stops
            sys.stdout.flush()

    return MCPServer(SERVER_NAME, instructions=instructions, lifespan=lifespan, log_level="WARNING")


# ── The tools (plan 4.9, Stage B) ─────────────────────────────────────────────

class Backends:
    """
    What the tools call: PaperPilot's existing public functions, imported only when first used
    (the agent stack prints while it loads). Tests replace these methods with fakes.
    """

    def load(self):
        """The warm-up (rule 4: load once): the agent's retriever (BGE, BM25) and its compiled graph."""
        from src.agents.graph import compiled_graph
        from src.agents.retriever_node import get_retriever
        retriever = get_retriever()
        compiled_graph()
        return retriever

    def pass_budgets(self, index_name: str, retrieval_iterations: int) -> dict:
        from src.agents.retriever_node import pass_budgets
        return pass_budgets(index_name, retrieval_iterations)

    def include_abstracts(self) -> bool:
        from src.config import AGENT_INCLUDE_ABSTRACTS
        return AGENT_INCLUDE_ABSTRACTS

    def run_agent(self, question: str) -> dict:
        from src.agents.graph import run_agent
        return run_agent(question)

    def track_usage(self):
        from src.agents.llm_client import track_usage
        return track_usage()

    def connect_database(self):
        import app
        return app.connect_database()

    def get_paper_meta(self, arxiv_id: str) -> dict:
        import app
        return app.get_paper_meta(arxiv_id)

    def database_errors(self) -> tuple:
        import app
        return (app.DatabaseUnavailable,)

    def index_name(self) -> str:
        from src.agents.retriever_node import active_layout
        return active_layout().name


def normalize_arxiv_id(value: str) -> str:
    """'arXiv:1706.03762v5 ' -> '1706.03762': the corpus stores IDs without prefix or version."""
    text = (value or "").strip()
    text = re.sub(r"^arxiv:\s*", "", text, flags=re.IGNORECASE)
    return re.sub(r"v\d+$", "", text)


def ask_limit_from_env() -> int:
    raw = os.environ.get(ASK_LIMIT_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_ASK_LIMIT
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{ASK_LIMIT_ENV} must be a whole number, got {raw!r}") from None
    if value < 0:
        raise ValueError(f"{ASK_LIMIT_ENV} must be 0 or more, got {value}")
    return value


def usage_cost(calls: list) -> tuple:
    """
    (cost in USD, complete) of one agent run's ledger. A failed try returns no reply and has no
    cost; a reply without a cost (a provider omitting it) makes the total incomplete, so unknown
    spend never reads as zero (review of the 4.9 plan).
    """
    replies = [c for c in calls if not c.get("error")]
    known = [c["cost"] for c in replies if c.get("cost") is not None]
    return round(sum(known), 6), len(known) == len(replies)


def agent_failure(result: dict) -> Optional[str]:
    """
    Why a run_agent result is not an answer, or None. The agent's own outcome rules
    (eval.agent_eval.classify): an `error` (the graph failed); a failed synthesis, whose answer is
    the writer's fallback text ("Unable to synthesize ...", review of Stage B); a blank answer.
    A reduced agent that omits synthesis_status is judged by its answer alone. An honest
    "no evidence" answer or a withdrawn one is an answer, not a failure.
    """
    if result.get("error"):
        return str(result["error"])
    if result.get("synthesis_status") == "failed":
        detail = result.get("synthesis_error")
        return "the writer could not produce an answer" + (f" ({detail})" if detail else "")
    if not str(result.get("answer") or "").strip():
        return "the agent returned a blank answer"
    return None


class PaperPilotTools:
    """
    The four tools and the session's state. One server process serves one client session (Claude
    Code starts a process per session), so the ask_question limit is per process.
    """

    def __init__(self, backends: Optional[Backends] = None, ask_limit: Optional[int] = None,
                 warm_up_wait_s: float = WARM_UP_WAIT_S):
        self.backends = backends or Backends()
        self.warm_up = WarmUp(self.backends.load)
        self.warm_up_wait_s = warm_up_wait_s
        self.ask_limit = ask_limit_from_env() if ask_limit is None else ask_limit
        self.ask_calls_used = 0
        self.session_cost_usd = 0.0
        self.session_cost_complete = True
        self._slot_lock = threading.Lock()      # the check and the increment of ask_calls_used
        self._run_lock = threading.Lock()       # one agent run at a time

    # ── helpers ──

    def _retriever(self):
        try:
            return self.warm_up.wait(self.warm_up_wait_s)
        except (TimeoutError, RuntimeError) as exc:
            raise ToolError(str(exc)) from exc

    def _database_call(self, fn):
        try:
            return fn()
        except self.backends.database_errors() as exc:
            raise ToolError(str(exc)) from exc

    def _session(self) -> dict:
        return {"ask_calls_used": self.ask_calls_used, "ask_calls_limit": self.ask_limit,
                "cost_usd": round(self.session_cost_usd, 6), "cost_complete": self.session_cost_complete}

    # ── tools ──

    def search_papers(self, query: str,
                      top_k: Annotated[int, Field(ge=1, le=MAX_TOP_K)] = 10) -> dict:
        """
        Search the corpus the way the agent's first retrieval round does (hybrid dense + BM25,
        fused). Free. `top_k` is the number of ranked chunks (1-20); abstract supplements for
        the ranked papers come after them, so the results can hold more than `top_k` items, each
        marked by `retrieval_method`. Chunk texts are cut to 800 characters.
        """
        query = (query or "").strip()
        if not query:
            raise ToolError("the query is empty")
        retriever = self._retriever()
        # A copy: pass_budgets returns the agent's own configuration (review of the 4.9 plan)
        budgets = dict(self.backends.pass_budgets(retriever.layout.name, 0))
        budgets["top_k"] = top_k
        try:
            chunks = retriever.retrieve(query=query, top_k=budgets["top_k"], top_k_dense=budgets["top_k_dense"],
                                        top_k_bm25=budgets["top_k_bm25"], use_parent=True,
                                        include_abstracts=self.backends.include_abstracts())
        except Exception as exc:  # noqa: BLE001 - e.g. Pinecone unreachable
            raise ToolError(f"the search failed: {type(exc).__name__}: {exc}") from exc
        results = []
        for c in chunks:
            text = c.text or ""
            results.append({
                "arxiv_id": c.arxiv_id, "title": c.title, "year": c.year, "section_heading": c.section_heading,
                "chunk_id": c.chunk_id, "rrf_score": round(float(c.rrf_score), 6),
                "retrieval_method": c.retrieval_method,
                "text": text[:EXCERPT_CHARS], "truncated": len(text) > EXCERPT_CHARS,
            })
        supplements = sum(1 for r in results if r["retrieval_method"] == "abstract_supplement")
        return {"index": retriever.layout.name, "query": query, "top_k": top_k,
                "ranked": len(results) - supplements, "abstract_supplements": supplements, "results": results}

    def get_paper(self, arxiv_id: str) -> dict:
        """
        A paper's metadata from the corpus database: title, authors, year, citation count,
        abstract and TL;DR. Free. Accepts '1706.03762', 'arXiv:1706.03762' or '1706.03762v5'.
        """
        normalized = normalize_arxiv_id(arxiv_id)
        if not normalized:
            raise ToolError("the arXiv ID is empty")
        meta = self._database_call(lambda: self.backends.get_paper_meta(normalized))
        if not meta:
            raise ToolError(f"paper {normalized} is not in the corpus")
        return {**meta, "url": f"https://arxiv.org/abs/{normalized}"}

    def corpus_stats(self) -> dict:
        """The active index and how many papers, parent chunks, child chunks and abstracts it holds. Free."""
        def count():
            conn = self.backends.connect_database()
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                counts = {}
                for key, table in (("papers", "papers"), ("parent_chunks", "parent_chunks"),
                                   ("child_chunks", "child_chunks"), ("abstract_chunks", "abstract_chunks")):
                    counts[key] = (conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                                   if table in tables else None)
                return counts
            finally:
                conn.close()
        counts = self._database_call(count)
        return {"index": self._database_call(self.backends.index_name), **counts}

    def ask_question(self, question: str) -> dict:
        """
        Answer a research question with the full PaperPilot agent: it splits the question, searches
        the papers, checks the evidence, writes a cited answer and verifies each citation. PAID:
        about $0.006 per call, about a minute, and a few calls per session (the result shows how
        many are left). Use search_papers for simple lookups.
        """
        question = (question or "").strip()
        if not question:
            raise ToolError("the question is empty")
        self._retriever()                                       # loaded first: a load failure spends nothing
        if not self._run_lock.acquire(blocking=False):
            raise ToolError("another question is still running; try again when it has finished")
        try:
            with self._slot_lock:                               # counted before the run: a failed run counts
                if self.ask_calls_used >= self.ask_limit:
                    raise ToolError(f"this session's limit of {self.ask_limit} ask_question calls is used up "
                                    f"(set {ASK_LIMIT_ENV} and restart the server to change it)")
                self.ask_calls_used += 1
            result, failure = None, None
            with self.backends.track_usage() as calls:
                try:
                    result = self.backends.run_agent(question)
                except Exception as exc:  # noqa: BLE001 - reported with the usage below
                    failure = f"{type(exc).__name__}: {exc}"
            cost, complete = usage_cost(calls)
            with self._slot_lock:
                self.session_cost_usd += cost
                self.session_cost_complete = self.session_cost_complete and complete
                session = self._session()
        finally:
            self._run_lock.release()
        spent = f"${cost:.4f}" + ("" if complete else " (incomplete: a reply had no cost)")
        if failure is None:
            failure = agent_failure(result)
        if failure is not None:
            raise ToolError(f"the agent failed: {failure}. This call spent {spent} over {len(calls)} LLM calls; "
                            f"{session['ask_calls_used']} of {session['ask_calls_limit']} ask_question calls used")
        citations = []
        for arxiv_id in result.get("citations") or []:
            try:
                title = (self.backends.get_paper_meta(arxiv_id) or {}).get("title")
            except Exception:  # noqa: BLE001 - a title is a convenience; the answer stands without it
                title = None
            citations.append({"arxiv_id": arxiv_id, "title": title})
        return {
            "answer": result.get("answer", ""),
            "citations": citations,
            "verification_status": result.get("verification_status") or "unknown",
            "evidence_gaps": result.get("evidence_gaps") or "",
            "degraded": result.get("degraded") or [],
            "iterations_used": result.get("iterations_used"),
            "llm_calls": len(calls),
            "cost_usd": cost,
            "cost_complete": complete,
            "session": session,
        }


def build_paperpilot_server(tools: Optional[PaperPilotTools] = None) -> MCPServer:
    """The PaperPilot MCP server with its four tools. The SDK runs each (synchronous) tool in a worker thread."""
    tools = tools or PaperPilotTools()
    server = build_server(tools.warm_up, instructions=INSTRUCTIONS)
    for fn in (tools.search_papers, tools.get_paper, tools.corpus_stats, tools.ask_question):
        server.tool()(fn)
    server.paperpilot_tools = tools          # the session's state, for tests and diagnostics
    return server


def serve_stdio(server: MCPServer) -> None:
    """
    Serve over stdio with the SDK's own stdout protection (no stream passed to run()). sys.stdout
    stays the stream on descriptor 1, so the SDK recognizes and claims it (by its descriptor; the
    protocol is written through the SDK's own UTF-8 layer). The SDK moves descriptor 1, not
    Python's encoding: sys.stdout is still cp1252 on a Windows pipe, so a print of "→" would raise
    before reaching any pipe (Stage A's stdio test). So both streams become UTF-8 with backslash
    escapes, and sys.stdout flushes at every line, so prints reach descriptor 1 (stderr, while
    serving) when printed.
    """
    console_never_fails([sys.stdout, sys.stderr])
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    server.run("stdio")
