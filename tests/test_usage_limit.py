"""A usage or rate limit stops a run cleanly (bug 3 of the Dec 13 gitsplit runs).

On Dec 13 a gitsplit run's verification hit the 5-hour usage limit and the run crashed with a
traceback, marked failed, with no word on how to go on. A limit is not a defect of the run: it
should stop as `stopped`, say the limit is why, keep the approved contract where a rerun can use it,
and write its scorecard. No model is called here."""

import json

import pytest
from demo import FAKE_CONTRACT, step_partial

from sarathi import backends
from sarathi.backends import ClaudeBackend, FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.contract import GoalContract
from sarathi.store import Store

LIMIT = "Claude AI usage limit reached|1765625400"


def _limited(repo, _turn):
    raise backends.UsageLimitError(LIMIT)


def test_a_usage_limit_mid_run_stops_it_cleanly(sample_repo, tmp_path):
    store = Store(tmp_path / "s.db")
    cmd = Commander(FakeBackend(FAKE_CONTRACT, steps=[_limited]), store, RunConfig(deliver=False), approve=lambda c: True)
    out = cmd.run("x", sample_repo)  # no traceback: the run returns
    run = store.run(out.run_id)
    assert out.status == run["status"] == "stopped"
    assert "usage limit" in run["stop_reason"] and "usage limit" in out.warnings[0]
    assert "running" not in {n.status for n in store.nodes(out.run_id)}
    saved = tmp_path / "runs" / out.run_id / "contract.json"  # the approved contract, for a rerun with --contract
    assert json.loads(saved.read_text())["goal"] == FAKE_CONTRACT["goal"]
    assert f"--contract {saved}" in run["stop_reason"]
    assert out.scorecard and out.scorecard["status"] == "stopped"


def test_a_usage_limit_in_a_stage_that_may_fail_is_not_swallowed(sample_repo, tmp_path):
    """Optional calls (the loop planner, reviewer seats) run inside `except Exception` blocks that let a
    broken one go and carry on. A limit must still stop the run: every later call would hit it too."""

    class LimitedCouncil(FakeBackend):
        def plan_loop(self, *a, **k):
            raise backends.UsageLimitError(LIMIT)

    store = Store(tmp_path / "s.db")
    fb = LimitedCouncil(FAKE_CONTRACT, steps=[step_partial])
    out = Commander(fb, store, RunConfig(deliver=False), approve=lambda c: True).run("x", sample_repo)
    assert out.status == "stopped" and "usage limit" in store.run(out.run_id)["stop_reason"]


def test_other_crashes_still_raise(sample_repo, tmp_path):
    def boom(repo, _turn):
        raise ValueError("boom")

    store = Store(tmp_path / "s.db")
    with pytest.raises(ValueError):
        Commander(FakeBackend(FAKE_CONTRACT, steps=[boom]), store, RunConfig(deliver=False), approve=lambda c: True).run(
            "x", sample_repo
        )


@pytest.mark.parametrize(
    "text",
    [
        "Claude AI usage limit reached|1765625400",
        "You've hit your limit · resets 11:40am",
        "5-hour limit reached ∙ resets 3pm",
        "API Error: 429 rate_limit_error",
        "Credit balance is too low",
    ],
)
def test_limit_texts_are_recognised(text):
    assert backends.limit_hit(text)


@pytest.mark.parametrize("text", ["API Error: overloaded", "error_max_budget_usd", "contract derivation failed", ""])
def test_other_errors_are_not_limits(text):
    assert not backends.limit_hit(text)


class _Sdk:
    """Stands in for `claude_agent_sdk.query`: a failed result, then the CLI exits with an error."""

    def __init__(self, errors):
        self.errors = errors

    def __call__(self, prompt, options=None, **kw):
        from claude_agent_sdk import ResultError, ResultMessage

        errors = self.errors

        async def stream():
            yield ResultMessage(
                subtype="error_during_execution",
                duration_ms=1,
                duration_api_ms=1,
                is_error=True,
                num_turns=1,
                session_id="s1",
                total_cost_usd=0.02,
                errors=errors,
            )
            data = {"subtype": "error_during_execution", "errors": errors, "total_cost_usd": 0.02, "session_id": "s1"}
            raise ResultError("Claude Code returned an error result", data=data, exit_code=1)

        return stream()


