"""The run's budget (issue #23): a buffer on top of the cap, a reserve for the security review,
stage caps that follow the budget, and spend that all sits on a plan-graph node. No model is called."""

import pytest
from demo import FAKE_CONTRACT, step_partial, step_right

from sarathi import cli
from sarathi.backends import FakeBackend
from sarathi.commander import SHARES, Commander, RunConfig
from sarathi.store import Store


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "home"))  # never the real one


def _run(repo, tmp_path, backend, **cfg):
    store = Store(tmp_path / "state.db")
    cfg.setdefault("explore", False)
    out = Commander(backend, store, RunConfig(**cfg)).run("slugs break for accented titles", repo)
    return out, store


def step_all(repo, turn):
    """The whole fix in one worker turn."""
    step_partial(repo, turn)
    step_right(repo, turn)


def _node(store, out, kind):
    return next(n for n in store.nodes(out.run_id) if n.kind == kind)


# --------------------------------------------------------------------------- stage caps follow the budget


def test_a_stage_that_hits_its_share_borrows_from_unspent_budget(sample_repo, tmp_path):
    # no --design-budget: the design stage's share is 6% of $1.00, and this one needs $0.09
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], stage_cost=0.09)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, design="always")
    assert out.status == "done", out.warnings
    design = _node(store, out, "design")
    assert design.status == "done" and design.cost_usd == pytest.approx(0.09)
    budget = design.detail["budget"]
    assert budget["share"] == pytest.approx(0.06) and budget["borrowed"] == pytest.approx(0.03)
    assert budget["cap"] == pytest.approx(0.12)  # the share plus one more share, given to the stage in one call
    assert not any("design stage gave no answer" in w for w in out.warnings)


def test_a_stage_cannot_borrow_more_than_one_more_share(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], stage_cost=0.2)  # more than 2 x $0.06
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, design="always")
    design = _node(store, out, "design")
    assert design.status == "failed" and design.detail["budget"]["borrowed"] == pytest.approx(0.06)
    assert out.status == "done"  # design is optional: the floor still held and the change was delivered


def test_an_explicit_stage_cap_is_hard_and_never_borrows(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], stage_cost=0.09)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, design="always", design_budget_usd=0.06)
    design = _node(store, out, "design")
    assert design.status == "failed" and "borrowed" not in design.detail["budget"]
    assert design.detail["budget"]["cap"] == pytest.approx(0.06) and design.cost_usd == pytest.approx(0.06)
    assert any("design stage gave no answer" in w for w in out.warnings)


def test_unset_stage_caps_are_todays_figures_at_the_default_budget():
    cfg = RunConfig()
    assert cfg.budget_usd == 5.0 and cfg.budget_buffer_usd == 0.0
    assert cfg.explore_budget_usd is None and cfg.research_budget_usd is None
    assert cfg.design_budget_usd is None and cfg.security_budget_usd is None
    caps = {stage: round(share * cfg.budget_usd, 2) for stage, share in SHARES.items()}
    assert caps == {"explore": 0.5, "research": 0.3, "design": 0.3, "security": 0.25}


def test_a_stage_never_borrows_from_the_reserve(sample_repo, tmp_path):
    seen = {}

    class Recording(FakeBackend):
        def stage_agent(self, stage, ask, ctx, budget_usd, web=False):
            seen[stage] = budget_usd
            return super().stage_agent(stage, ask, ctx, budget_usd, web)

    # $0.10 cap: the planner has no model here, the reserve is $0.005, so design may use at most $0.095
    fb = Recording(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.001)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.1, design="always", design_budget_usd=0.5)
    assert seen["design"] == pytest.approx(0.095)
    assert store.run(out.run_id)["reserve_usd"] == pytest.approx(0.005)


# --------------------------------------------------------------------------- the buffer and the reserve


def test_a_passing_change_near_the_cap_is_reviewed_and_delivered_within_the_buffer(sample_repo, tmp_path):
    # $0.30 a call against a $0.70 cap: contract, one worker turn and the review check come to $0.90
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.3)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.7, budget_buffer_usd=0.5)
    run = store.run(out.run_id)
    assert out.status == "done" and out.report.passed and out.attempts == 1
    assert "seat:change:security" in fb.calls and _node(store, out, "security").status == "done"
    assert out.delivery is not None and out.delivery.branch == f"sarathi/{out.run_id}"
    assert 0.7 < run["cost_usd"] <= 0.7 + 0.5 + 1e-9  # past the cap, inside the buffer
    # using the buffer is warned and stored on the run
    assert any("budget buffer" in w for w in out.warnings)
    assert any(e["kind"] == "warning" and "budget buffer" in e["message"] for e in store.events(out.run_id))
    assert run["buffer_usd"] == pytest.approx(0.5) and run["stop_reason"] is None
    assert out.scorecard["cost"]["buffer_used_usd"] == pytest.approx(run["cost_usd"] - 0.7)
    assert '"buffer_used_usd"' in run["scorecard_json"]


def test_the_same_change_with_no_buffer_stops_before_the_security_review(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.3)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.7)
    run = store.run(out.run_id)
    assert out.status == "over_budget" and out.delivery is None and "seat:change:security" not in fb.calls
    assert "before the security review" in run["stop_reason"] and "--budget-buffer" in run["stop_reason"]
    assert run["stop_reason"] in out.warnings


def test_the_buffer_never_starts_a_new_attempt(sample_repo, tmp_path):
    # the first attempt fails its checks; the buffer is not for trying again
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], cost_per_call=0.1)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.3, budget_buffer_usd=5.0, stop_blocks=0, design="off")
    assert out.status == "over_budget" and out.attempts == 1 and fb.calls.count("work") == 1
    assert "before attempt 2" in store.run(out.run_id)["stop_reason"]


