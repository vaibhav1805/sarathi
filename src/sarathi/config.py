"""Where Sarathi keeps its own state, and the workspaces `sarathi init` set up.

Everything lives under one folder, outside your repos:

    $SARATHI_HOME (default ~/.local/state/sarathi)
      config.json                      crossdep binary + one entry per workspace
      sarathi.db                       runs and plan graphs
      bin/crossdep                     crossdep, when Sarathi downloaded it
      workspaces/<name>-<hash>/        one folder per workspace
        crossdep.db                    the service graph of every repo in it
        docs/                          crossdep structure docs (only with --docs)
      jobs/<id>/                       runs started from Claude Code
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CONFIG_VERSION = 1


def home() -> Path:
    return Path(os.environ.get("SARATHI_HOME") or Path.home() / ".local" / "state" / "sarathi")


def config_path() -> Path:
    return home() / "config.json"


def default_db() -> str:
    return str(home() / "sarathi.db")


@dataclass
class Workspace:
    root: str  # the folder you pointed `sarathi init` at
    repos: list[str] = field(default_factory=list)  # absolute paths scanned into one graph
    crossdep_db: str = ""
    docs_dir: str | None = None  # crossdep structure docs, when the model pass ran
    scanned_at: str = ""
    heads: dict[str, str] = field(default_factory=dict)  # repo -> HEAD commit at scan time
    summary: dict[str, Any] = field(default_factory=dict)  # crossdep's scan summary
    exclude: list[str] = field(default_factory=list)  # repo names or paths left out (init --exclude)
    depth: int = 2  # folder levels searched for repos

    def contains(self, path: str | Path) -> bool:
        p = Path(path).resolve()
        if p == Path(self.root) or p.is_relative_to(Path(self.root)):
            return True
        return any(p == Path(r) or p.is_relative_to(Path(r)) for r in self.repos)

    def stale_repos(self) -> list[str]:
        """Repos whose HEAD moved since the scan (or that were added or removed)."""
        now = {r: git_head(r) for r in self.repos}
        return sorted(r for r in now if now[r] != self.heads.get(r)) + sorted(set(self.heads) - set(now))


@dataclass
class Config:
    version: int = CONFIG_VERSION
    crossdep_bin: str | None = None
    crossdep_version: str | None = None
    workspaces: list[Workspace] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        path = path or config_path()
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text())
        except ValueError as exc:
            raise SystemExit(f"{path} is not valid JSON ({exc}); fix or delete it and run `sarathi init` again") from exc
        ws = [Workspace(**{k: v for k, v in w.items() if k in Workspace.__dataclass_fields__}) for w in raw.get("workspaces", [])]
        return cls(
            version=raw.get("version", CONFIG_VERSION),
            crossdep_bin=raw.get("crossdep_bin"),
            crossdep_version=raw.get("crossdep_version"),
            workspaces=ws,
        )

    def save(self, path: Path | None = None) -> Path:
        path = path or config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n")
        tmp.replace(path)
        return path

    def workspace_for(self, path: str | Path) -> Workspace | None:
        """The most specific workspace that holds PATH."""
        hits = [w for w in self.workspaces if w.contains(path)]
        return max(hits, key=lambda w: len(w.root), default=None)

    def put(self, ws: Workspace) -> None:
        self.workspaces = [w for w in self.workspaces if w.root != ws.root] + [ws]


def workspace_dir(root: str | Path) -> Path:
    root = Path(root).resolve()
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:8]
    name = "".join(c if c.isalnum() or c in "-_." else "-" for c in root.name) or "root"
    return home() / "workspaces" / f"{name}-{digest}"


def git_head(repo: str | Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""
