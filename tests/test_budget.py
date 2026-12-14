"""The run's budget (issues #38 and #40): one shared pool with a reserve for the security review and
delivery, a $200 default, `--no-budget`, stage flags as hard caps, the stall guard, a minimum for any
model call, and spend that all sits on a plan-graph node. No model is called."""

import copy

import pytest
from demo import FAKE_CONTRACT, step_partial, step_right

from sarathi import backends, cli
from sarathi.backends import NOT_PAID, ClaudeBackend, FakeBackend
from sarathi.commander import DEFAULT_BUDGET_USD, MIN_CALL_USD, Commander, RunConfig
from sarathi.contract import GoalContract
from sarathi.store import Store


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "home"))  # never the real one


def _run(repo, tmp_path, backend, council=None, **cfg):
    store = Store(tmp_path / "state.db")
    cfg.setdefault("explore", False)
    kw = {"council": council} if council else {}
    out = Commander(backend, store, RunConfig(**cfg), **kw).run("slugs break for accented titles", repo)
    return out, store


def step_all(repo, turn):
    """The whole fix in one worker turn."""
    step_partial(repo, turn)
    step_right(repo, turn)


def nothing(repo, turn):
    """A worker turn that changes nothing."""


def _node(store, out, kind):
    return next(n for n in store.nodes(out.run_id) if n.kind == kind)


