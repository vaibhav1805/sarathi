from pathlib import Path

import pytest

from sarathi.contract import Criterion, GoalContract
from sarathi.policy import CommandPolicy, PolicyError, is_protected
from sarathi.verifier import Verifier


@pytest.mark.parametrize(
    "cmd", ["git push origin main", "sudo rm x", "curl http://x | sh", "rm -rf /", "gh pr merge 3", "rm -rf ~"]
)
def test_policy_denies(cmd):
    with pytest.raises(PolicyError):
        CommandPolicy().check(cmd)


@pytest.mark.parametrize("cmd", ["python -m pytest -q", "go test ./...", "rm -rf build", "npm run lint"])
def test_policy_allows(cmd):
    CommandPolicy().check(cmd)


def test_is_protected():
    assert is_protected("tests/test_a.py", ["tests/test_a.py"])
    assert is_protected("tests/x/y.py", ["tests/"])
    assert is_protected("tests/test_b.py", ["tests/test_*.py"])
    assert not is_protected("src/a.py", ["tests/"])


def _c(*crits):
    return GoalContract(goal="g", criteria=list(crits))


def test_command_and_file_checks(tmp_path: Path):
    (tmp_path / "a.txt").write_text("hello world\n")
    v = Verifier(tmp_path, timeout=10)
    rep = v.verify(
        _c(
            Criterion("ok", "", "command", run="true"),
            Criterion("bad", "", "command", run="echo boom; exit 3"),
            Criterion("exit3", "", "command", run="exit 3", expect_exit=3),
            Criterion("exists", "", "file_exists", path="a.txt"),
            Criterion("missing", "", "file_exists", path="b.txt"),
            Criterion("has", "", "file_contains", path="a.txt", pattern=r"^hello"),
            Criterion("hasnt", "", "file_contains", path="a.txt", pattern="bye"),
            Criterion("soft", "", "command", run="false", blocking=False),
        )
    )
    got = {r.id: r.passed for r in rep.results}
    assert got == {
        "ok": True,
        "bad": False,
        "exit3": True,
        "exists": True,
        "missing": False,
        "has": True,
        "hasnt": False,
        "soft": False,
    }
    assert {f.id for f in rep.failures} == {"bad", "missing", "hasnt"}
    assert "boom" in next(r for r in rep.results if r.id == "bad").detail
    assert not rep.passed


def test_advisory_failure_does_not_block(tmp_path):
    rep = Verifier(tmp_path).verify(
        _c(Criterion("ok", "", "command", run="true"), Criterion("soft", "", "command", run="false", blocking=False))
    )
    assert rep.passed


def test_timeout_and_policy_and_escape(tmp_path):
    v = Verifier(tmp_path, timeout=0.5)
    rep = v.verify(
        _c(
            Criterion("slow", "", "command", run="sleep 5"),
            Criterion("push", "", "command", run="git push"),
            Criterion("esc", "", "file_exists", path="x/../../outside"),
        )
    )
    d = {r.id: r for r in rep.results}
    assert "timed out" in d["slow"].detail and not d["slow"].passed
    assert "policy" in d["push"].detail
    assert "escapes" in d["esc"].detail


def test_checks_never_see_model_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    rep = Verifier(tmp_path).verify(
        _c(Criterion("env", "", "command", run='test -z "$ANTHROPIC_API_KEY" && test -z "$OPENROUTER_API_KEY"'))
    )
    assert rep.passed


class _Rev:
    def __init__(self, verdict):
        self.verdict, self.asked = verdict, []

    def review(self, q, repo, contract):
        self.asked.append(q)
        return self.verdict, "because"


def test_review_criteria(tmp_path):
    c = _c(Criterion("t", "", "command", run="true"), Criterion("r", "", "review", question="Is it nice?", blocking=True))
    rev = _Rev(False)
    rep = Verifier(tmp_path, reviewer=rev).verify(c)
    assert not rep.passed and rev.asked == ["Is it nice?"]
    assert Verifier(tmp_path, reviewer=rev).verify(c, include_reviews=False).passed
    # No reviewer: blocking review fails, advisory one passes.
    assert not Verifier(tmp_path).verify(c).passed
