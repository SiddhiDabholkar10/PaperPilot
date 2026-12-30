"""
Tests for the PaperPilot MCP server (plan 4.9). No GPU, Pinecone or LLM: fakes only.

Stage A: the warm-up, the in-memory handshake and tool discovery, and the stdio transport with a
noisy fake server (tests/mcp_stdio_fake.py): every print, including a direct write to descriptor
1, must reach stderr, never the protocol stream.
Stage B: the four tools through the SDK's in-memory client, with a fake retriever and agent, the
real pass_budgets and the real app.py database helpers pointed at a temporary SQLite file.
Skipped where requirements-mcp.txt isn't installed.
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp")

import anyio   # noqa: E402
from mcp import Client, StdioServerParameters   # noqa: E402
from mcp_types.version import LATEST_HANDSHAKE_VERSION   # noqa: E402

from src.mcp_server.server import WarmUp, build_server, console_never_fails   # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FAKE_SERVER = ROOT / "tests" / "mcp_stdio_fake.py"


# ── The warm-up ───────────────────────────────────────────────────────────────

def test_the_warm_up_loads_once_however_often_it_is_started_or_awaited():
    loads = []
    warm_up = WarmUp(lambda: loads.append(1) or "loaded")
    for _ in range(3):
        warm_up.start()
    assert [warm_up.wait(5) for _ in range(3)] == ["loaded"] * 3
    assert loads == [1]


def test_a_failed_warm_up_is_raised_to_every_waiter():
    def broken():
        raise OSError("BGE model files missing")
    warm_up = WarmUp(broken)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="failed to load: OSError: BGE model files missing"):
            warm_up.wait(5)


def test_waiting_on_an_unfinished_warm_up_times_out_with_a_message():
    release = threading.Event()
    warm_up = WarmUp(lambda: release.wait(5))
    with pytest.raises(TimeoutError, match="still loading"):
        warm_up.wait(0.05)
    release.set()
    assert warm_up.wait(5) is True


def test_console_never_fails_on_a_character():
    import io
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252")
    console_never_fails([stream, io.StringIO()])     # StringIO can't be reconfigured: skipped
    print("→ α", file=stream)
    stream.flush()
    assert raw.getvalue().decode("utf-8").rstrip("\r\n") == "→ α"


# ── In-memory: handshake, discovery, the lifespan starts the warm-up ─────────

def test_the_in_memory_client_completes_the_handshake_and_finds_the_tools():
    loaded = threading.Event()
    warm_up = WarmUp(loaded.set)
    server = build_server(warm_up)

    @server.tool()
    def echo(text: str) -> str:
        """Echo the text."""
        return text

    async def session():
        async with Client(server) as client:
            names = [t.name for t in (await client.list_tools()).tools]
            result = await client.call_tool("echo", {"text": "→ α"})
            return names, result

    names, result = anyio.run(session)
    assert names == ["echo"]
    assert not result.is_error and result.content[0].text == "→ α"
    assert loaded.wait(5)                                  # the lifespan started the warm-up


# ── Stdio: nothing but protocol messages on stdout ──────────────────────────

def _environment() -> dict:
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["PYTHONPATH"] = str(ROOT)
    return env                                             # like a launch by Claude Code on Windows: cp1252 pipes


def _reader(stream, lines: queue.Queue):
    for line in iter(stream.readline, b""):
        lines.put(line)
    lines.put(None)


def test_stdio_keeps_every_print_off_the_protocol_stream():
    proc = subprocess.Popen([sys.executable, str(FAKE_SERVER)], cwd=ROOT, env=_environment(),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out: queue.Queue = queue.Queue()
    err_chunks = []
    threading.Thread(target=_reader, args=(proc.stdout, out), daemon=True).start()
    err_thread = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
    err_thread.start()

    def send(message):
        proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        proc.stdin.flush()

    stdout_lines = []

    def until_response(request_id, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = out.get(timeout=0.5)
            except queue.Empty:
                continue
            if line is None:
                break
            stdout_lines.append(line)
            message = json.loads(line)                     # every stdout line must be JSON
            if message.get("id") == request_id:
                return message
        raise AssertionError(f"no response to request {request_id}; stdout so far: {stdout_lines}")

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": LATEST_HANDSHAKE_VERSION, "capabilities": {},
                         "clientInfo": {"name": "paperpilot-test", "version": "0"}}})
        init = until_response(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = until_response(2)
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "noisy", "arguments": {}}})
        call = until_response(3)
    finally:
        proc.stdin.close()                                 # end of session: the server shuts down
    while (line := out.get(timeout=30)) is not None:       # anything written at shutdown counts too
        stdout_lines.append(line)
    proc.wait(timeout=30)
    err_thread.join(timeout=30)
    stderr = err_chunks[0].decode("utf-8")

    for line in stdout_lines:
        message = json.loads(line)
        assert message.get("jsonrpc") == "2.0", line
    assert init["result"]["serverInfo"]["name"] == "paperpilot"
    assert [t["name"] for t in tools["result"]["tools"]] == ["noisy"]
    assert not call["result"].get("isError") and call["result"]["content"][0]["text"] == "ok (loaded)"
    for printed in ("warm-up print → α", "warm-up os.write → α", "tool print → α", "tool os.write",
                    "tool partial line, no newline"):
        assert printed in stderr, f"{printed!r} not on stderr:\n{stderr}"
        assert all(printed.encode("utf-8") not in line for line in stdout_lines)


def test_the_sdk_stdio_client_completes_the_handshake_and_calls_a_tool():
    params = StdioServerParameters(command=sys.executable, args=[str(FAKE_SERVER)], cwd=str(ROOT),
                                   env={"PYTHONPATH": str(ROOT)})

    async def session():
        async with Client(params) as client:
            names = [t.name for t in (await client.list_tools()).tools]
            return names, await client.call_tool("noisy", {})

    names, result = anyio.run(session)
    assert names == ["noisy"]
    assert not result.is_error and result.content[0].text == "ok (loaded)"


# ── Stage B: the four tools ───────────────────────────────────────────────────

import sqlite3   # noqa: E402

import app   # noqa: E402
from src.agents import llm_client   # noqa: E402
from src.config import AGENT_INCLUDE_ABSTRACTS, AGENT_RETRIEVAL   # noqa: E402
from src.mcp_server.server import (   # noqa: E402
    Backends, PaperPilotTools, build_paperpilot_server, normalize_arxiv_id, usage_cost,
)
from src.retrieval.retriever import RetrievedChunk   # noqa: E402


def hit(arxiv_id, n, text="Some text.", method="hybrid", score=0.5):
    return RetrievedChunk(chunk_id=f"{arxiv_id}::p{n}", arxiv_id=arxiv_id, title=f"Title {arxiv_id}",
                          section="Results", section_heading="Results", year=2024, text=text,
                          char_count=len(text), parent_chunk_id=f"{arxiv_id}::p{n}", extraction_method="grobid",
                          citation_count=3, influential_citation_count=0, rrf_score=score, retrieval_method=method)


class FakeLayout:
    name = "v2"


class FakeRetriever:
    """Returns `top_k` ranked chunks, then one abstract supplement per ranked paper (as include_abstracts does)."""
    layout = FakeLayout()

    def __init__(self):
        self.calls = []

    def retrieve(self, **kwargs):
        self.calls.append(kwargs)
        ranked = [hit(f"2401.{i:05d}", i, text=("long " * 400) if i == 0 else "short", score=1 - i / 100)
                  for i in range(kwargs["top_k"])]
        supplements = [hit(c.arxiv_id, 0, "abstract", method="abstract_supplement", score=0.0)
                       for c in ranked[:2]] if kwargs.get("include_abstracts") else []
        return ranked + supplements


def make_database(path, child_chunks=True):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE papers (arxiv_id TEXT, title TEXT, authors TEXT, year INT, citation_count INT, "
                 "abstract TEXT, s2_tldr TEXT)")
    conn.execute("INSERT INTO papers VALUES ('1706.03762', 'Attention Is All You Need', '[\"Vaswani\"]', 2017, "
                 "100000, 'The dominant sequence transduction models ...', 'Transformers.')")
    conn.execute("INSERT INTO papers VALUES ('2401.00001', 'Paper One', '[]', 2024, 1, 'abs', '')")
    conn.execute("CREATE TABLE parent_chunks (id TEXT)")
    conn.executemany("INSERT INTO parent_chunks VALUES (?)", [("a",), ("b",), ("c",)])
    if child_chunks:
        conn.execute("CREATE TABLE child_chunks (id TEXT)")
        conn.executemany("INSERT INTO child_chunks VALUES (?)", [(str(i),) for i in range(7)])
    conn.execute("CREATE TABLE abstract_chunks (id TEXT)")
    conn.executemany("INSERT INTO abstract_chunks VALUES (?)", [("x",), ("y",)])
    conn.commit()
    conn.close()


class FakeBackends(Backends):
    """The real pass_budgets, include_abstracts, track_usage and app.py helpers; a fake retriever and agent."""

    def __init__(self, retriever=None, agent=None, load_error=None, loads=None):
        self.retriever = retriever or FakeRetriever()
        self.agent = agent or (lambda q: {"answer": f"Answer to {q} [1706.03762]", "citations": ["1706.03762"],
                                          "verification_status": "passed", "evidence_gaps": "",
                                          "degraded": [], "iterations_used": 1})
        self.load_error = load_error
        self.loads = loads if loads is not None else []
        self.questions = []

    def load(self):
        self.loads.append(1)
        if self.load_error:
            raise self.load_error
        return self.retriever

    def run_agent(self, question):
        self.questions.append(question)
        return self.agent(question)

    def index_name(self):
        return "v2"


@pytest.fixture
def database(tmp_path, monkeypatch):
    """app.connect_database() opens a temporary database read-only, as it opens the real one."""
    path = tmp_path / "corpus.db"
    make_database(path)

    def connect():
        return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    monkeypatch.setattr(app, "connect_database", connect)
    return path


def ledger(*entries):
    """A fake agent's LLM calls, recorded in the real usage ledger the tool reads."""
    for entry in entries:
        llm_client._record(dict(entry))


