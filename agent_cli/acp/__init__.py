"""Agent Client Protocol (v1) support: run coder inside an editor. See docs/acp.md.

transport: JSON-RPC 2.0 over stdio · server: agent-acp, initialize and dispatch ·
session: a Coder (ask, code) and an Agent (agent) per session, turns in a worker
thread · ui: AcpUI (ui.UI over ACP) · agent: AcpAgent, the tool loop as tool calls ·
commands: /review, /test-gen, /doc, /compile · proc: streamed, cancellable processes
"""
