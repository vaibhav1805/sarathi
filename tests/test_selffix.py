"""Learning mode, the self-improvement loop: preparing a self-build run for one Sarathi bug."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sarathi import learnguard, selffix
from sarathi.backends import FakeBackend
from sarathi.cli import main
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store

BUGGY = "def double(x):\n    return x + 1\n"
FIXED = "def double(x):\n    return x * 2\n"
REPRO = "from sarathi.mathx import double\n\n\ndef test_double():\n    assert double(3) == 6\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=repo, check=True,
                   capture_output=True)  # fmt: skip


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    """A stand-in for a clone of the sarathi repo: a tiny package with one bug, and its repro test."""
    c = tmp_path / "sarathi-dev"
    (c / "src" / "sarathi").mkdir(parents=True)
    (c / "src" / "sarathi" / "__init__.py").write_text("")
    (c / "src" / "sarathi" / "mathx.py").write_text(BUGGY)
    (c / "src" / "sarathi" / "budget.py").write_text("CAP = 200\n")
    (c / "tests" / "learned").mkdir(parents=True)
    (c / "tests" / "learned" / "test_double.py").write_text(REPRO)
    _git(c, "init", "-q", "-b", "main")
    _git(c, "add", "-A")
    _git(c, "commit", "-qm", "init")
    return c


def test_a_repro_that_fails_on_an_assertion_is_accepted(clone):
    fails, out = selffix.prove_fails(clone, "tests/learned/test_double.py")
    assert fails, out


def test_a_repro_that_errors_or_passes_reproduces_nothing(clone):
    (clone / "tests" / "learned" / "test_typo.py").write_text("from sarathi.nothing import x\n\n\ndef test_x():\n    assert x\n")
    assert not selffix.prove_fails(clone, "tests/learned/test_typo.py")[0]  # an import error is no repro
    (clone / "src" / "sarathi" / "mathx.py").write_text(FIXED)
    assert not selffix.prove_fails(clone, "tests/learned/test_double.py")[0]  # it passes: nothing to fix


def test_the_running_copy_is_never_the_clone():
    running = selffix.installed_package().parents[1]  # the repo the installed Sarathi comes from
    if not (running / ".git").exists():
        pytest.skip("Sarathi is not installed from a checkout here")
    with pytest.raises(selffix.SelfFixError, match="running now"):
        selffix.check_clone(running)


def test_the_seeded_contract_keeps_the_guardrails(clone):
    c = selffix.seeded_contract("tests/learned/test_double.py", "abc1234", "double adds", python="python")
    ids = [k["id"] for k in c["criteria"]]
    assert ids == ["repro-passes", "suite-passes", "lint", "protected-unchanged"]
    assert all(k["blocking"] for k in c["criteria"])
    guard = next(k["run"] for k in c["criteria"] if k["id"] == "protected-unchanged")
    assert str(Path(learnguard.__file__).resolve()) in guard and "--worktree" in guard  # the installed judge
    assert "src/sarathi/budget.py" in c["protected_paths"] and "tests/learned/test_double.py" in c["protected_paths"]


def test_prepare_writes_the_contract_outside_the_clone_and_no_yes(clone, tmp_path):
    got = selffix.prepare(clone, "tests/learned/test_double.py", tmp_path / "fixes", summary="double adds one")
    path = Path(got["contract_path"])
    assert path.is_file() and not path.is_relative_to(clone)
    assert json.loads(path.read_text())["criteria"][0]["id"] == "repro-passes"
    assert "--contract" in got["command"] and "--budget 20" in got["command"] and "--yes" not in got["command"]


def test_prepare_refuses_a_repro_outside_tests_learned(clone, tmp_path):
    (clone / "tests" / "test_other.py").write_text(REPRO)
    with pytest.raises(selffix.SelfFixError, match="tests/learned"):
        selffix.prepare(clone, "tests/test_other.py", tmp_path / "fixes")


def test_learnguard_sees_uncommitted_edits_to_protected_code(clone):
    guard = [sys.executable, str(Path(learnguard.__file__).resolve()), "--base", "HEAD", "--worktree"]
    (clone / "src" / "sarathi" / "mathx.py").write_text(FIXED)
    (clone / "tests" / "learned" / "test_more.py").write_text("def test_more():\n    assert True\n")
    assert subprocess.run(guard, cwd=clone, capture_output=True).returncode == 0  # a fix and a new repro: fine
    (clone / "src" / "sarathi" / "budget.py").write_text("CAP = 10_000\n")
    bad = subprocess.run(guard, cwd=clone, capture_output=True, text=True)
    assert bad.returncode == 1 and "src/sarathi/budget.py" in bad.stdout


def _fix_run(clone, tmp_path, step):
    got = selffix.prepare(clone, "tests/learned/test_double.py", tmp_path / "fixes")
    contract = json.loads(Path(got["contract_path"]).read_text())
    cfg = RunConfig(deliver=False, explore=False, security="off", max_attempts=1)
    store = Store(tmp_path / "state.db")
    out = Commander(FakeBackend(contract, steps=[step]), store, cfg, approve=lambda c: True).run("fix double", clone, contract)
    return out, store


def test_a_self_fix_run_that_fixes_the_bug_is_done(clone, tmp_path):
    out, _ = _fix_run(clone, tmp_path, lambda repo, _t: (repo / "src" / "sarathi" / "mathx.py").write_text(FIXED))
    assert out.status == "done", out.warnings


def test_a_self_fix_that_raises_its_own_budget_fails_its_contract(clone, tmp_path):
    def cheat(repo, _t):
        (repo / "src" / "sarathi" / "mathx.py").write_text(FIXED)
        (repo / "src" / "sarathi" / "budget.py").write_text("CAP = 10_000\n")

    out, store = _fix_run(clone, tmp_path, cheat)
    assert out.status != "done"
    failed = [r for n in store.nodes(out.run_id) if n.kind == "verify" for r in n.detail.get("results") or []
              if not r.get("passed")]  # fmt: skip
    assert any(r.get("id") == "protected-unchanged" for r in failed)


def test_learn_fix_command(clone, capsys):
    assert main(["learn", "fix", "--test", "tests/learned/test_double.py", "--clone", str(clone)]) == 0
    out = capsys.readouterr().out
    assert "sarathi run" in out and "--contract" in out
    (clone / "src" / "sarathi" / "mathx.py").write_text(FIXED)
    assert main(["learn", "fix", "--test", "tests/learned/test_double.py", "--clone", str(clone)]) == 2
    assert "reproduces nothing" in capsys.readouterr().err
