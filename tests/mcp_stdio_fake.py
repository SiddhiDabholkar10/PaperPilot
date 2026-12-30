"""
A PaperPilot MCP server with a fake warm-up and a noisy fake tool, served over real stdio, for
tests/test_mcp_server.py (plan 4.9, Stage A). Both print to stdout through Python and write to
descriptor 1 directly; none of it may reach the protocol stream. No GPU, Pinecone or LLM.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.mcp_server.server import WarmUp, build_server, serve_stdio   # noqa: E402


def load():
    print("warm-up print → α")
    os.write(1, "warm-up os.write → α\n".encode("utf-8"))
    return "loaded"


warm_up = WarmUp(load)
server = build_server(warm_up)


@server.tool()
def noisy() -> str:
    """A tool that prints to stdout three ways, then answers."""
    warm_up.wait(30)
    print("tool print → α")
    os.write(1, b"tool os.write\n")
    print("tool partial line, no newline", end="")
    return f"ok ({warm_up.result})"


if __name__ == "__main__":
    serve_stdio(server)
