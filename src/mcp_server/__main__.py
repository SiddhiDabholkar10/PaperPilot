"""`python -m src.mcp_server`: serve PaperPilot over stdio (plan 4.9)."""
from src.mcp_server.server import build_paperpilot_server, serve_stdio

if __name__ == "__main__":
    serve_stdio(build_paperpilot_server())
