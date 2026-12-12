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
import re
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
    heads: dict[str, str] = field(default_factory=dict)  # repo -> repo_state() at scan time (HEAD, plus edits)
    behind: dict[str, int] = field(default_factory=dict)  # repo -> commits its upstream has that it lacks, at refresh
    fetched_at: str = ""  # when refresh last ran `git fetch`
    summary: dict[str, Any] = field(default_factory=dict)  # crossdep's scan summary
    exclude: list[str] = field(default_factory=list)  # repo names or paths left out (init --exclude)
    depth: int = 2  # folder levels searched for repos

    def contains(self, path: str | Path) -> bool:
        p = Path(path).resolve()
        if p == Path(self.root) or p.is_relative_to(Path(self.root)):
            return True
        return any(p == Path(r) or p.is_relative_to(Path(r)) for r in self.repos)

    def stale_repos(self) -> list[str]:
        """Repos whose code changed since the scan: a new commit or checkout, or edits not committed yet.

        Also lists repos added to or removed from `repos` since then. A state saved by an
        older Sarathi (a bare commit id) still compares: a clean repo's state is its commit id.
        """
        now = {r: repo_state(r) for r in self.repos}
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


def _git(repo: str | Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def repo_state(repo: str | Path) -> str:
    """What the service map was built from: HEAD, plus a digest of edits not committed yet.

    A clean work tree gives the bare commit id. Tracked edits (staged or not) are
    hashed from `git diff HEAD`; untracked files that git does not ignore count by
    name, size and modification time, so their contents are never read. The digest
    stays on this machine. "" when REPO is not a git repo.
    """
    head = git_head(repo)
    if not head:
        return ""
    diff = _git(repo, "diff", "HEAD", "--no-ext-diff", "--no-color", "--binary")
    others = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    if diff is None or others is None or diff.returncode != 0 or others.returncode != 0:
        return head
    names = [n for n in others.stdout.decode(errors="replace").split("\0") if n]
    if not diff.stdout and not names:
        return head
    h = hashlib.sha256(diff.stdout)
    for n in sorted(names)[:20000]:
        try:
            st = (Path(repo) / n).stat()
        except OSError:
            continue
        h.update(f"\0{n}\0{st.st_size}\0{st.st_mtime_ns}".encode())
    return f"{head}+edits:{h.hexdigest()[:12]}"


def behind_upstream(repo: str | Path) -> int | None:
    """Commits on the branch's upstream (as of the last fetch) that the local branch lacks. None without an upstream."""
    out = _git(repo, "rev-list", "--count", "HEAD..@{upstream}", timeout=20)
    if out is None or out.returncode != 0:
        return None
    try:
        return int(out.stdout.strip() or 0)
    except ValueError:
        return None


def fetch(repo: str | Path, timeout: float = 60) -> str | None:
    """`git fetch` for REPO: updates remote-tracking refs only, never the work tree or local branches.

    Never prompts: password prompts and SSH passphrase prompts are turned off, so a
    remote that needs them fails fast. Returns None on success, else a short reason.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if "GIT_SSH_COMMAND" not in env and "GIT_SSH" not in env:
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout:.0f}s"
    except OSError as exc:
        return str(exc)
    if out.returncode != 0:
        lines = [ln for ln in (out.stderr or "").strip().splitlines() if ln.strip()]
        reason = lines[-1] if lines else f"git fetch exited {out.returncode}"
        return re.sub(r"://[^/@\s]+@", "://", reason)[:200]  # never echo credentials from a remote URL
    return None


def lag_text(lag: dict[str, int], fetched_at: str = "") -> str:
    when = f" (as of the fetch at {fetched_at})" if fetched_at else " (as of your last git fetch)"
    items = sorted(lag.items(), key=lambda kv: -kv[1])
    return "behind upstream" + when + ": " + ", ".join(f"{name} by {n} commit(s)" for name, n in items[:8])


def workspace_lag(repo: str | Path) -> tuple[dict[str, int], str]:
    """({repo name: commits behind upstream}, last fetch time) for the workspace holding REPO, or REPO alone.

    Read from local remote-tracking refs, so no network: as fresh as the last `git fetch`
    (`sarathi refresh` runs one).
    """
    ws = Config.load().workspace_for(repo)
    repos = ws.repos if ws else [str(Path(repo).resolve())]
    lag = {}
    for r in repos:
        n = behind_upstream(r)
        if n:
            lag[Path(r).name] = n
    return lag, (ws.fetched_at if ws else "")
