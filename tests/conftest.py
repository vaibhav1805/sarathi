import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples"))


@pytest.fixture(autouse=True)
def _sarathi_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test gets its own $SARATHI_HOME: runs write scorecards, retros and the learning queue there,
    never into the home folder of whoever runs the tests."""
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path_factory.mktemp("sarathi-home")))


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "textkit"
    shutil.copytree(ROOT / "examples" / "sample-repo", repo)
    run = lambda *a: subprocess.run(a, cwd=repo, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    run("git", "add", "-A")
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")
    return repo


def _git_init(repo: Path) -> None:
    run = lambda *a: subprocess.run(a, cwd=repo, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    run("git", "add", "-A")
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")


@pytest.fixture
def minishop(tmp_path: Path) -> Path:
    """payment <- web (frontend + gateway) <- loadgen, as a git repo."""
    repo = tmp_path / "shop"
    shutil.copytree(ROOT / "tests" / "fixtures" / "minishop", repo)
    _git_init(repo)
    return repo


@pytest.fixture
def minishop_graph():
    from sarathi.impact import Evidence, StaticGraph

    return StaticGraph(
        owners={"payment": "payment", "web": "web", "gateway": "web", "loadgen": "loadgen"},
        edges={
            "web->payment": [Evidence("docker-compose.yaml", 12, "compose depends_on", "crossdep:compose")],
            "loadgen->web": [Evidence("docker-compose.yaml", 20, "http address in HOST", "crossdep:compose")],
        },
    )


@pytest.fixture(autouse=True)
def _no_personal_mcp_config(tmp_path_factory, monkeypatch):
    """Runs must not pick up the MCP servers of whoever runs the tests."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


@pytest.fixture(autouse=True)
def _no_local_tools(monkeypatch):
    """Runs must not use the command-line tools installed where the tests run; tests that want
    local tools give the discovery agent their own (see test_explore.py)."""
    monkeypatch.setattr("sarathi.localtools.available", lambda *a, **k: {})
