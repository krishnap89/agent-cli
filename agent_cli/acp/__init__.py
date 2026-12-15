"""Agent Client Protocol (v1) support: run coder inside an editor. See docs/acp.md.

transport: JSON-RPC 2.0 over stdio · server: agent-acp, initialize and dispatch ·
session: a Coder per session, turns in a worker thread · ui: AcpUI (ui.UI over ACP)
"""
