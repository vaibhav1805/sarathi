"""Hooks: the deterministic edges of the graph.

- The Stop hook runs the contract's deterministic checks before the worker is
  allowed to finish. Failing checks send the worker back with the failures.
- The PreToolUse guard denies edits to protected paths (so the worker cannot
  weaken the tests that judge it), refuses pushes, merges and sudo, and refuses
  reads of files that look like secrets, through the file tools and the shell.

Both are plain async callables with the Agent SDK hook signature, so they can
be unit-tested without a model.
"""

from __future__ import annotations

import asyncio
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .contract import GoalContract
from .policy import is_protected
from .secretfiles import is_secret_path
from .verifier import Report, Verifier

_WORKER_DENY = [
    (r"\bgit\s+push\b", "pushing is the commander's job, after verification"),
    (r"\bgh\s+pr\s+(merge|create)\b", "pull requests are opened by the commander as drafts"),
    (r"\bsudo\b", "no sudo"),
    (r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f)", "destructive git command"),
    (r"\.sarathi\b", "Sarathi's own state is off limits"),
]


def make_stop_hook(
    verifier: Verifier,
    contract: GoalContract,
    max_blocks: int = 3,
    on_report: Callable[[Report, bool], None] | None = None,
):
    state = {"blocks": 0}

    async def stop_hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        report = await asyncio.get_running_loop().run_in_executor(None, lambda: verifier.verify(contract, include_reviews=False))
        if report.passed or state["blocks"] >= max_blocks:
            # Passed, or out of in-session retries: let the worker stop. On a
            # failure the commander re-plans with fresh context.
            if on_report:
                on_report(report, False)
            return {}
        state["blocks"] += 1
        if on_report:
            on_report(report, True)
        failing = "\n".join(r.line() for r in report.failures)
        return {
            "decision": "block",
            "reason": (
                "You are not done. The goal contract's checks were run independently and these fail:\n"
                f"{failing}\n\nFix the cause in the code. Do not edit the checks or protected files. "
                "Stop again when you believe they pass."
            ),
        }

    stop_hook.state = state  # type: ignore[attr-defined]
    return stop_hook


def make_guard_hook(repo: Path, protected: list[str]):
    repo = Path(repo).resolve()

    def _rel(path: str) -> str | None:
        p = Path(path)
        p = (repo / p).resolve() if not p.is_absolute() else p.resolve()
        if p != repo and repo not in p.parents:
            return None
        return str(p.relative_to(repo))

    async def guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        tool = input_data.get("tool_name", "")
        args = input_data.get("tool_input", {}) or {}
        reason = None
        if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            target = args.get("file_path") or args.get("notebook_path") or ""
            rel = _rel(target)
            if rel is None:
                reason = f"{target} is outside the repo"
            elif rel.startswith(".sarathi") or is_protected(rel, protected):
                reason = f"{rel} is protected by the goal contract"
        elif tool in ("Read", "Grep", "Glob"):
            reason = _secret_reason(tool, args)
        elif tool == "Bash":
            cmd = str(args.get("command", ""))
            for pat, why in _WORKER_DENY:
                if re.search(pat, cmd):
                    reason = why
                    break
            else:
                reason = bash_secret_reason(cmd, repo)
        if reason:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        return {}

    return guard


def _secret_reason(tool: str, args: dict[str, Any]) -> str | None:
    # Grep's `pattern` is a regex over file contents, not a path; Glob's `pattern` is a path pattern
    keys = {"Read": ("file_path",), "Grep": ("path", "glob"), "Glob": ("pattern", "path")}.get(tool, ())
    for key in keys:
        val = str(args.get(key) or "")
        if val and is_secret_path(val.rstrip("/*")):
            return f"{val} looks like a secrets file; Sarathi never sends those to a model"
    return None


# Shell commands that print the environment, where model credentials live.
_ENV_DUMP = [
    (
        r"(^|[;&|(`]|\$\()\s*(printenv|export\s+-p|declare\s+-x|set)\s*($|[;&|)`>])",
        "printing the environment can show credentials",
    ),
    (r"(^|[;&|(`]|\$\()\s*env\s*($|[;&|)`>])", "printing the environment can show credentials"),
    (r"/proc/[^\s/]+/environ", "reading a process environment can show credentials"),
    (
        r"\$\{?[A-Za-z_]*(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|CREDENTIAL|PRIVATE_KEY)[A-Za-z_]*",
        "that variable looks like a credential",
    ),
]


def bash_secret_reason(cmd: str, repo: Path | None = None) -> str | None:
    """Refuse a shell command that names a secret-looking file or prints credentials.

    A guard against the obvious reads (cat .env, grep -r key ~/.aws, printenv),
    not a sandbox: the README says to keep real secrets out of the container.
    """
    for pat, why in _ENV_DUMP:
        if re.search(pat, cmd):
            return why
    try:
        words = shlex.split(cmd, comments=True)
    except ValueError:
        words = cmd.split()
    for word in words:
        for piece in re.split(r"[=:,<>|;&()`]", word):
            piece = piece.strip("'\"").rstrip("/*")
            if not piece or piece.startswith("-"):
                continue
            looks_like_path = "/" in piece or "." in piece or (repo is not None and (Path(repo) / piece).exists())
            if looks_like_path and is_secret_path(piece):
                return f"{piece} looks like a secrets file; Sarathi never sends those to a model"
    return None


def make_secret_guard():
    """PreToolUse hook for read-only agents: refuse Read/Grep/Glob on files that look like secrets."""

    async def guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        tool = input_data.get("tool_name", "")
        if tool not in ("Read", "Grep", "Glob"):
            return {}
        reason = _secret_reason(tool, input_data.get("tool_input", {}) or {})
        if not reason:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    return guard