def payload(result):
    if isinstance(result.structured_content, dict):
        data = result.structured_content
        return data.get("result", data) if set(data) == {"result"} else data
    return json.loads(result.content[0].text)


def session_calls(server, *calls):
    """Run tool calls in order in one in-memory session; each returns its CallToolResult."""
    async def run():
        out = []
        async with Client(server) as client:
            for name, arguments in calls:
                out.append(await client.call_tool(name, arguments))
        return out
    return anyio.run(run)


def tools_with(backends=None, ask_limit=5):
    tools = PaperPilotTools(backends or FakeBackends(), ask_limit=ask_limit, warm_up_wait_s=10)
    return tools, build_paperpilot_server(tools)


def test_the_server_lists_the_four_tools_with_their_schemas():
    _, server = tools_with()

    async def run():
        async with Client(server) as client:
            return (await client.list_tools()).tools
    tools = {t.name: t for t in anyio.run(run)}
    assert sorted(tools) == ["ask_question", "corpus_stats", "get_paper", "search_papers"]
    top_k = tools["search_papers"].input_schema["properties"]["top_k"]
    assert (top_k.get("minimum"), top_k.get("maximum"), top_k.get("default")) == (1, 20, 10)
    assert tools["search_papers"].input_schema["required"] == ["query"]
    assert "PAID" in tools["ask_question"].description