def test_the_real_backend_turns_a_limit_into_a_usage_limit_error(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_agent_sdk.query", _Sdk([LIMIT]))
    with pytest.raises(backends.UsageLimitError) as err:
        ClaudeBackend().review("q", tmp_path, GoalContract.from_dict(FAKE_CONTRACT), budget_usd=1.0)
    assert err.value.cost_usd == pytest.approx(0.02)  # what the call spent before the limit still counts


# --------------------------------------------------------------------------- a rerun continues the stopped run


def _stop_then_resume(repo, store, tmp_path):
    """A run stopped by a usage limit, then the rerun with the contract it saved (the gitsplit v2 runs on Dec 14:
    20261214-104013-57a22a stopped, 20261214-114509-255fc4 continued it and got a new run id)."""
    import argparse

    from demo import step_right

    from sarathi import cli

    first = Commander(FakeBackend(FAKE_CONTRACT, steps=[_limited]), store, RunConfig(deliver=False), approve=lambda c: True)
    a = first.run("x", repo)
    saved = tmp_path / "runs" / a.run_id / "contract.json"
    args = argparse.Namespace(contract=str(saved), resumes=None)
    assert cli._resumes(args, store) == a.run_id  # found from the saved contract's folder
    again = Commander(
        FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right]), store, RunConfig(deliver=False), approve=lambda c: True
    )
    b = again.run("x", repo, contract=json.loads(saved.read_text()), resumes=cli._resumes(args, store))
    return a, b


def test_a_resumed_run_is_linked_to_the_run_it_continues(sample_repo, tmp_path):
    store = Store(tmp_path / "s.db")
    a, b = _stop_then_resume(sample_repo, store, tmp_path)
    assert b.status == "done" and store.run(b.run_id)["resumed_from"] == a.run_id
    assert store.run(a.run_id)["resumed_from"] is None
    whole = [r["id"] for r in store.build(b.run_id)]
    assert whole == [a.run_id, b.run_id] == [r["id"] for r in store.build(a.run_id)]  # same build from either end
    assert any(e["message"] == f"resumes run {a.run_id}" for e in store.events(b.run_id))
    assert "the new run is recorded as continuing this one" in store.run(a.run_id)["stop_reason"]


def test_show_adds_up_the_whole_build(sample_repo, tmp_path, capsys):
    from sarathi import cli

    store = Store(tmp_path / "s.db")
    a, b = _stop_then_resume(sample_repo, store, tmp_path)
    capsys.readouterr()
    total = store.run(a.run_id)["cost_usd"] + store.run(b.run_id)["cost_usd"]
    assert cli.main(["--db", str(tmp_path / "s.db"), "show", a.run_id]) == 0
    shown = capsys.readouterr().out
    assert f"build: 2 runs, ${total:.4f} in all" in shown
    assert f"{a.run_id}  stopped" in shown and f"{b.run_id}  done" in shown and "<- this run" in shown
    assert cli.main(["--db", str(tmp_path / "s.db"), "show"]) == 0
    assert f"(continues {a.run_id})" in capsys.readouterr().out


def test_a_build_follows_a_chain_and_stands_alone_otherwise(tmp_path):
    store = Store(tmp_path / "s.db")
    a = store.create_run("x", "/r", 10.0)
    b = store.create_run("x", "/r", 10.0)
    c = store.create_run("x", "/r", 10.0)
    lone = store.create_run("y", "/r", 10.0)
    store.set_run(b, resumed_from=a)
    store.set_run(c, resumed_from=b)
    assert [r["id"] for r in store.build(c)] == [a, b, c] == [r["id"] for r in store.build(a)]
    assert [r["id"] for r in store.build(lone)] == [lone]
    store.set_run(a, resumed_from=c)  # a loop must not hang
    assert {r["id"] for r in store.build(b)} == {a, b, c}


def test_only_a_stopped_runs_own_contract_file_links_a_rerun(tmp_path):
    import argparse

    from sarathi import cli

    store = Store(tmp_path / "s.db")
    rid = store.create_run("x", "/r", 10.0)
    ns = lambda path, resumes=None: argparse.Namespace(contract=str(path), resumes=resumes)  # noqa: E731
    assert cli._resumes(ns(tmp_path / "runs" / rid / "contract.json"), store) == rid
    assert cli._resumes(ns(tmp_path / "contract.json"), store) is None  # `sarathi contract --out` somewhere else
    assert cli._resumes(ns(tmp_path / "runs" / "20990101-000000-abcdef" / "contract.json"), store) is None  # unknown
    assert cli._resumes(ns(tmp_path / "jobs" / rid / "contract.json"), store) is None  # a job's offered contract
    assert cli._resumes(ns(tmp_path / "x.json", resumes=rid), store) == rid  # --resumes says so outright


def test_resuming_an_unknown_run_warns_and_runs_unlinked(sample_repo, tmp_path):
    from demo import step_right

    store = Store(tmp_path / "s.db")
    cmd = Commander(
        FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right]), store, RunConfig(deliver=False), approve=lambda c: True
    )
    out = cmd.run("x", sample_repo, contract=FAKE_CONTRACT, resumes="20990101-000000-abcdef")
    assert out.status == "done" and store.run(out.run_id)["resumed_from"] is None
    assert any("not in this state file" in w for w in out.warnings)


def test_resumes_needs_the_contract(tmp_path, capsys):
    from sarathi import cli

    assert cli.main(["--db", str(tmp_path / "s.db"), "run", "x", "--resumes", "20261214-104013-57a22a"]) == 2
    assert "--contract" in capsys.readouterr().err