def test_no_buffer_stops_with_a_clear_reason_before_an_attempt_it_cannot_finish(sample_repo, tmp_path):
    # attempt 1 costs $0.20 (a worker turn and the review check) and fails; $0.175 is left after the reserve
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], cost_per_call=0.1)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.5, stop_blocks=0, design="off")
    run = store.run(out.run_id)
    assert out.status == "over_budget" and run["status"] == "over_budget"
    assert out.attempts == 1 and fb.calls.count("work") == 1  # attempt 2 was never started
    assert out.delivery is None
    stop_reason = run["stop_reason"]
    assert stop_reason.startswith("stopped before attempt 2")
    assert "$0.17 is left of the $0.50 cap" in stop_reason and "attempt 1 cost $0.20" in stop_reason
    assert "kept for the security review" in stop_reason
    assert stop_reason in out.warnings
    assert any(e["kind"] == "warning" and e["message"] == stop_reason for e in store.events(out.run_id))
    assert run["cost_usd"] <= 0.5  # it stopped inside the cap, with the reserve untouched
    assert run["reserve_usd"] == pytest.approx(0.025)


def test_with_enough_budget_the_same_run_tries_again_and_delivers(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], cost_per_call=0.1)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0, stop_blocks=0, design="off")
    assert out.status == "done" and out.attempts == 2 and store.run(out.run_id)["stop_reason"] is None


def test_a_worker_that_runs_out_mid_attempt_stores_the_reason(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial], cost_per_call=0.3)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=0.5, stop_blocks=5, max_attempts=5)
    assert out.status == "over_budget" and out.delivery is None
    assert "ran out of budget during attempt 1" in store.run(out.run_id)["stop_reason"]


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


# --------------------------------------------------------------------------- command line and store


def test_the_buffer_flag_reaches_the_run_config(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def grab(backend, store, cfg, **kw):
        seen["cfg"] = cfg
        raise Stop

    monkeypatch.setattr("sarathi.commander.Commander", grab)
    monkeypatch.setattr(cli, "_workspace_crossdep", lambda args: None)
    with pytest.raises(Stop):
        cli.main(["--db", ":memory:", "run", "x", "--yes", "--budget", "3", "--budget-buffer", "1.5"])
    cfg = seen["cfg"]
    assert cfg.budget_usd == 3.0 and cfg.budget_buffer_usd == 1.5
    assert cfg.explore_budget_usd is None and cfg.design_budget_usd is None and cfg.security_budget_usd is None


def test_the_floor_cap_is_stored_on_the_run(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all])
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=None, floor_cap_usd=2.0, deliver=False)
    run = store.run(out.run_id)
    assert out.status == "done" and any("capped at $2.00" in w for w in out.warnings)
    assert run["budget_usd"] == 2.0 and run["reserve_usd"] == pytest.approx(0.1)


# --------------------------------------------------------------------------- gaps left by PR 34


def test_council_on_a_passing_change_with_only_the_reserve_left_is_still_reviewed_and_delivered(sample_repo, tmp_path):
    # the change council is optional work: when the money for it is gone, it is skipped, not the floor
    from sarathi.council import Council, FakeCouncil

    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.03)
    store = Store(tmp_path / "state.db")
    cfg = RunConfig(explore=False, budget_usd=0.10, budget_buffer_usd=1.0, stop_blocks=0, security="always")
    seats = FakeCouncil()
    out = Commander(fb, store, cfg, council=Council(seats, size="2")).run("slugs break for accented titles", sample_repo)
    assert out.status == "done", (out.warnings, store.run(out.run_id)["stop_reason"])
    assert out.report.passed and out.delivery is not None
    keys = [a["key"] for a in seats.asked]
    assert "change:security" in keys and "change:scope" not in keys
    assert _node(store, out, "security").status == "done"
    assert any("skipped the council's review of the change" in w for w in out.warnings)


def test_security_does_not_start_on_less_than_one_rounds_cap(sample_repo, tmp_path):
    # three calls at $0.325 leave $0.025 of a $1.00 cap; one security round's cap is $0.05
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.325)
    out, store = _run(sample_repo, tmp_path, fb, budget_usd=1.0)
    run = store.run(out.run_id)
    assert out.status == "over_budget" and out.delivery is None
    assert "seat:change:security" not in fb.calls
    security = _node(store, out, "security")
    assert security.status == "skipped"
    assert "which needs $0.05 (one round's cap)" in run["stop_reason"]
    assert "--budget-buffer" in run["stop_reason"]


def test_a_review_check_is_capped_by_the_budget_left_for_optional_work(sample_repo, tmp_path):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_all], cost_per_call=0.1)
    out, _ = _run(sample_repo, tmp_path, fb, budget_usd=1.0)
    assert out.status == "done" and fb.review_budgets
    assert all(b is not None and 0 < b < 1.0 for b in fb.review_budgets)


def test_a_review_check_is_not_run_when_no_budget_is_left():
    from sarathi.commander import _BackendReviewer

    fb = FakeBackend(FAKE_CONTRACT)
    costs = []
    spent = _BackendReviewer(fb, costs.append, lambda: 0.0)
    ok, why = spent.review("Is it nice?", ".", FAKE_CONTRACT)
    assert not ok and "not run" in why and "review" not in fb.calls and costs == []

    funded = _BackendReviewer(fb, costs.append, lambda: 0.2)
    ok, _ = funded.review("Is it nice?", ".", FAKE_CONTRACT)
    assert ok and fb.review_budgets == [0.2] and costs == [fb.cost_per_call]