# search_papers

def test_search_passes_the_agents_first_pass_budgets_with_the_requested_top_k(database):
    backends = FakeBackends()
    _, server = tools_with(backends)
    big, default = session_calls(server, ("search_papers", {"query": "attention", "top_k": 20}),
                                 ("search_papers", {"query": "attention"}))
    first = AGENT_RETRIEVAL["v2"]["first"]
    assert backends.retriever.calls == [
        {"query": "attention", "top_k": 20, "top_k_dense": first["top_k_dense"], "top_k_bm25": first["top_k_bm25"],
         "use_parent": True, "include_abstracts": AGENT_INCLUDE_ABSTRACTS},
        {"query": "attention", "top_k": 10, "top_k_dense": first["top_k_dense"], "top_k_bm25": first["top_k_bm25"],
         "use_parent": True, "include_abstracts": AGENT_INCLUDE_ABSTRACTS},
    ]
    assert first == {"top_k_dense": 30, "top_k_bm25": 10, "top_k": 10}     # the agent's configuration, unchanged
    assert not big.is_error and not default.is_error


def test_search_counts_top_k_before_the_abstract_supplements(database):
    _, server = tools_with()
    (result,) = session_calls(server, ("search_papers", {"query": "attention", "top_k": 3}))
    data = payload(result)
    assert data["top_k"] == 3 and data["ranked"] == 3 and data["abstract_supplements"] == 2
    assert len(data["results"]) == 5                                       # more than top_k, by design
    assert [r["retrieval_method"] for r in data["results"]] == ["hybrid"] * 3 + ["abstract_supplement"] * 2
    first = data["results"][0]
    assert len(first["text"]) == 800 and first["truncated"]
    assert data["results"][1]["text"] == "short" and not data["results"][1]["truncated"]
    assert set(first) == {"arxiv_id", "title", "year", "section_heading", "chunk_id", "rrf_score",
                          "retrieval_method", "text", "truncated"}


