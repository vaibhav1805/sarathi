"""Contract refinement: a separate reviewer may narrow a check that keeps failing while the work is right."""

import json
import subprocess
from pathlib import Path

import pytest

from sarathi import refine
from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.contract import CONTRACT_SCHEMA, Criterion, GoalContract
from sarathi.store import Store
from sarathi.verifier import Verifier

# A check that is wrong in a way lint cannot see: the repo-wide search for the old name
# also matches the new test, which has to name the old function to prove it is gone.
CONTRACT = {
    "goal": "Rename old_name to new_name",
    "criteria": [
        {"id": "renamed", "description": "app.py defines new_name", "kind": "file_contains", "path": "app.py",
         "pattern": r"def new_name\(", "blocking": True},
        {"id": "old-name-gone", "description": "nothing calls old_name", "kind": "command",
         "run": "! grep -rnF old_name --exclude-dir=.git .", "blocking": True},
        {"id": "test-passes", "description": "the new test passes", "kind": "command",
         "run": "python3 -m unittest test_app.py", "blocking": True},
    ],
}  # fmt: skip

TEST = """import unittest


class T(unittest.TestCase):
    def test_renamed(self):
        src = open("app.py").read()
        self.assertIn("def new_name(", src)
        self.assertNotIn("old_name", src)
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "app"
    r.mkdir()
    (r / "app.py").write_text("def old_name():\n    return 1\n")
    run = lambda *a: subprocess.run(a, cwd=r, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    run("git", "add", "-A")
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")
    return r


def step_rename(repo: Path, _turn: int) -> None:
    (repo / "app.py").write_text("def new_name():\n    return 1\n")
    (repo / "test_app.py").write_text(TEST)


def _run(repo, tmp_path, answer, approve=None, **cfg):
    fb = FakeBackend(CONTRACT, steps=[step_rename], refine_answer=answer)
    store = Store(tmp_path / "state.db")
    cfg = {"budget_usd": 1.0, "stop_blocks": 0, "deliver": False, **cfg}
    out = Commander(fb, store, RunConfig(**cfg), approve_refinement=approve).run("rename old_name", repo)
    return out, store, fb


def test_narrower_check_that_hides_only_a_new_file_is_applied_on_its_own(repo, tmp_path):
    answer = {"verdict": "check_wrong", "reason": "the search matches the new test", "ignore": ["./test_app.py"]}
    out, store, fb = _run(repo, tmp_path, answer)
    assert out.status == "done", out.warnings
    assert fb.calls.count("work") == 2 and fb.calls.count("refine") == 1  # no third worker attempt
    gone = next(c for c in out.contract.criteria if c.id == "old-name-gone")
    assert gone.ignore == ["test_app.py"] and gone.run == CONTRACT["criteria"][1]["run"]
    stored = json.loads(store.run(out.run_id)["contract_json"])
    assert next(c for c in stored["criteria"] if c["id"] == "old-name-gone")["ignore"] == ["test_app.py"]
    kinds = [n.kind for n in store.nodes(out.run_id)]
    assert kinds[-5:] == ["refine", "verify", "security", "loop", "retro"]  # then the security review, stage record, retro
    node = [n for n in store.nodes(out.run_id) if n.kind == "refine"][0]
    assert node.status == "done" and node.detail["auto"] and node.detail["applied"]
    assert "run without: test_app.py" in store.to_dot(out.run_id) and "applied on its own" in store.to_dot(out.run_id)
    # the reviewer saw the failing output and the new file
    asked = fb.refine_asked[0]
    assert asked["check"] == "old-name-gone" and "test_app.py" in asked["failure"] and "test_app.py" in asked["change"]
    assert 0 < asked["budget_usd"] < 1.0  # the reviewer's call is capped by what the run may still spend (#42)
    # the hidden file is still in the repo: only the check's copy went without it
    assert (repo / "test_app.py").exists()


def test_hiding_a_file_the_run_did_not_add_needs_a_yes(repo, tmp_path):
    answer = {"verdict": "check_wrong", "reason": "app.py is noise", "ignore": ["app.py"]}
    out, store, _ = _run(repo, tmp_path, answer)
    assert out.status == "stuck"
    assert any("did not add: app.py" in w and "needs a yes" in w for w in out.warnings)
    node = [n for n in store.nodes(out.run_id) if n.kind == "refine"][0]
    assert node.status == "skipped" and not node.detail["applied"]
    assert "ignore" not in json.loads(store.run(out.run_id)["contract_json"])["criteria"][1]


def test_a_yes_applies_a_proposal_that_needs_one(repo, tmp_path):
    seen = []

    def approve(old, new, reason):
        seen.append((old.id, new.ignore, reason))
        return True

    answer = {"verdict": "check_wrong", "reason": "app.py is noise", "ignore": ["app.py", "test_app.py"]}
    out, store, _ = _run(repo, tmp_path, answer, approve=approve)
    assert out.status == "done"
    assert seen == [("old-name-gone", ["app.py", "test_app.py"], "app.py is noise")]
    assert "with your yes" in store.to_dot(out.run_id)


def test_a_replacement_check_is_never_applied_without_a_yes(repo, tmp_path):
    answer = {
        "verdict": "check_wrong",
        "reason": "only app.py matters",
        "replacement": {"kind": "command", "description": "app.py has no old_name", "run": "! grep -F old_name app.py"},
    }
    out, _, _ = _run(repo, tmp_path, answer)
    assert out.status == "stuck"
    assert any("changes what done means" in w for w in out.warnings)


def test_work_wrong_changes_nothing(repo, tmp_path):
    out, store, _ = _run(repo, tmp_path, {"verdict": "work_wrong", "reason": "old_name is still used"})
    assert out.status == "stuck"
    assert out.contract.criteria[1].ignore is None


def test_refinement_can_be_switched_off(repo, tmp_path):
    out, _, fb = _run(repo, tmp_path, {"verdict": "check_wrong", "reason": "x", "ignore": ["test_app.py"]}, refine=False)
    assert out.status == "stuck" and "refine" not in fb.calls


def test_verifier_runs_an_ignoring_check_on_a_copy(repo):
    (repo / "test_app.py").write_text("old_name\n")
    c = Criterion(
        id="gone", kind="command", run="! grep -rnF old_name --exclude-dir=.git . && rm -f app.py", ignore=["test_app.py"]
    )
    (repo / "app.py").write_text("def new_name(): pass\n")
    res = Verifier(repo).verify(GoalContract(goal="g", criteria=[c]))
    assert res.passed, res.summary()
    assert "without test_app.py" in res.results[0].detail
    assert (repo / "app.py").exists() and (repo / "test_app.py").exists()  # the real repo is untouched


def test_guarding_checks_are_never_refined():
    old = Criterion.model_construct(id="impact-scope", kind="impact_scope", blocking=True)
    d = refine.judge(
        old, {"verdict": "check_wrong", "reason": "r", "ignore": ["x.py"]}, {"x.py"}, GoalContract.model_construct(goal="g")
    )
    assert d.proposed is None and "never refined" in d.note


def test_protected_files_are_never_hidden_on_its_own():
    old = Criterion(id="c", kind="command", run="true")
    contract = GoalContract.model_construct(goal="g", criteria=[old], protected_paths=["tests/test_a.py::test_x"])
    d = refine.judge(old, {"verdict": "check_wrong", "reason": "r", "ignore": ["tests/test_a.py"]}, {"tests/test_a.py"}, contract)
    assert d.proposed is not None and not d.auto and "protected" in d.note


def test_the_model_cannot_write_ignore_into_a_first_contract():
    assert "ignore" not in CONTRACT_SCHEMA["properties"]["criteria"]["items"]["properties"]
    with pytest.raises(ValueError):
        Criterion(id="c", kind="file_exists", path="a", ignore=["b"])
    with pytest.raises(ValueError):
        Criterion(id="c", kind="command", run="true", ignore=["../outside"])


def test_refinement_is_not_asked_when_the_run_cannot_pay_for_it(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(Commander, "_review_cap", lambda self, run_id: 0.01)  # under one call's minimum
    answer = {"verdict": "check_wrong", "reason": "the search matches the new test", "ignore": ["./test_app.py"]}
    out, store, fb = _run(repo, tmp_path, answer)
    assert fb.calls.count("refine") == 0
    nodes = [n for n in store.nodes(out.run_id) if n.kind == "refine"]
    assert nodes and all("not run (budget)" in n.detail.get("reason", "") for n in nodes)
