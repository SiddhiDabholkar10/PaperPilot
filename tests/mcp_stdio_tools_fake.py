"""
The PaperPilot MCP server's real tools with a fake agent, served over real stdio, for the client
timeout test in tests/test_mcp_server.py (plan 4.9, Stage B). The in-memory client ignores timeouts
and cancellation in mcp 2.4.1, so this case needs a real transport.

The database is the SQLite file in PAPERPILOT_TEST_DB. The agent answers "slow" only once the file
PAPERPILOT_TEST_RELEASE exists; every run records one $0.002 call in the usage ledger. No GPU,
Pinecone or LLM.
"""
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agents import llm_client   # noqa: E402
from src.mcp_server.server import Backends, PaperPilotTools, build_paperpilot_server, serve_stdio   # noqa: E402


class StdioFakeBackends(Backends):
    def load(self):
        return object()                       # no retriever needed: no search in this test

    def run_agent(self, question):
        if question == "slow":
            release = Path(os.environ["PAPERPILOT_TEST_RELEASE"])
            deadline = time.monotonic() + 30
            while not release.exists():
                if time.monotonic() > deadline:
                    raise TimeoutError("the test never released the agent")
                time.sleep(0.05)
        llm_client._record({"node": "synthesizer", "cost": 0.002})
        return {"answer": f"A to {question}", "citations": []}

    def connect_database(self):
        return sqlite3.connect(os.environ["PAPERPILOT_TEST_DB"])

    def index_name(self):
        return "v2"


if __name__ == "__main__":
    serve_stdio(build_paperpilot_server(PaperPilotTools(StdioFakeBackends(), ask_limit=5)))