@pytest.mark.parametrize("arguments", [{"query": "   "}, {"query": "x", "top_k": 0}, {"query": "x", "top_k": 21}])
def test_search_refuses_an_empty_query_and_top_k_out_of_bounds(arguments):
    backends = FakeBackends()
    _, server = tools_with(backends)
    (result,) = session_calls(server, ("search_papers", arguments))
    assert result.is_error and backends.retriever.calls == []


def test_a_failing_search_is_a_tool_error_with_its_message():
    class Down(FakeRetriever):
        def retrieve(self, **kwargs):
            raise ConnectionError("Pinecone unreachable")
    _, server = tools_with(FakeBackends(retriever=Down()))
    (result,) = session_calls(server, ("search_papers", {"query": "attention"}))
    assert result.is_error and "Pinecone unreachable" in result.content[0].text


# get_paper and corpus_stats

@pytest.mark.parametrize("given", ["1706.03762", "arXiv:1706.03762", " ARXIV: 1706.03762v5 ", "1706.03762v12"])
def test_get_paper_normalizes_the_prefix_and_version_before_the_exact_lookup(database, given):
    _, server = tools_with()
    (result,) = session_calls(server, ("get_paper", {"arxiv_id": given}))
    data = payload(result)
    assert not result.is_error and data["title"] == "Attention Is All You Need"
    assert data["authors"] == ["Vaswani"] and data["url"] == "https://arxiv.org/abs/1706.03762"


def test_normalize_keeps_an_id_without_prefix_or_version():
    assert normalize_arxiv_id("2401.00001") == "2401.00001"
    assert normalize_arxiv_id("cs/0501001v2") == "cs/0501001"


def test_get_paper_not_in_the_corpus_is_a_tool_error(database):
    _, server = tools_with()
    (missing, empty) = session_calls(server, ("get_paper", {"arxiv_id": "9999.99999"}), ("get_paper", {"arxiv_id": " "}))
    assert missing.is_error and "9999.99999 is not in the corpus" in missing.content[0].text
    assert empty.is_error


def test_corpus_stats_counts_every_table(database):
    _, server = tools_with()
    (result,) = session_calls(server, ("corpus_stats", {}))
    assert payload(result) == {"index": "v2", "papers": 2, "parent_chunks": 3, "child_chunks": 7, "abstract_chunks": 2}


def test_corpus_stats_gives_null_for_a_missing_table(tmp_path, monkeypatch):
    path = tmp_path / "v1.db"
    make_database(path, child_chunks=False)
    monkeypatch.setattr(app, "connect_database", lambda: sqlite3.connect(path))
    _, server = tools_with()
    (result,) = session_calls(server, ("corpus_stats", {}))
    assert payload(result)["child_chunks"] is None and payload(result)["papers"] == 2


def test_an_unavailable_database_is_a_tool_error_with_the_restore_hint(monkeypatch):
    def unavailable():
        raise app.DatabaseUnavailable("the active index's database x.db is missing; restore index v2's artifacts: ...")
    monkeypatch.setattr(app, "connect_database", unavailable)
    _, server = tools_with()
    stats, paper = session_calls(server, ("corpus_stats", {}), ("get_paper", {"arxiv_id": "1706.03762"}))
    for result in (stats, paper):
        assert result.is_error and "restore index v2" in result.content[0].text


