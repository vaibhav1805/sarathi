"""A PreToolUse hook for Claude Code (shipped in the plugin).

The person approves a contract; the agent that asked for the run must not.
This denies the agent's own attempts to run `sarathi approve` or to write a
job's approval file. It is a guard rail for mistakes, not a sandbox: the
approval dialog (MCP elicitation) is the channel the agent cannot answer.
"""

from __future__ import annotations

import re
from typing import Any

_APPROVE = re.compile(r"\bsarathi\b[^\n;|&]*\s(approve)\b|-m\s+sarathi\b[^\n;|&]*\s(approve)\b")
REASON = (
    "Only the person may approve a Sarathi contract. Ask them to answer the approval dialog, "
    "or to run `sarathi approve <job>` in their own terminal."
)


def check(event: dict[str, Any]) -> str | None:
    """Return a reason to deny, or None to let the tool call through."""
    tool = event.get("tool_name", "")
    inp = event.get("tool_input") or {}
    if tool == "Bash":
        cmd = str(inp.get("command", ""))
        if _APPROVE.search(cmd) or "approval.json" in cmd:
            return REASON
    elif tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = str(inp.get("file_path") or inp.get("notebook_path") or "")
        if path.endswith("approval.json") or path.endswith("approval.json.tmp"):
            return REASON
    return None
