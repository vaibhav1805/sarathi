"""A PreToolUse hook for Claude Code (shipped in the plugin).

It also guards assisted mode (here.py): the agent may not approve or end its own contract, edit the kept
contract, or edit the contract's protected files. And learning mode: the agent may not accept or retire a
lesson, or edit the lessons files or the learning queue; those are the person's decisions.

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


_HERE = re.compile(r"\bsarathi\b[^\n;|&]*\shere\s+(approve|reject|stop|record|gate)\b")
HERE_REASON = (
    "Only the person may approve, reject or end an assisted-mode contract. Ask them to type "
    "`! sarathi here approve` (or reject, or stop) at their own prompt."
)


_LESSONS = re.compile(r"\bsarathi\b[^\n;|&]*\slessons\s+(accept|retire)\b")
LESSONS_REASON = (
    "Only the person may accept or retire a lesson, or change the learning queue. Show them the lesson and ask "
    "them to type `! sarathi lessons accept <id>` (or retire) at their own prompt."
)


def _learning_files() -> tuple[str, ...]:
    """The files that hold the person's decisions about lessons and incidents."""
    from . import config, retro

    return (str(config.home() / "projects"), str(retro.queue_path()))


def check(event: dict[str, Any]) -> str | None:
    """Return a reason to deny, or None to let the tool call through."""
    from . import here

    tool = event.get("tool_name", "")
    inp = event.get("tool_input") or {}
    state_dir = str(here.state_dir())
    if tool == "Bash":
        cmd = str(inp.get("command", ""))
        if _HERE.search(cmd) or state_dir in cmd or "sarathi/here/" in cmd:
            return HERE_REASON
        if _APPROVE.search(cmd) or "approval.json" in cmd:
            return REASON
        if _LESSONS.search(cmd) or any(f in cmd for f in _learning_files()) or "queue.jsonl" in cmd:
            return LESSONS_REASON
    elif tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = str(inp.get("file_path") or inp.get("notebook_path") or "")
        if path.endswith("approval.json") or path.endswith("approval.json.tmp"):
            return REASON
        if path.startswith(state_dir):
            return HERE_REASON
        if any(path.startswith(f) for f in _learning_files()):
            return LESSONS_REASON
        return here.guard(event)
    return None