def test_database_tools_work_when_the_warm_up_failed(database):
    loads = []
    backends = FakeBackends(load_error=OSError("BGE model files missing"), loads=loads)
    _, server = tools_with(backends)
    stats, paper, search, again = session_calls(
        server, ("corpus_stats", {}), ("get_paper", {"arxiv_id": "1706.03762"}),
        ("search_papers", {"query": "attention"}), ("search_papers", {"query": "attention"}))
    assert not stats.is_error and not paper.is_error
    for result in (search, again):
        assert result.is_error and "failed to load: OSError: BGE model files missing" in result.content[0].text
    assert loads == [1]                                                    # loaded (tried) once


def test_the_warm_up_loads_once_across_tools_and_calls(database):
    loads = []
    _, server = tools_with(FakeBackends(loads=loads))
    session_calls(server, *[("search_papers", {"query": "q"})] * 3, ("ask_question", {"question": "Why?"}))
    assert loads == [1]


# ask_question

def test_ask_returns_the_answer_with_titles_cost_and_the_session(database):
    def agent(q):
        ledger({"node": "decomposer", "cost": 0.001}, {"node": "synthesizer", "cost": 0.002},
               {"node": "critic", "error": "RateLimitError: 429", "status": 429})   # a failed try: no cost
        return {"answer": "A [1706.03762].", "citations": ["1706.03762", "2999.00000"], "verification_status": "passed",
                "evidence_gaps": "nothing on X", "degraded": [], "iterations_used": 1,
                "reasoning_trace": ["not returned"], "evidence": {"retrieved": "not returned"}}
    _, server = tools_with(FakeBackends(agent=agent))
    (result,) = session_calls(server, ("ask_question", {"question": "  What is attention?  "}))
    data = payload(result)
    assert not result.is_error
    assert data["answer"] == "A [1706.03762]."
    assert data["citations"] == [{"arxiv_id": "1706.03762", "title": "Attention Is All You Need"},
                                 {"arxiv_id": "2999.00000", "title": None}]
    assert (data["verification_status"], data["evidence_gaps"], data["iterations_used"]) == ("passed", "nothing on X", 1)
    assert (data["llm_calls"], data["cost_usd"], data["cost_complete"]) == (3, 0.003, True)
    assert data["session"] == {"ask_calls_used": 1, "ask_calls_limit": 5, "cost_usd": 0.003, "cost_complete": True}
    assert "reasoning_trace" not in data and "evidence" not in data


def test_ask_works_with_a_reduced_agent_result(database):
    _, server = tools_with(FakeBackends(agent=lambda q: {"answer": "Short.", "citations": []}))
    (result,) = session_calls(server, ("ask_question", {"question": "Q?"}))
    data = payload(result)
    assert not result.is_error and data["verification_status"] == "unknown"
    assert (data["evidence_gaps"], data["degraded"], data["iterations_used"]) == ("", [], None)


def test_a_reply_without_a_cost_makes_the_totals_incomplete(database):
    def agent(q):
        ledger({"node": "decomposer", "cost": 0.001}, {"node": "synthesizer", "cost": None})
        return {"answer": "A.", "citations": []}
    _, server = tools_with(FakeBackends(agent=agent))
    first, second = session_calls(server, ("ask_question", {"question": "Q1"}), ("ask_question", {"question": "Q2"}))
    for result in (first, second):
        data = payload(result)
        assert data["cost_complete"] is False and data["session"]["cost_complete"] is False
    assert payload(second)["session"]["cost_usd"] == 0.002                 # the known part, labelled incomplete


def test_usage_cost_ignores_failed_tries_and_flags_missing_costs():
    assert usage_cost([]) == (0.0, True)
    assert usage_cost([{"cost": 0.001}, {"error": "504", "status": 504}]) == (0.001, True)
    assert usage_cost([{"cost": 0.001}, {}]) == (0.001, False)