class Recording(FakeBackend):
    """Notes the cap each stage call and each worker session was given."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.caps: dict[str, list[float | None]] = {}

    def stage_agent(self, stage, ask, ctx, budget_usd, web=False):
        self.caps.setdefault(stage, []).append(budget_usd)
        return super().stage_agent(stage, ask, ctx, budget_usd, web)

    def work(self, brief, repo, hooks, budget_usd):
        self.caps.setdefault("work", []).append(budget_usd)
        return super().work(brief, repo, hooks, budget_usd)


def _with_blocking_review():
    contract = copy.deepcopy(FAKE_CONTRACT)
    next(c for c in contract["criteria"] if c["kind"] == "review")["blocking"] = True
    return contract


# --------------------------------------------------------------------------- one pool, one reserve, $200 default


def test_with_no_budget_flag_a_run_gets_a_200_dollar_pool_and_a_10_dollar_reserve(sample_repo, tmp_path):
    assert RunConfig().budget_usd == DEFAULT_BUDGET_USD == 200.0
    out, store = _run(sample_repo, tmp_path, FakeBackend(FAKE_CONTRACT, steps=[step_all]))
    run = store.run(out.run_id)
    assert out.status == "done"
    assert run["budget_usd"] == 200.0 and run["reserve_usd"] == pytest.approx(10.0)
    assert out.scorecard["cost"]["cap_usd"] == 200.0


def test_a_stage_without_a_flag_spends_from_the_shared_pool(sample_repo, tmp_path):
    # $0.50 for design: far more than the old 6% share of $1.00, and fine from the pool
    fb = Recording(FAKE_CONTRACT, steps=[step_all], stage_cost=0.5)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, design="always")
    assert out.status == "done", out.warnings
    design = _node(store, out, "design")
    assert design.status == "done" and design.cost_usd == pytest.approx(0.5)
    budget = design.detail["budget"]
    assert budget["set_by"] == "pool" and "share" not in budget and "borrowed" not in budget
    assert 0.5 <= fb.caps["design"][0] <= 1.0 - 0.05  # what is left of the pool, never the reserve


def test_a_stage_flag_is_a_hard_cap(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], stage_cost=0.15)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, design="always", design_budget_usd=0.12)
    design = _node(store, out, "design")
    assert design.status == "failed" and design.detail["budget"]["set_by"] == "flag"
    assert design.detail["budget"]["cap"] == pytest.approx(0.12) and design.cost_usd == pytest.approx(0.12)
    assert any("design stage gave no answer" in w for w in out.warnings)
    assert out.status == "done"  # design is optional: the floor still held and the change was delivered


def test_no_stage_ever_spends_the_reserve(sample_repo, tmp_path):
    fb = Recording(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.001)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=4.0, design="always", design_budget_usd=50.0)
    assert store.run(out.run_id)["reserve_usd"] == pytest.approx(0.2)  # 5% of $4
    assert fb.caps["design"][0] <= 4.0 - 0.2 and fb.caps["work"][0] <= 4.0 - 0.2


def test_a_stage_with_less_than_one_model_call_left_is_skipped_not_called(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all])
    out, store = _run(sample_repo, tmp_path, fb, design="always", design_budget_usd=0.05)
    design = _node(store, out, "design")
    assert design.status == "skipped"
    assert not any(stage == "design" for stage, _ in fb.stage_asked)
    assert any(f"under the ${MIN_CALL_USD:.2f} a model call needs" in w for w in out.warnings)
    assert out.status == "done"


# --------------------------------------------------------------------------- the buffer


def test_a_passing_change_near_the_cap_is_reviewed_and_delivered_within_the_buffer(sample_repo, tmp_path):
    # $0.30 a call against a $1.00 cap: contract, a worker turn, the review check and security come to $1.20
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.3)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, budget_buffer_usd=0.5)
    run = store.run(out.run_id)
    assert out.status == "done" and out.report.passed and out.attempts == 1, run["stop_reason"]
    assert "seat:change:security" in fb.calls and _node(store, out, "security").status == "done"
    assert out.delivery is not None and out.delivery.branch == f"sarathi/{out.run_id}"
    assert 1.0 < run["cost_usd"] <= 1.0 + 0.5 + 1e-9  # past the cap, inside the buffer
    assert any("budget buffer" in w for w in out.warnings)
    assert run["buffer_usd"] == pytest.approx(0.5) and run["stop_reason"] is None
    assert out.scorecard["cost"]["buffer_used_usd"] == pytest.approx(run["cost_usd"] - 1.0)


def test_the_buffer_never_starts_a_new_attempt(sample_repo, tmp_path):
    # the first attempt fails its checks; the buffer is not for trying again
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], cost_per_call=0.1)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.3, budget_buffer_usd=5.0, stop_blocks=0, design="off")
    assert out.status == "over_budget" and out.attempts == 1 and fb.calls.count("work") == 1
    assert "before attempt 2" in store.run(out.run_id)["stop_reason"]


# --------------------------------------------------------------------------- stopping for money, with a reason


def test_no_attempt_starts_that_the_pool_cannot_pay_for(sample_repo, tmp_path):
    # contract and attempt 1 (a worker turn and the review check) cost $0.30 and fail; $0.13 is left
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], cost_per_call=0.1)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.55, stop_blocks=0, design="off")
    run = store.run(out.run_id)
    assert out.status == "over_budget" and run["status"] == "over_budget"
    assert out.attempts == 1 and fb.calls.count("work") == 1 and out.delivery is None
    reason = run["stop_reason"]
    assert reason.startswith("stopped before attempt 2:") and "of the $0.55 cap" in reason
    assert "kept for the security review" in reason and "attempt 1 cost $0.20" in reason
    assert reason in out.warnings
    assert any(e["kind"] == "warning" and e["message"] == reason for e in store.events(out.run_id))


def test_with_enough_budget_the_same_run_tries_again_and_delivers(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], cost_per_call=0.1)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, stop_blocks=0, design="off")
    assert out.status == "done" and out.attempts == 2 and store.run(out.run_id)["stop_reason"] is None


def test_a_worker_that_runs_out_mid_attempt_stores_the_reason(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial], cost_per_call=0.3)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.5, stop_blocks=5, max_attempts=5)
    assert out.status == "over_budget" and out.delivery is None
    assert "ran out of budget during attempt 1" in store.run(out.run_id)["stop_reason"]


# --------------------------------------------------------------------------- #40: a near-zero cap never crashes


def test_a_review_check_with_less_than_one_call_left_is_not_run():
    from sarathi.commander import _BackendReviewer

    fb = FakeBackend(FAKE_CONTRACT)
    costs = []
    for left in (0.0, 0.025, MIN_CALL_USD - 0.001):  # $0.025 is the cap that crashed the issue-25 run
        ok, why = _BackendReviewer(fb, costs.append, lambda left=left: left).review("Is it nice?", ".", FAKE_CONTRACT)
        assert not ok and why.startswith(NOT_PAID) and f"${left:.2f} was left" in why
    assert "review" not in fb.calls and costs == []

    ok, _ = _BackendReviewer(fb, costs.append, lambda: 0.2).review("Is it nice?", ".", FAKE_CONTRACT)
    assert ok and fb.review_budgets == [0.2] and costs == [fb.cost_per_call]


def test_a_blocking_review_check_the_pool_cannot_pay_for_stops_the_run_cleanly(sample_repo, tmp_path):
    # contract and worker leave $0.15 of the pool, under the $0.20 the review needs: it is cut off at its cap
    fb = FakeBackend(_with_blocking_review(), steps=[step_all], cost_per_call=0.2)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.55, design="off", security="off")
    run = store.run(out.run_id)
    assert out.status == "over_budget" and run["status"] == "over_budget" and out.delivery is None, run
    assert out.attempts == 1 and fb.calls.count("work") == 1  # no second attempt for a check money blocks
    assert "could not pay for 1 review check(s) (readable)" in run["stop_reason"]
    assert "Raise --budget" in run["stop_reason"]
    assert [f.detail.startswith(NOT_PAID) for f in out.report.failures] == [True]


def test_a_blocking_review_check_under_the_minimum_is_not_run_and_stops_the_run(sample_repo, tmp_path):
    # contract and worker leave $0.05, under the $0.10 a call needs
    fb = FakeBackend(_with_blocking_review(), steps=[step_all], cost_per_call=0.2)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.45, design="off", security="off")
    assert out.status == "over_budget" and "review" not in fb.calls
    assert "could not pay for 1 review check(s)" in store.run(out.run_id)["stop_reason"]


def test_after_the_change_council_only_its_new_checks_run_and_security_still_gets_the_reserve(sample_repo, tmp_path):
    # the issue-25 crash: the change council added a check, and the re-check ran every review check again on a
    # few cents. Now only the new check runs, under the minimum it is not run, and security still has the reserve.
    from sarathi.council import Council, FakeCouncil

    added = {"id": "notes", "description": "d", "kind": "review", "question": "Is it documented?", "blocking": True}
    seats = FakeCouncil(
        answers={"change:scope": [{"verdict": "approve", "reason": "fine", "findings": [], "add_checks": [added]}]}
    )
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.2)
    cfg = {"budget_usd": 1.2, "design": "off", "security": "always", "security_budget_usd": 0.3}
    out, store = _run(sample_repo, tmp_path, fb, council=Council(seats, size="2"), **cfg)
    run = store.run(out.run_id)
    assert out.status == "done" and out.delivery is not None, (out.warnings, run["stop_reason"])
    # the contract's review check once, then only the council's new check: not every review check again
    assert fb.calls.count("review") == 2
    assert _node(store, out, "security").status == "done"


class _Sdk:
    """Stands in for `claude_agent_sdk.query`: yields a failed result, then raises as the CLI exits."""

    def __init__(self, subtype, errors, cost=0.03):
        self.subtype, self.errors, self.cost = subtype, errors, cost

    def __call__(self, prompt, options=None, **kw):
        from claude_agent_sdk import ResultError, ResultMessage

        sdk = self

        async def stream():
            yield ResultMessage(
                subtype=sdk.subtype,
                duration_ms=1,
                duration_api_ms=1,
                is_error=True,
                num_turns=1,
                session_id="s1",
                total_cost_usd=sdk.cost,
                errors=sdk.errors,
            )
            data = {"subtype": sdk.subtype, "errors": sdk.errors, "total_cost_usd": sdk.cost, "session_id": "s1"}
            raise ResultError("Claude Code returned an error result", data=data, exit_code=1)

        return stream()


def test_the_real_backend_turns_the_sdks_budget_error_into_an_answer(monkeypatch, tmp_path):
    monkeypatch.setattr("claude_agent_sdk.query", _Sdk("error_max_budget_usd", ["Reached maximum budget ($0.025)"]))
    ok, why, cost = ClaudeBackend().review("Is it nice?", tmp_path, GoalContract.from_dict(FAKE_CONTRACT), budget_usd=0.025)
    assert not ok and why.startswith(NOT_PAID) and cost == pytest.approx(0.03)


def test_the_real_backend_still_raises_other_sdk_errors(monkeypatch, tmp_path):
    from claude_agent_sdk import ResultError

    monkeypatch.setattr("claude_agent_sdk.query", _Sdk("error_during_execution", ["API Error: overloaded"]))
    with pytest.raises(ResultError):
        ClaudeBackend().review("q", tmp_path, GoalContract.from_dict(FAKE_CONTRACT), budget_usd=1.0)


def test_budget_errors_are_recognised_by_subtype_or_text():
    assert backends.budget_hit("error_max_budget_usd", [])
    assert backends.budget_hit("error_during_execution", ["Reached maximum budget ($0.02)"])
    assert not backends.budget_hit("error_during_execution", ["API Error: overloaded"])


# --------------------------------------------------------------------------- --no-budget and the stall guard


def test_no_budget_runs_without_any_cap_and_still_records_spend(sample_repo, tmp_path):
    fb = Recording(FAKE_CONTRACT, steps=[step_all], stage_cost=3.0)  # a stage far beyond any old share
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=None, design="always")
    run = store.run(out.run_id)
    assert out.status == "done" and out.delivery is not None, out.warnings
    assert fb.caps["design"] == [None] and fb.caps["work"] == [None] and fb.review_budgets == [None]
    assert run["budget_usd"] is None and not run["reserve_usd"] and run["stop_reason"] is None
    assert any("no budget cap (--no-budget)" in e["message"] for e in store.events(out.run_id))
    cost = out.scorecard["cost"]
    assert cost["cap_usd"] is None and cost["total_usd"] == pytest.approx(run["cost_usd"])
    assert run["cost_usd"] > 3.0 and cost["unattributed_usd"] == pytest.approx(0.0, abs=1e-9)


def test_with_no_budget_a_stage_flag_is_still_a_hard_cap(sample_repo, tmp_path):
    fb = Recording(FAKE_CONTRACT, steps=[step_all])
    _run(sample_repo, tmp_path, fb, budget_usd=None, design="always", design_budget_usd=0.4)
    assert fb.caps["design"] == [0.4]


def test_the_stall_guard_stops_attempts_that_make_no_progress_even_with_no_budget(sample_repo, tmp_path):
    # the same-checks-twice stop is off, so only the stall guard can stop this run before attempt 6
    fb = FakeBackend(FAKE_CONTRACT, steps=[nothing] * 8)
    cfg = {"max_attempts": 6, "stop_on_repeat": False, "refine": False, "design": "off", "stop_blocks": 0}
    out, _ = _run(sample_repo, tmp_path, fb, budget_usd=None, **cfg)
    assert out.status == "stuck" and out.attempts == 3 and fb.calls.count("work") == 3
    assert any("2 attempts in a row made no progress" in w for w in out.warnings)


def test_the_stall_guard_lets_an_improving_run_go_on(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[nothing, step_partial, step_right])
    cfg = {"max_attempts": 5, "stop_on_repeat": False, "refine": False, "design": "off", "stop_blocks": 0}
    out, _ = _run(sample_repo, tmp_path, fb, budget_usd=None, **cfg)
    assert out.status == "done" and out.attempts == 3


# --------------------------------------------------------------------------- every dollar sits on a node


def _node_sum(store, out):
    return sum(n.cost_usd for n in store.nodes(out.run_id))


def test_per_stage_spend_sums_to_the_runs_cost(sample_repo, tmp_path):
    # planner, design after a failed attempt, a review check, two attempts and the security review
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], loop_answer={"kind": "change", "stages": []})
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, stop_blocks=0)
    run = store.run(out.run_id)
    assert out.status == "done" and "review" in fb.calls and out.cost_usd == run["cost_usd"] > 0
    assert _node_sum(store, out) == pytest.approx(run["cost_usd"], abs=1e-9)
    by_stage = out.scorecard["cost"]["by_stage"]
    assert sum(by_stage.values()) == pytest.approx(run["cost_usd"], abs=1e-9)
    assert out.scorecard["cost"]["unattributed_usd"] == pytest.approx(0.0, abs=1e-9)
    assert by_stage["verify"] == pytest.approx(fb.calls.count("review") * 0.01)  # review checks are paid by verify


def test_spend_sums_on_a_run_that_money_stopped(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], cost_per_call=0.1)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.5, stop_blocks=0)
    assert out.status == "over_budget"
    assert _node_sum(store, out) == pytest.approx(store.run(out.run_id)["cost_usd"], abs=1e-9)


# --------------------------------------------------------------------------- command line


def _cfg(monkeypatch, *flags):
    seen = {}

    class Stop(Exception):
        pass

    def grab(backend, store, cfg, **kw):
        seen["cfg"] = cfg
        raise Stop

    monkeypatch.setattr("sarathi.commander.Commander", grab)
    monkeypatch.setattr(cli, "_workspace_crossdep", lambda args: None)
    with pytest.raises(Stop):
        cli.main(["--db", ":memory:", "run", "x", "--yes", *flags])
    return seen["cfg"]


def test_budget_flags_reach_the_run_config(monkeypatch):
    cfg = _cfg(monkeypatch, "--budget", "3", "--budget-buffer", "1.5")
    assert cfg.budget_usd == 3.0 and cfg.budget_buffer_usd == 1.5
    assert cfg.explore_budget_usd is None and cfg.design_budget_usd is None and cfg.security_budget_usd is None
    assert _cfg(monkeypatch).budget_usd == 200.0  # no flag: the default pool
    assert _cfg(monkeypatch, "--no-budget").budget_usd is None
    assert _cfg(monkeypatch, "--no-budget", "--design-budget", "2").design_budget_usd == 2.0


def test_budget_and_no_budget_together_is_an_error(capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["--db", ":memory:", "run", "x", "--budget", "5", "--no-budget"])
    assert stop.value.code == 2 and "not allowed with argument" in capsys.readouterr().err


# --------------------------------------------------------------------------- gaps left by PR 34, kept


def test_council_on_a_passing_change_with_only_the_reserve_left_is_still_reviewed_and_delivered(sample_repo, tmp_path):
    # the change council is optional work: when the money for it is gone, it is skipped, not the floor
    from sarathi.council import Council, FakeCouncil

    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.12)
    seats = FakeCouncil()
    cfg = {"budget_usd": 0.5, "budget_buffer_usd": 1.0, "stop_blocks": 0, "security": "always"}
    out, store = _run(sample_repo, tmp_path, fb, council=Council(seats, size="2"), **cfg)
    assert out.status == "done", (out.warnings, store.run(out.run_id)["stop_reason"])
    assert out.report.passed and out.delivery is not None
    keys = [a["key"] for a in seats.asked]
    assert "change:security" in keys and "change:scope" not in keys
    assert _node(store, out, "security").status == "done"
    assert any("skipped the council's review of the change" in w for w in out.warnings)


def test_a_review_check_is_capped_by_the_budget_left_for_optional_work(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.1)
    out, _ = _run(sample_repo, tmp_path, fb, budget_usd=1.0)
    assert out.status == "done" and fb.review_budgets
    assert all(b is not None and 0 < b < 1.0 for b in fb.review_budgets)


# --------------------------------------------------------------------------- a call's last turn can go past its cap


class Overshooting(FakeBackend):
    """Like the Agent SDK: a worker session checks its cap after each turn, so its last turn can go past it."""

    def work(self, brief, repo, hooks, budget_usd):
        import anyio

        self.calls.append("work")
        cost = 0.0
        while True:
            if self._turn < len(self.steps):
                self.steps[self._turn](repo, self._turn)
            self._turn += 1
            cost += self.cost_per_call
            if budget_usd is not None and cost > budget_usd + 1e-9:
                return backends.WorkResult(cost_usd=cost, summary="cut off", error=backends.BUDGET_ERROR)
            out = anyio.run(hooks.stop, {"hook_event_name": "Stop", "stop_hook_active": False}, None, None)
            if out.get("decision") != "block":
                return backends.WorkResult(cost_usd=cost, summary="done", session_id="fake")


def test_a_run_never_ends_past_its_cap_when_a_call_overshoots(sample_repo, tmp_path):
    # the Mac's gitsplit run: $20.168 spent against a $20 cap and no buffer. A worker that never finishes
    # keeps turning until its cap; its last turn ($0.30) goes past it. The pool keeps that much back.
    fb = Overshooting(FAKE_CONTRACT, steps=[nothing] * 50, cost_per_call=0.3, overshoot_usd=0.3)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=5.0, stop_blocks=50, design="off", security="off")
    run = store.run(out.run_id)
    assert run["cost_usd"] <= 5.0 + 1e-9, run["cost_usd"]


def test_the_backend_says_how_far_a_call_can_go_past_its_cap():
    assert ClaudeBackend.overshoot_usd > 0  # the SDK checks the cap after each turn
    assert FakeBackend(FAKE_CONTRACT).overshoot_usd == 0  # scripted calls stop exactly at their cap


def test_spend_past_the_cap_and_the_buffer_is_said_plainly(sample_repo, tmp_path):
    # with the margin turned off, the overshoot happens; the run must say so, not stay silent
    fb = Overshooting(FAKE_CONTRACT, steps=[nothing] * 50, cost_per_call=0.3)
    out, store = _run(
        sample_repo, tmp_path, fb, budget_usd=5.0, stop_blocks=50, design="off", security="off", call_overshoot_usd=0.0
    )
    run = store.run(out.run_id)
    assert run["cost_usd"] > 5.0
    msg = next(w for w in out.warnings if "over the" in w)
    assert f"${run['cost_usd']:.2f}" in msg and "$5.00 cap" in msg
