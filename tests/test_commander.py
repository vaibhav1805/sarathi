import subprocess

from demo import FAKE_CONTRACT, step_partial, step_right

from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store


def _run(repo, tmp_path, backend, **cfg):
    store = Store(tmp_path / "state.db")
    cfg.setdefault("budget_usd", 1.0)
    out = Commander(backend, store, RunConfig(**cfg)).run("slugs break for accented titles", repo)
    return out, store


def _git(repo, *a):
    return subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True).stdout


def test_stop_hook_path_delivers_on_branch(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right])
    out, store = _run(sample_repo, tmp_path, fb)
    assert out.status == "done" and out.attempts == 1
    assert out.report.passed and not out.warnings
    assert [e["message"].split(":")[0] for e in store.events(out.run_id) if e["kind"] == "stop-check"] == [
        "worker sent back",
        "checks pass, worker may stop",
    ]
    assert out.delivery.branch == f"sarathi/{out.run_id}"
    files = _git(sample_repo, "show", "--name-only", "--format=", "HEAD").split()
    assert sorted(files) == ["tests/test_unicode.py", "textkit/slug.py"]  # no caches committed
    assert "Sarathi-Run:" in _git(sample_repo, "log", "-1", "--format=%B")
    assert _git(sample_repo, "branch", "--show-current").strip() == out.delivery.branch


def test_replan_path(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right])
    out, store = _run(sample_repo, tmp_path, fb, stop_blocks=0)
    assert out.status == "done" and out.attempts == 2
    kinds = [n.kind for n in store.nodes(out.run_id)]
    assert kinds == [
        "context",
        "loop",  # the planner picks the stages (explore too, but nothing is set up beyond this repo)
        "contract",
        "verify",
        "implement",
        "verify",
        "loop",  # the attempt failed: the design stage is added before trying again
        "design",
        "replan",
        "implement",
        "verify",
        "security",  # the floor: every code change gets a security review
        "deliver",
        "loop",  # which stages changed the outcome
        "retro",  # learning mode: the retro reads the record (no model)
    ]
    assert store.edges(out.run_id)  # graph is connected
    assert fb.calls.count("work") == 2


def test_gives_up_after_max_attempts(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial])
    out, store = _run(sample_repo, tmp_path, fb, stop_blocks=0, max_attempts=2)
    assert out.status == "failed" and out.attempts == 2
    assert {f.id for f in out.report.failures} == {"accents-fixed", "full-suite"}
    assert out.delivery is None
    assert _git(sample_repo, "branch", "--show-current").strip() == "main"


def test_budget_cap_stops_the_run(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial], cost_per_call=0.3)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.5, stop_blocks=5, max_attempts=5)
    assert out.status == "over_budget"
    # the cap is checked after each model turn, like the SDK's max_budget_usd, so one turn can overshoot
    assert out.cost_usd <= 0.5 + 0.3 + 1e-9
    assert out.attempts == 1


def test_invalid_contract_fails_cleanly(sample_repo, tmp_path):
    bad = {"goal": "g", "criteria": [{"id": "r", "kind": "review", "question": "?", "blocking": True}]}
    out, store = _run(sample_repo, tmp_path, FakeBackend(bad))
    assert out.status == "failed" and "deterministic" in out.warnings[0]


def test_rejected_contract_cancels(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_right])
    store = Store(tmp_path / "s.db")
    out = Commander(fb, store, RunConfig(), approve=lambda c: False).run("x", sample_repo)
    assert out.status == "cancelled" and fb.calls == ["derive"]


def test_contract_only_run_ends_as_contract_not_cancelled(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_right])
    store = Store(tmp_path / "s.db")
    out = Commander(fb, store, RunConfig(), stop_at_contract=True).run("x", sample_repo)
    assert out.status == "contract" and out.contract is not None and fb.calls == ["derive"]
    assert store.run(out.run_id)["status"] == "contract"


def test_baseline_warning_when_contract_tests_nothing(sample_repo, tmp_path):
    weak = {"goal": "g", "criteria": [{"id": "t", "kind": "command", "run": "true", "blocking": True}]}
    out, _ = _run(sample_repo, tmp_path, FakeBackend(weak), deliver=False)
    assert out.status == "done" and "already passes" in out.warnings[0]


def test_no_deliver_leaves_tree_uncommitted(sample_repo, tmp_path):
    out, _ = _run(sample_repo, tmp_path, FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right]), deliver=False)
    assert out.status == "done" and out.delivery is None
    assert "textkit/slug.py" in _git(sample_repo, "status", "--porcelain")


def test_state_inside_repo_is_never_committed(sample_repo):
    store = Store(sample_repo / ".sarathi" / "sarathi.db")  # state kept inside the repo
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right])
    out = Commander(fb, store, RunConfig()).run("x", sample_repo)
    assert out.status == "done"
    files = _git(sample_repo, "show", "--name-only", "--format=", "HEAD").split()
    assert sorted(files) == ["tests/test_unicode.py", "textkit/slug.py"]
    assert any("state file is inside the repo" in w for w in out.warnings)


def test_state_outside_repo_gives_no_warning(sample_repo, tmp_path):
    out, _ = _run(sample_repo, tmp_path, FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right]), deliver=False)
    assert not any("state file" in w for w in out.warnings)


def test_malformed_contract_gets_one_more_try(sample_repo, tmp_path):
    bad = {"goal": "g", "criteria": [{"id": "r", "kind": "review", "question": "?", "blocking": True}]}
    fb = FakeBackend(bad, revisions=[FAKE_CONTRACT], steps=[step_partial, step_right])
    out, _ = _run(sample_repo, tmp_path, fb, deliver=False)
    assert out.status == "done", out.warnings
    assert fb.calls.count("derive") == 2
    assert "rejected" in fb.feedback[1] and "deterministic" in fb.feedback[1]


IMPOSSIBLE = {"id": "never", "description": "d", "kind": "command", "run": "grep -qE 'a$b' README.md", "blocking": True}


def test_check_that_can_never_pass_is_sent_back(sample_repo, tmp_path):
    bad = {**FAKE_CONTRACT, "criteria": [*FAKE_CONTRACT["criteria"], IMPOSSIBLE]}
    fb = FakeBackend(bad, revisions=[FAKE_CONTRACT], steps=[step_partial, step_right])
    out, _ = _run(sample_repo, tmp_path, fb, deliver=False)
    assert out.status == "done", out.warnings
    assert fb.calls.count("derive") == 2
    assert "can never pass" in fb.feedback[1] and "never:" in fb.feedback[1]


def test_given_contract_with_impossible_check_fails_before_work(sample_repo, tmp_path):
    store = Store(tmp_path / "state.db")
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_right])
    given = {**FAKE_CONTRACT, "criteria": [*FAKE_CONTRACT["criteria"], IMPOSSIBLE]}
    out = Commander(fb, store, RunConfig(budget_usd=1.0)).run("slugs", sample_repo, contract=given)
    assert out.status == "failed" and "can never pass" in out.warnings[0]
    assert "work" not in fb.calls


def test_same_failures_twice_stops_early(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial])
    out, store = _run(sample_repo, tmp_path, fb, stop_blocks=0, max_attempts=4)
    assert out.status == "stuck" and out.attempts == 2
    assert fb.calls.count("work") == 2
    assert "same checks failed on two attempts" in out.warnings[-1]


def test_repeat_stop_can_be_turned_off(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial])
    out, _ = _run(sample_repo, tmp_path, fb, stop_blocks=0, max_attempts=3, stop_on_repeat=False)
    assert out.status == "failed" and out.attempts == 3