def test_an_agent_error_result_is_a_tool_error_and_its_usage_is_kept(database):
    def agent(q):
        ledger({"node": "decomposer", "cost": 0.0015})
        return {"answer": "Agent execution failed: boom", "citations": [], "error": "boom"}
    tools, server = tools_with(FakeBackends(agent=agent))
    (result,) = session_calls(server, ("ask_question", {"question": "Q"}))
    assert result.is_error
    assert "the agent failed: boom" in result.content[0].text and "$0.0015" in result.content[0].text
    assert (tools.ask_calls_used, tools.session_cost_usd) == (1, 0.0015)


def test_a_failed_synthesis_is_a_tool_error_and_its_usage_is_kept(database):
    """The writer's fallback text comes with synthesis_status "failed" and no error key (review of Stage B)."""
    def agent(q):
        ledger({"node": "synthesizer", "cost": 0.002})
        return {"answer": f"Unable to synthesize a complete answer for: {q}. Evidence was retrieved but synthesis "
                          "failed. Please try rephrasing the question.",
                "citations": [], "verification_status": "passed", "synthesis_status": "failed",
                "synthesis_error": "cut off twice (finish_reason length)"}
    tools, server = tools_with(FakeBackends(agent=agent))
    (result,) = session_calls(server, ("ask_question", {"question": "Q"}))
    text = result.content[0].text
    assert result.is_error
    assert "the writer could not produce an answer (cut off twice (finish_reason length))" in text
    assert "$0.0020" in text and "Unable to synthesize" not in text
    assert (tools.ask_calls_used, tools.session_cost_usd) == (1, 0.002)


def test_a_failed_synthesis_without_its_error_text_is_still_a_tool_error(database):
    _, server = tools_with(FakeBackends(agent=lambda q: {"answer": "Unable to synthesize ...", "citations": [],
                                                          "synthesis_status": "failed"}))
    (result,) = session_calls(server, ("ask_question", {"question": "Q"}))
    assert result.is_error and "the writer could not produce an answer." in result.content[0].text


def test_a_blank_answer_is_a_tool_error(database):
    _, server = tools_with(FakeBackends(agent=lambda q: {"answer": "   ", "citations": ["1706.03762"],
                                                          "synthesis_status": "ok"}))
    (result,) = session_calls(server, ("ask_question", {"question": "Q"}))
    assert result.is_error and "blank answer" in result.content[0].text


@pytest.mark.parametrize("status", ["ok", "no_evidence", None])
def test_answers_that_are_not_failures_are_returned(database, status):
    answer = {"answer": "Insufficient evidence retrieved to answer this question.", "citations": []}
    if status is not None:                                                 # None: a reduced agent omits it
        answer["synthesis_status"] = status
    _, server = tools_with(FakeBackends(agent=lambda q: answer))
    (result,) = session_calls(server, ("ask_question", {"question": "Q"}))
    assert not result.is_error and payload(result)["answer"].startswith("Insufficient evidence")


def test_an_agent_exception_is_a_tool_error_and_counts(database):
    def agent(q):
        ledger({"node": "decomposer", "cost": 0.001})
        raise RuntimeError("graph exploded")
    tools, server = tools_with(FakeBackends(agent=agent))
    (result,) = session_calls(server, ("ask_question", {"question": "Q"}))
    assert result.is_error and "RuntimeError: graph exploded" in result.content[0].text
    assert (tools.ask_calls_used, tools.session_cost_usd) == (1, 0.001)


def test_the_limit_refuses_the_next_call_without_running_the_agent(database):
    backends = FakeBackends()
    tools, server = tools_with(backends, ask_limit=2)
    results = session_calls(server, *[("ask_question", {"question": f"Q{i}"}) for i in range(3)])
    assert [r.is_error for r in results] == [False, False, True]
    assert "limit of 2 ask_question calls is used up" in results[2].content[0].text
    assert backends.questions == ["Q0", "Q1"] and tools.ask_calls_used == 2


def test_an_empty_question_is_refused_without_using_a_call(database):
    backends = FakeBackends()
    tools, server = tools_with(backends)
    (result,) = session_calls(server, ("ask_question", {"question": "  "}))
    assert result.is_error and tools.ask_calls_used == 0 and backends.questions == []


