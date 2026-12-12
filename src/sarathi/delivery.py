"""Delivery: a local branch and commit, and optionally a draft pull request.

Sarathi never merges. Opening the draft PR needs `--pr` and an authenticated
`gh`; without it the work stays on a local branch for the developer.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Delivery:
    branch: str | None = None
    commit: str | None = None
    pr_url: str | None = None
    note: str = ""


# Never commit Sarathi's own state, or caches a check run may have left behind, even without a .gitignore.
_EXCLUDE = [
    ":(exclude,glob)**/.sarathi/**",
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/.pytest_cache/**",
    ":(exclude,glob)**/.ruff_cache/**",
    ":(exclude,glob)**/node_modules/**",
    ":(exclude,glob)**/*.pyc",
]


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=check)


def is_git_repo(repo: Path) -> bool:
    return _git(repo, "rev-parse", "--is-inside-work-tree", check=False).returncode == 0


def _local_setup(repo: Path) -> list[str]:
    """Sarathi's own Claude Code entry, when `sarathi init` wrote it into this repo and git doesn't track it.

    init now lists it in .git/info/exclude; this also covers repos set up before that.
    """
    path = repo / ".mcp.json"
    if not path.is_file() or _git(repo, "ls-files", "--error-unmatch", "--", ".mcp.json", check=False).returncode == 0:
        return []
    try:
        servers = json.loads(path.read_text()).get("mcpServers", {})
    except (ValueError, AttributeError):
        return []
    return [":(exclude,top).mcp.json"] if isinstance(servers, dict) and "sarathi" in servers else []


def changed_files(repo: Path) -> list[str]:
    if not is_git_repo(repo):
        return []
    excl = _EXCLUDE + _local_setup(repo)
    out = _git(repo, "status", "--porcelain", "--untracked-files=all", "--", ".", *excl, check=False).stdout
    return [line[3:] for line in out.splitlines() if line.strip()]


def deliver(repo: Path, run_id: str, title: str, body: str, open_pr: bool = False) -> Delivery:
    repo = Path(repo)
    if not is_git_repo(repo):
        return Delivery(note="not a git repository; changes left in place")
    files = changed_files(repo)
    if not files:
        return Delivery(note="no changes to deliver")
    branch = f"sarathi/{run_id}"
    _git(repo, "checkout", "-b", branch)
    _git(repo, "add", "-A", "--", ".", *_EXCLUDE, *_local_setup(repo))
    _git(
        repo,
        "-c",
        "user.name=Sarathi",
        "-c",
        "user.email=sarathi@users.noreply.github.com",
        "commit",
        "-m",
        f"{title}\n\n{body}\n\nSarathi-Run: {run_id}",
    )
    commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    d = Delivery(branch=branch, commit=commit, note=f"committed {len(files)} file(s) on {branch}")
    if open_pr:
        push = _git(repo, "push", "-u", "origin", branch, check=False)
        if push.returncode != 0:
            d.note += f"; push failed: {push.stderr.strip()[:300]}"
            return d
        pr = subprocess.run(
            ["gh", "pr", "create", "--draft", "--title", title, "--body", body, "--head", branch],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        if pr.returncode == 0:
            d.pr_url = pr.stdout.strip().splitlines()[-1]
            d.note += "; draft PR opened"
        else:
            d.note += f"; draft PR failed: {pr.stderr.strip()[:300]}"
    return d
