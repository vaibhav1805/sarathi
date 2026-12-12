"""Delivery never commits Sarathi's own local setup."""

import json
import subprocess
from pathlib import Path

from sarathi.delivery import changed_files, deliver


def _repo(path: Path) -> Path:
    path.mkdir()
    (path / "app.py").write_text("x = 1\n")
    run = lambda *a: subprocess.run(a, cwd=path, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    run("git", "add", "-A")
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")
    return path


def test_an_untracked_mcp_json_from_sarathi_init_is_never_committed(tmp_path):
    repo = _repo(tmp_path / "solo")
    # written by an older `sarathi init`, before it listed the file in .git/info/exclude
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"sarathi": {"command": "sarathi", "args": ["mcp"]}}}))
    (repo / "app.py").write_text("x = 2\n")
    assert changed_files(repo) == ["app.py"]
    d = deliver(repo, "r1", "change x", "body")
    shown = subprocess.run(["git", "show", "--name-only", "--format=", d.commit], cwd=repo, capture_output=True, text=True)
    assert shown.stdout.split() == ["app.py"]
    assert (repo / ".mcp.json").exists()


def test_a_project_mcp_json_the_task_adds_is_still_delivered(tmp_path):
    repo = _repo(tmp_path / "solo")
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"docs": {"command": "docs-server"}}}))
    assert changed_files(repo) == [".mcp.json"]
