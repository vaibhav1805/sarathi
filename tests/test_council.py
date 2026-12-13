"""Review council: independent reviewers at the plan gate and the change gate."""

import subprocess
from pathlib import Path

import anyio
import pytest

from sarathi import cli
from sarathi.backends import ClaudeBackend, FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.contract import Criterion, GoalContract
from sarathi.council import (
    CHANGE,
    COUNCIL_SCHEMA,
    LENSES,
    ORDER,
    PLAN,
    ClaudeCouncil,
    Council,
    FakeCouncil,
    merge,
    reviewed_by_council,
    seats_for,
)
from sarathi.store import Store

CONTRACT = {
    "goal": "Rename old_name to new_name",
    "criteria": [
        {"id": "renamed", "description": "app.py defines new_name", "kind": "file_contains", "path": "app.py",
         "pattern": r"def new_name\(", "blocking": True},
    ],
}  # fmt: skip

APPROVE = {"verdict": "approve", "reason": "fine", "findings": [], "add_checks": []}


def obj(issue, evidence="app.py:1", **extra):
    return {"verdict": "object", "reason": issue, "findings": [{"severity": "blocker", "issue": issue,
            "evidence": evidence}], "add_checks": [], **extra}  # fmt: skip


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "app"
    r.mkdir()
    (r / "app.py").write_text("def old_name():\n    return 1\n")
    (r / "README.md").write_text("Call old_name() to get one.\n")
    run = lambda *a: subprocess.run(a, cwd=r, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    run("git", "add", "-A")
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")
    return r


def rename(repo: Path, _turn: int) -> None:
    (repo / "app.py").write_text("def new_name():\n    return 1\n")


def rename_and_drift(repo: Path, _turn: int) -> None:
    """Does the request, plus an edit nobody asked for."""
    (repo / "app.py").write_text("def new_name():\n    return 2  # tidied\n")


def fix_drift(repo: Path, _turn: int) -> None:
    (repo / "app.py").write_text("def new_name():\n    return 1\n")


def update_readme(repo: Path, _turn: int) -> None:
    (repo / "README.md").write_text("Call new_name() to get one.\n")


def _run(repo, tmp_path, answers, steps=(rename,), contract=None, size="1", fb=None, **cfg):
    fb = fb or FakeBackend(CONTRACT, steps=list(steps))
    fc = FakeCouncil(answers)
    store = Store(tmp_path / "state.db")
    cmd = Commander(fb, store, RunConfig(deliver=False, **cfg), council=Council(fc, size=size))
    out = cmd.run("rename old_name to new_name", repo, contract=contract)
    return out, fb, fc, store


# --------------------------------------------------------------------------- sizing and checking answers


def test_size_follows_risk():
    small = GoalContract.from_dict(CONTRACT)
    assert seats_for("auto", small) == ["scope"]
    assert seats_for("auto", small, changed_files=9) == ["scope", "tests"]
    guarded = GoalContract.from_dict({**CONTRACT, "protected_paths": ["tests/"]})
    assert seats_for("auto", guarded) == ["scope", "tests"]
    cross = GoalContract.from_dict({**CONTRACT, "services": ["payment"]})
    assert seats_for("auto", cross) == list(ORDER) == ["scope", "tests", "impact"]
    assert seats_for("off", cross) == [] and seats_for("2", small) == ["scope", "tests"]
    with pytest.raises(ValueError):
        Council(FakeCouncil(), size="7")


def test_seats_can_only_add_valid_safe_new_checks(repo):
    c = GoalContract.from_dict(CONTRACT)
    good = {
        "id": "readme",
        "description": "README names new_name",
        "kind": "command",
        "run": "grep -qF 'new_name()' README.md",
        "blocking": True,
    }
    answer = {
        "verdict": "approve", "reason": "ok", "findings": [],
        "add_checks": [
            good,
            {"id": "x", "description": "d", "kind": "impact_scope", "blocking": True},  # Sarathi's own kind
            {"id": "y", "description": "d", "kind": "command", "run": "sudo true", "blocking": True},  # policy
        ],
    }  # fmt: skip
    v = Council(FakeCouncil({"plan:scope": [answer]})).review(PLAN, c, repo, lenses=["scope"])
    s = v.seats[0]
    assert [x.id for x in s.added] == ["council-scope-readme"]
    assert any("added by Sarathi itself" in r for r in s.rejected) and any("refused by policy" in r for r in s.rejected)

    more = {
        "verdict": "approve", "reason": "ok", "findings": [],
        "add_checks": [
            {"id": "z", "description": "d", "kind": "command", "run": 'grep -qE "foo\\$bar" app.py', "blocking": True},
            {"id": "dup", "description": "same as renamed", "kind": "file_contains", "path": "app.py",
             "pattern": r"def new_name\(", "blocking": True},
            {"id": "opinion", "description": "d", "kind": "review", "question": "Is it nice?", "blocking": True},
            {"id": "bad", "description": "d", "kind": "file_exists", "blocking": True},  # no path
        ],
    }  # fmt: skip
    s = Council(FakeCouncil({"plan:tests": [more]})).review(PLAN, c, repo, lenses=["tests"]).seats[0]
    assert [x.id for x in s.added] == ["council-tests-opinion"]
    assert s.added[0].blocking is False  # a model's opinion never decides done
    assert any("can never pass" in r for r in s.rejected) and any("already has this check" in r for r in s.rejected)
    assert len(s.added) + len(s.rejected) == 3  # at most three proposals per seat; the fourth is dropped


def test_a_check_with_a_bad_service_link_is_kept_without_the_link(repo):
    """Reviewers often label a good check with something that is not a caller->service edge. The check
    stays; the label moves into its evidence, and the summary says so (it used to be refused silently)."""
    c = GoalContract.from_dict(CONTRACT)
    answer = {
        "verdict": "approve", "reason": "ok", "findings": [],
        "add_checks": [
            {"id": "cli", "description": "CLI still parses", "kind": "command", "run": "true", "blocking": True,
             "protects": "CLI users"},
            {"id": "edge", "description": "d", "kind": "command", "run": "true", "blocking": True,
             "protects": "web->nowhere", "evidence": "app.py:1"},
        ],
    }  # fmt: skip
    v = Council(FakeCouncil({"plan:tests": [answer]})).review(PLAN, c, repo, lenses=["tests"], known_services={"web", "payment"})
    s = v.seats[0]
    assert [x.id for x in s.added] == ["council-tests-cli", "council-tests-edge"] and s.rejected == []
    assert all(x.protects is None for x in s.added)
    assert s.added[0].evidence == "protects CLI users"
    assert s.added[1].evidence == "protects web->nowhere; app.py:1"
    assert "not caller->service" in s.adjusted[0] and "nowhere not in the dependency graph" in s.adjusted[1]
    assert "kept check: cli" in v.summary()
    bad = {**APPROVE, "add_checks": [{"id": "bad", "description": "d", "kind": "file_exists", "blocking": True}]}
    s = Council(FakeCouncil({"plan:scope": [bad]})).review(PLAN, c, repo, lenses=["scope"]).seats[0]
    assert not s.added and "not a valid check" in s.rejected[0] and "needs 'path'" in s.rejected[0]


def test_merge_keeps_every_existing_check():
    c = GoalContract.from_dict(CONTRACT)
    extra = Criterion(id="council-scope-x", description="d", kind="command", run="true")
    m = merge(c, [extra, extra])
    assert [x.id for x in m.criteria] == ["renamed", "council-scope-x"]
    assert m.criteria[0] == c.criteria[0] and merge(c, []) is c


def test_schema_and_lenses():
    assert COUNCIL_SCHEMA["required"] == ["verdict", "reason", "findings", "add_checks"]
    # the security seat is the loop's own stage; the product seat joins the change gate when research ran
    assert set(LENSES) == {*ORDER, "security", "product"}
    assert reviewed_by_council({"criteria": [{"id": "council-tests-a"}]}) and not reviewed_by_council(CONTRACT)


def test_a_seat_that_fails_never_blocks(repo):
    class Boom(FakeCouncil):
        def council_review(self, *a):
            raise RuntimeError("model unavailable")

    v = Council(Boom()).review(PLAN, GoalContract.from_dict(CONTRACT), repo)
    assert v.seats[0].verdict == "error" and not v.objections


# --------------------------------------------------------------------------- plan gate


def test_plan_gate_adds_a_check_the_worker_then_has_to_meet(repo, tmp_path):
    readme = {
        "id": "readme-updated",
        "description": "README shows new_name",
        "kind": "command",
        "run": "grep -qF 'new_name()' README.md && ! grep -qF 'old_name' README.md",
        "blocking": True,
    }
    answers = {"plan:scope": [{**APPROVE, "reason": "README documents the old name", "add_checks": [readme]}]}
    out, fb, fc, store = _run(repo, tmp_path, answers, steps=(rename, update_readme))
    assert out.status == "done", out.warnings
    assert "council-scope-readme-updated" in [c.id for c in out.contract.criteria]
    assert (repo / "README.md").read_text() == "Call new_name() to get one.\n"
    stops = [e["message"] for e in store.events(out.run_id) if e["kind"] == "stop-check"]
    assert "council-scope-readme-updated" in stops[0]  # without the council the first stop would have passed
    kinds = [n.kind for n in store.nodes(out.run_id)]
    assert kinds.index("council") < kinds.index("verify")  # baseline comes after the plan gate
    assert [a["key"] for a in fc.asked] == ["plan:scope", "change:scope", "change:security"]


def test_plan_objection_sends_the_contract_back_once(repo, tmp_path):
    wide = {**CONTRACT, "out_of_scope": ["callers outside app.py"]}
    fb = FakeBackend(CONTRACT, steps=[rename], revisions=[wide])
    answers = {"plan:scope": [obj("the contract does not say what happens to callers"), APPROVE]}
    out, fb, fc, store = _run(repo, tmp_path, answers, fb=fb)
    assert out.status == "done"
    assert fb.calls.count("derive") == 2 and "review council objected" in fb.feedback[1]
    assert "callers" in fb.feedback[1]
    assert out.contract.out_of_scope == ["callers outside app.py"]
    titles = [n.title for n in store.nodes(out.run_id)]
    assert "Council reviews the plan again" in titles


def test_plan_objection_that_stays_blocks_before_any_code_changes(repo, tmp_path):
    answers = {"plan:scope": [obj("renaming breaks the public API")]}
    out, fb, fc, store = _run(repo, tmp_path, answers)
    assert out.status == "council_blocked"
    assert "work" not in fb.calls and fb.calls.count("derive") == 2
    assert any("renaming breaks the public API" in w for w in out.warnings)
    assert (repo / "app.py").read_text() == "def old_name():\n    return 1\n"


def test_only_objecting_seats_look_again(repo, tmp_path):
    answers = {"plan:tests": [obj("no test runs the code"), APPROVE]}
    _, _, fc, _ = _run(repo, tmp_path, answers, size="2")
    plan = [a["key"] for a in fc.asked if a["key"].startswith("plan")]
    assert plan == ["plan:scope", "plan:tests", "plan:tests"]


def test_a_given_contract_is_not_reviewed_or_derived_again(repo, tmp_path):
    """--contract passes a contract a person already read: no plan gate, no derivation (it costs money)."""
    out, fb, fc, _ = _run(repo, tmp_path, {"plan:scope": [obj("never asked")]}, contract=CONTRACT)
    assert out.status == "done" and "derive" not in fb.calls
    assert not [a for a in fc.asked if a["key"].startswith("plan:")]


def test_a_contract_the_council_already_reviewed_skips_the_plan_gate(repo, tmp_path):
    given = {**CONTRACT, "criteria": [*CONTRACT["criteria"], {"id": "council-tests-a", "description": "d",
             "kind": "command", "run": "true", "blocking": True}]}  # fmt: skip
    out, _, fc, _ = _run(repo, tmp_path, {"plan:scope": [obj("never asked")]}, contract=given)
    assert out.status == "done" and [a["key"] for a in fc.asked] == ["change:scope", "change:security"]


# --------------------------------------------------------------------------- change gate


def test_change_objection_replans_and_the_next_attempt_fixes_it(repo, tmp_path):
    answers = {"change:scope": [obj("return value changed from 1 to 2; nobody asked for that", "app.py:2"), APPROVE]}
    out, fb, fc, store = _run(repo, tmp_path, answers, steps=(rename_and_drift, fix_drift))
    assert out.status == "done" and out.attempts == 2
    assert (repo / "app.py").read_text() == "def new_name():\n    return 1\n"
    replans = [e["message"] for e in store.events(out.run_id) if e["kind"] == "replan"]
    assert "council-scope" in replans[0]
    kinds = [n.kind for n in store.nodes(out.run_id)]
    assert kinds.count("council") == 3  # plan, change (objects), change (approves)


def test_same_change_objection_twice_stops_as_stuck(repo, tmp_path):
    answers = {"change:scope": [obj("return value changed")]}
    out, *_ = _run(repo, tmp_path, answers, steps=(rename_and_drift, rename_and_drift))
    assert out.status == "stuck" and out.attempts == 2
    assert [f.id for f in out.report.failures] == ["council-scope"]


def test_change_gate_check_that_fails_sends_the_worker_back(repo, tmp_path):
    readme = {"id": "readme", "description": "README shows new_name", "kind": "command",
              "run": "grep -qF 'new_name()' README.md", "blocking": True}  # fmt: skip
    answers = {"change:scope": [{**APPROVE, "add_checks": [readme]}, APPROVE]}
    out, fb, _, _ = _run(repo, tmp_path, answers, steps=(rename, update_readme))
    assert out.status == "done" and out.attempts == 2
    assert "council-scope-readme" in [c.id for c in out.contract.criteria]


def test_council_never_runs_on_failing_work(repo, tmp_path):
    out, fb, fc, _ = _run(repo, tmp_path, {}, steps=(), max_attempts=1)
    assert out.status == "failed" and [a["key"] for a in fc.asked] == ["plan:scope"]


def test_budget_gone_before_the_change_gate_skips_the_council_and_keeps_the_floor(repo, tmp_path):
    fb = FakeBackend(CONTRACT, steps=[rename], cost_per_call=0.5)
    # $0.15 is kept back for the security review, so the contract and the worker's one turn leave $0.05: under a call
    out, _, fc, store = _run(repo, tmp_path, {}, fb=fb, budget_usd=1.2, security_budget_usd=0.15)
    assert out.status == "done" and any("skipped the council's review of the change" in w for w in out.warnings)
    asked = [a["key"] for a in fc.asked]
    assert "change:scope" not in asked and "change:security" in asked  # the reserve paid for the security review
    council = next(e for e in out.effects if e.stage == "change_council")
    assert council.ran is False and "skipped" in council.how


def test_change_brief_shows_the_diff_and_the_report(repo, tmp_path):
    _, _, fc, _ = _run(repo, tmp_path, {})
    brief = next(a["brief"] for a in fc.asked if a["key"] == "change:scope")
    assert "+def new_name():" in brief and "[PASS] renamed" in brief and "correctness and scope" in brief


def test_plan_graph_shows_the_council(repo, tmp_path):
    out, _, _, store = _run(repo, tmp_path, {"change:scope": [obj("drift"), APPROVE]}, steps=(rename_and_drift, fix_drift))
    dot = store.to_dot(out.run_id)
    assert "Council reviews the change" in dot and "objects: scope" in dot


# --------------------------------------------------------------------------- real backend wiring, CLI


class _Capture(ClaudeBackend):
    def __init__(self, result):
        super().__init__(model="claude-main-model")
        self.result, self.opts = result, []

    def _run(self, prompt, options):  # no CLI, no network
        self.opts.append((prompt, options))
        return self.result, 0.03, "text"


def test_claude_council_wires_a_read_only_reviewer(repo, monkeypatch):
    monkeypatch.delenv("SARATHI_COUNCIL_MODEL", raising=False)
    b = _Capture({"structured": APPROVE, "error": None, "sid": "s"})
    answer, cost = ClaudeCouncil(b).council_review(LENSES["tests"], CHANGE, "brief", repo, 0.4)
    assert answer["verdict"] == "approve" and cost == 0.03
    _, o = b.opts[-1]
    assert o.model == "claude-main-model" and o.max_budget_usd == 0.4
    assert {"Write", "Edit", "Bash"} <= set(o.disallowed_tools) and o.allowed_tools == ["Read", "Grep", "Glob"]
    assert o.output_format == {"type": "json_schema", "schema": COUNCIL_SCHEMA}
    # seats get the same secret-file guard as the other read-only agents
    (matcher,) = o.hooks["PreToolUse"]
    assert matcher.matcher == "Read|Grep|Glob"
    out = anyio.run(matcher.hooks[0], {"tool_name": "Read", "tool_input": {"file_path": ".env"}}, None, None)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    monkeypatch.setenv("SARATHI_COUNCIL_MODEL", "claude-cheap-model")
    assert ClaudeCouncil(b).model == "claude-cheap-model"
    b.result = {"structured": None, "error": "error_max_turns", "sid": None}
    answer, _ = ClaudeCouncil(b).council_review(LENSES["scope"], PLAN, "brief", repo, None)
    assert answer["verdict"] == "error"


def test_cli_council_flag():
    ns = cli.argparse.Namespace(council="off", council_model=None)
    assert cli._council(ns, object()) is None
    ns = cli.argparse.Namespace(council="2", council_model="m")
    c = cli._council(ns, ClaudeBackend())
    assert c.size == "2" and c.backend.model == "m"