def test_the_limit_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("PAPERPILOT_MCP_ASK_LIMIT", "2")
    assert PaperPilotTools(FakeBackends()).ask_limit == 2
    monkeypatch.delenv("PAPERPILOT_MCP_ASK_LIMIT")
    assert PaperPilotTools(FakeBackends()).ask_limit == 5
    for bad in ("two", "-1"):
        monkeypatch.setenv("PAPERPILOT_MCP_ASK_LIMIT", bad)
        with pytest.raises(ValueError, match="PAPERPILOT_MCP_ASK_LIMIT"):
            PaperPilotTools(FakeBackends())


def _paused_agent():
    """An agent that waits until released, recording one paid call."""
    started, release = threading.Event(), threading.Event()

    def agent(q):
        started.set()
        assert release.wait(20), "the test never released the agent"
        ledger({"node": "synthesizer", "cost": 0.002})
        return {"answer": f"A to {q}", "citations": []}
    return agent, started, release


def test_two_requests_for_the_last_call_run_the_agent_once(database):
    agent, started, release = _paused_agent()
    backends = FakeBackends(agent=agent)
    tools, server = tools_with(backends, ask_limit=1)

    async def run():
        results = {}
        async with Client(server) as client:
            async def ask(name):
                results[name] = await client.call_tool("ask_question", {"question": name})
            async with anyio.create_task_group() as tg:
                tg.start_soon(ask, "first")
                tg.start_soon(ask, "second")
                await anyio.to_thread.run_sync(started.wait, 10)
                await anyio.sleep(0.3)                     # the other request has been refused by now
                release.set()
        return results
    results = anyio.run(run)
    assert sorted(r.is_error for r in results.values()) == [False, True]
    assert len(backends.questions) == 1 and tools.ask_calls_used == 1


def test_a_database_request_completes_while_the_agent_runs(database):
    agent, started, release = _paused_agent()
    tools, server = tools_with(FakeBackends(agent=agent))

    async def run():
        async with Client(server) as client:
            async with anyio.create_task_group() as tg:
                answer = {}

                async def ask():
                    answer["result"] = await client.call_tool("ask_question", {"question": "slow"})
                tg.start_soon(ask)
                await anyio.to_thread.run_sync(started.wait, 10)
                with anyio.fail_after(5):
                    stats = await client.call_tool("corpus_stats", {})
                assert not release.is_set()                  # answered while the agent was still running
                release.set()
            return stats, answer["result"]
    stats, answer = anyio.run(run)
    assert payload(stats)["papers"] == 2 and not answer.is_error


def test_a_client_timeout_keeps_the_call_taken_until_the_agent_finishes(tmp_path):
    """
    Over real stdio (tests/mcp_stdio_tools_fake.py): mcp 2.4.1's in-memory client ignores
    timeouts and cancellation (it waited for the tool), while over stdio read_timeout_seconds
    gives up with RequestTimeoutError, as a client like Claude Code would.
    """
    make_database(tmp_path / "corpus.db")
    release = tmp_path / "release"
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "tests" / "mcp_stdio_tools_fake.py")],
                                   cwd=str(ROOT), env={"PYTHONPATH": str(ROOT),
                                                       "PAPERPILOT_TEST_DB": str(tmp_path / "corpus.db"),
                                                       "PAPERPILOT_TEST_RELEASE": str(release)})

    async def run():
        async with Client(params) as client:
            with pytest.raises(Exception, match="timed out"):          # the client gives up waiting
                await client.call_tool("ask_question", {"question": "slow"}, read_timeout_seconds=1.0)
            stats = await client.call_tool("corpus_stats", {})         # answered while the agent still runs
            busy = await client.call_tool("ask_question", {"question": "meanwhile"})
            release.touch()
            with anyio.fail_after(30):
                while True:                                            # until the abandoned run has finished
                    after = await client.call_tool("ask_question", {"question": "after"})
                    if not (after.is_error and "still running" in after.content[0].text):
                        break
                    await anyio.sleep(0.1)
            return stats, busy, after
    stats, busy, after = anyio.run(run)
    assert not stats.is_error and payload(stats)["papers"] == 2
    assert busy.is_error and "still running" in busy.content[0].text   # the slot stayed taken
    session = payload(after)["session"]
    assert not after.is_error and session["ask_calls_used"] == 2       # "slow" counted, "meanwhile" not
    assert session["cost_usd"] == 0.004                                # the abandoned run's cost is kept
