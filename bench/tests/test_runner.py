"""The runner's bookkeeping, with Harbor replaced by a stub: caps, the ledger, resuming and the summary."""

import json
from pathlib import Path

import pytest
from sarathi_bench import runner

TASKS = """
[defaults]
total_cap_usd = 20

[[task]]
key = "A"
what = "first"
dataset = "x@1"
plain_cap_usd = 3
sarathi_cap_usd = 8

[[task]]
key = "B"
what = "second"
dataset = "x@1"
plain_cap_usd = 3
sarathi_cap_usd = 8
"""


def _trial(job_dir: Path, reward: float, cost: float | None, says_done: bool | None = None) -> None:
    t = job_dir / "t__1"
    t.mkdir(parents=True)
    agent = {"cost_usd": cost}
    (t / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": reward}}, "agent_result": agent}))
    if says_done is not None:
        (t / "agent").mkdir()
        step = {"arm": "sarathi", "says_done": says_done, "status": "done"}
        (t / "agent" / "host-step-1.json").write_text(json.dumps(step))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks.toml"
    tasks.write_text(TASKS)
    calls = []
    outcomes = {  # (key, arm) -> reward, cost, says_done
        ("A", "plain"): (1.0, 1.5, None),
        ("A", "sarathi"): (0.0, 6.0, True),
        ("B", "plain"): (0.0, None, None),
        ("B", "sarathi"): (1.0, 4.0, True),
    }

    def fake_run(cmd, env=None, **kw):
        job = cmd[cmd.index("--job-name") + 1]
        key, arm = job.split("-")[0], job.split("-")[1]
        calls.append((key, arm, cmd))
        reward, cost, said = outcomes[(key, arm)]
        _trial(Path(cmd[cmd.index("-o") + 1]) / job, reward, cost, said)

        class P:
            returncode = 0

        return P()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-be-dropped")
    return tasks, tmp_path / "out", calls


def test_total_cap_stops_before_a_run_that_could_pass_it(setup):
    tasks, out, calls = setup
    runner.main(["run", "--tasks", str(tasks), "--out", str(out), "--model", "anthropic/m", "--total-cap", "15"])
    # A/plain (cap 3, cost 1.5), A/sarathi (cap 8, cost 6): spent 7.5. B/plain: 7.5 + 3 <= 15 runs and has no
    # reported cost, so it is charged its cap: 10.5. B/sarathi: 10.5 + 8 > 15, so it never starts.
    assert [(k, a) for k, a, _ in calls] == [("A", "plain"), ("A", "sarathi"), ("B", "plain")]
    ledger = runner.load_ledger(out / "ledger.jsonl")
    assert [e["charged_usd"] for e in ledger] == [1.5, 6.0, 3.0]
    summary = (out / "summary.md").read_text()
    assert "Stopped before B/sarathi" in summary
    assert "Spent $10.50 of the $15 cap" in summary


def test_rerun_skips_runs_already_in_the_ledger(setup):
    tasks, out, calls = setup
    runner.main(["run", "--tasks", str(tasks), "--out", str(out), "--model", "anthropic/m", "--only", "A"])
    assert len(calls) == 2
    runner.main(["run", "--tasks", str(tasks), "--out", str(out), "--model", "anthropic/m"])
    assert [(k, a) for k, a, _ in calls[2:]] == [("B", "plain"), ("B", "sarathi")]


def test_verdict_against_hidden_tests_and_arm_commands(setup):
    tasks, out, calls = setup
    runner.main(["run", "--tasks", str(tasks), "--out", str(out), "--model", "anthropic/m", "--total-cap", "100"])
    summary = (out / "summary.md").read_text()
    assert "matched the hidden tests on 1 of 2 tasks" in summary
    assert "said done where the hidden tests failed on 1" in summary
    plain_cmd, sarathi_cmd = calls[0][2], calls[1][2]
    for cmd in (plain_cmd, sarathi_cmd):
        assert cmd[cmd.index("-a") + 1] == runner.HOST_AGENT
        assert cmd[cmd.index("-m") + 1] == "anthropic/m"
    assert "arm=plain" in plain_cmd and "budget_usd=3" in plain_cmd
    assert "arm=sarathi" in sarathi_cmd and "budget_usd=8" in sarathi_cmd
    assert "plant_bugs=true" not in sarathi_cmd  # the planted-bug test is off unless asked for
    deny = next(a for a in sarathi_cmd if a.startswith("deny_read="))
    assert str(out.resolve()) in deny  # the agents can't read the results, with the other arm's work


def test_harbor_sees_no_api_key(setup, monkeypatch):
    tasks, out, _ = setup
    seen = {}

    def capture(cmd, env=None, **kw):
        seen.update(env)
        raise SystemExit(0)

    monkeypatch.setattr(runner.subprocess, "run", capture)
    with pytest.raises(SystemExit):
        runner.main(["run", "--tasks", str(tasks), "--out", str(out), "--model", "anthropic/m"])
    assert "ANTHROPIC_API_KEY" not in seen
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen or seen["CLAUDE_CODE_OAUTH_TOKEN"] == "test-token"


def test_finished_runs_folder_is_removed(setup, tmp_path):
    tasks, out, _ = setup
    work = tmp_path / "work"
    leftover = work / "t__1-plain"
    leftover.mkdir(parents=True)
    runner.main(["run", "--tasks", str(tasks), "--out", str(out), "--model", "anthropic/m", "--only", "A",
                 "--arms", "plain", "--work-root", str(work)])  # fmt: skip
    assert not leftover.exists()


def test_model_is_required_for_real_runs(setup):
    tasks, out, _ = setup
    with pytest.raises(SystemExit):
        runner.main(["run", "--tasks", str(tasks), "--out", str(out)])


def test_pilot_list_fits_its_cap():
    tl = runner.load_tasks(runner.DEFAULT_TASKS)
    assert [t.key for t in tl.tasks] == ["SBP-7", "SBP-1", "SBP-10", "FB-1", "FB-5", "S-2"]
    worst = sum(t.caps["plain"] + t.caps["sarathi"] for t in tl.tasks)
    assert worst <= tl.total_cap == 100


def test_multi_step_task_splits_its_cap_per_step(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks.toml"
    tasks.write_text('[[task]]\nkey = "S"\ndataset = "x@1"\nsteps = 5\nplain_cap_usd = 10\nsarathi_cap_usd = 25\n')
    calls = []

    def fake_run(cmd, env=None, **kw):
        calls.append(cmd)
        job = cmd[cmd.index("--job-name") + 1]
        _trial(Path(cmd[cmd.index("-o") + 1]) / job, 0.0, 1.0)

        class P:
            returncode = 0

        return P()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    runner.main(["run", "--tasks", str(tasks), "--out", str(tmp_path / "o"), "--model", "anthropic/m"])
    assert "budget_usd=2" in calls[0]
    assert "budget_usd=5" in calls[1]
