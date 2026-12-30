"""
PaperPilot as a local MCP server over stdio (plan 4.9, a pilot). Run from the repo root:

    python -m src.mcp_server

Imports nothing on purpose: the agent stack prints while it loads, so it is imported only after
the SDK's stdio transport has moved descriptor 1 to stderr (review of the 4.9 plan).
"""
