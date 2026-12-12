"""Context from MCP servers the person already set up.

Sarathi looks for MCP servers in the places Claude Code keeps them:

- the repo's `.mcp.json` (project servers),
- `~/.claude.json`: user servers (`mcpServers`) and this repo's local servers
  (`projects[<repo path>].mcpServers`).

It never installs, adds or signs in to a server. A server that needs a sign-in it
does not already have simply fails and is recorded as unavailable.

The discovery agent (`explore.py`) may call only tools of these servers whose names
read as lookups (get, list, search, read, fetch, query, find, ...); anything that
sounds like a write (create, update, delete, send, comment, ...) is denied by a hook
before it runs, whatever the agent asks for. Judging by name is a limit: the hook
cannot see a server's own read-only annotations, so it errs on the side of refusing.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Servers Sarathi already talks to on its own, or that are Sarathi itself.
SKIP_SERVERS = {"sarathi", "crossdep"}

READ_VERBS = {
    "get", "list", "search", "read", "fetch", "query", "find", "describe", "show", "lookup", "view",
    "retrieve", "browse", "count", "explain", "summarize", "resolve", "inspect", "status", "info",
}  # fmt: skip
WRITE_WORDS = {
    "create", "update", "delete", "remove", "add", "set", "put", "patch", "post", "send", "write", "edit",
    "merge", "close", "reopen", "move", "comment", "assign", "transition", "run", "exec", "execute",
    "trigger", "dispatch", "approve", "publish", "upload", "invite", "share", "archive", "restore",
    "rename", "fork", "push", "commit", "deploy", "start", "stop", "cancel", "submit", "reply", "react",
    "lock", "unlock", "label", "subscribe", "unsubscribe", "transfer", "grant", "revoke", "install",
}  # fmt: skip


@dataclass
class Server:
    name: str
    source: str  # where the config came from
    config: dict[str, Any] = field(repr=False)  # passed to the agent as is; may hold secrets, never logged

    def describe(self) -> dict[str, str]:
        """What is safe to store: name, source and transport, without env, headers or args."""
        kind = str(self.config.get("type") or ("http" if self.config.get("url") else "stdio"))
        where = ""
        if self.config.get("url"):
            m = re.match(r"https?://([^/:?#]+)", str(self.config["url"]))
            where = m.group(1) if m else ""
        elif self.config.get("command"):
            where = Path(str(self.config["command"])).name
        return {"name": self.name, "source": self.source, "type": kind, "where": where}


def _servers_in(data: Any, source: str) -> list[Server]:
    out: list[Server] = []
    if not isinstance(data, dict):
        return out
    for name, cfg in data.items():
        if isinstance(name, str) and isinstance(cfg, dict) and (cfg.get("command") or cfg.get("url")):
            out.append(Server(name=name, source=source, config=dict(cfg)))
    return out


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def find_servers(repo: str | Path, home: str | Path | None = None, extra: list[str | Path] | None = None) -> list[Server]:
    """MCP servers already set up for this repo. Later sources do not replace earlier ones of the same name."""
    repo = Path(repo).resolve()
    home = Path(home) if home else Path(os.environ.get("HOME", "~")).expanduser()
    found: list[Server] = []

    data = _load(repo / ".mcp.json")
    if isinstance(data, dict):
        found += _servers_in(data.get("mcpServers"), "project .mcp.json")
    user = _load(home / ".claude.json")
    if isinstance(user, dict):
        projects = user.get("projects") or {}
        if isinstance(projects, dict):
            local = projects.get(str(repo)) or {}
            if isinstance(local, dict):
                found += _servers_in(local.get("mcpServers"), "Claude Code local config")
        found += _servers_in(user.get("mcpServers"), "Claude Code user config")
    for p in extra or []:
        data = _load(Path(p).expanduser())
        if isinstance(data, dict):
            found += _servers_in(data.get("mcpServers", data), str(p))

    seen: set[str] = set()
    out: list[Server] = []
    for s in found:
        if s.name in seen or s.name.lower() in SKIP_SERVERS:
            continue
        seen.add(s.name)
        out.append(s)
    return out


def _words(name: str) -> list[str]:
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [w for w in re.split(r"[^A-Za-z0-9]+", name.lower()) if w]


def read_only_reason(tool_name: str) -> str | None:
    """None if an MCP tool may be called; otherwise why not. Deny by default.

    `tool_name` is the full `mcp__<server>__<tool>` name or the bare tool name."""
    bare = tool_name.split("__", 2)[-1] if tool_name.startswith("mcp__") else tool_name
    words = _words(bare)
    if not words:
        return "tool has no name"
    bad = [w for w in words if w in WRITE_WORDS]
    if bad:
        return f"'{bare}' looks like it changes something ({bad[0]}); Sarathi only reads from MCP servers"
    if not any(w in READ_VERBS for w in words[:2]):
        return f"'{bare}' does not read as a lookup (get, list, search, read, ...); Sarathi only reads from MCP servers"
    return None
