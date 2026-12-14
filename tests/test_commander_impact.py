"""The commander with a dependency graph: contracts must cover callers in other services."""

from pathlib import Path

from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store

ROUTE_OK = (
    "python -c \"import sys; sys.path.insert(0, 'payment'); import app; "
    "assert '/checkout/<id>' in app.ROUTES and '/pay/<id>' not in app.ROUTES\""
)

NARROW = {  # what a single-repo view writes: only the payment side
    "goal": "payment's pay route is called /checkout/<id>",
    "services": ["payment"],
    "criteria": [{"id": "route", "description": "route renamed", "kind": "command", "run": ROUTE_OK}],
    "protected_paths": ["payment/app.py::health"],
}

WIDE = {
    **NARROW,
    "criteria": NARROW["criteria"]
    + [
        {
            "id": "web-calls-new-route",
            "description": "the frontend calls the new route",
            "kind": "command",
            "run": 'grep -q "/api/payment/checkout/" web/static/app.js && ! grep -q "/api/payment/pay/" web/static/app.js',
            "protects": "web->payment",
        },
        {
            "id": "loadgen-calls-new-route",
            "description": "the load generator calls the new route",
            "kind": "command",
            "run": 'grep -q "/api/payment/checkout/" loadgen/run.py && ! grep -q "/api/payment/pay/" loadgen/run.py',
            "protects": "loadgen->payment",
        },
    ],
}


def rename_route(repo: Path, _: int) -> None:
    p = repo / "payment" / "app.py"
    p.write_text(p.read_text().replace('"/pay/<id>"', '"/checkout/<id>"'))


def update_callers(repo: Path, _: int) -> None:
    for rel in ("web/static/app.js", "loadgen/run.py"):
        p = repo / rel
        p.write_text(p.read_text().replace("/api/payment/pay/", "/api/payment/checkout/"))


def run(repo, graph, backend, tmp_path, **cfg):
    store = Store(tmp_path / "s.db")
    out = Commander(backend, store, RunConfig(**{"deliver": False, **cfg}), graph=graph).run(
        "rename payment's /pay/<id> route to /checkout/<id>", repo
    )
    return out, store


def test_narrow_contract_is_sent_back_then_accepted(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract=NARROW, revisions=[WIDE], steps=[rename_route, update_callers])
    out, store = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "done", out.warnings
    assert fb.calls.count("derive") == 2
    assert fb.feedback[0] == "" and "web->payment" in fb.feedback[1] and "loadgen->payment" in fb.feedback[1]
    assert "loadgen/run.py:5" in fb.feedback[1]  # the real call site is shown to the model
    # the model saw the callers before writing its first contract
    assert "web->payment" in fb.context.impact and "loadgen->payment" in fb.context.impact
    ids = [c.id for c in out.contract.criteria]
    assert "keep-health" in ids and "impact-scope" in ids
    # first worker turn renamed only the route; the caller checks sent it back
    stops = [e for e in store.events(out.run_id) if e["kind"] == "stop-check"]
    assert "web-calls-new-route" in stops[0]["message"] and "loadgen-calls-new-route" in stops[0]["message"]
    assert "route" not in stops[0]["message"].replace("calls-new-route", "")
    kinds = [n.kind for n in store.nodes(out.run_id)]
    assert kinds[:4] == ["context", "loop", "impact", "contract"]


def test_contract_that_never_covers_callers_is_rejected(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract=NARROW, revisions=[NARROW], steps=[rename_route])
    out, _ = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "failed"
    assert "leaves callers unchecked" in out.warnings[0] and "loadgen->payment" in out.warnings[0]
    assert "work" not in fb.calls


def test_waiver_counts_as_coverage(minishop, minishop_graph, tmp_path):
    waived = {**WIDE, "criteria": WIDE["criteria"][:2], "waivers": [{"edge": "loadgen->payment", "reason": "test traffic"}]}
    fb = FakeBackend(contract=waived, steps=[rename_route, update_callers])
    out, _ = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "done" and fb.calls.count("derive") == 1
    assert "loadgen->payment: test traffic" in out.contract.render()


def test_unknown_service_name_is_sent_back(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract={**WIDE, "services": ["payments"]}, revisions=[WIDE], steps=[rename_route, update_callers])
    out, _ = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "done"
    assert "payments" in fb.feedback[1] and "use these names" in fb.feedback[1]


def test_protected_function_edit_fails(minishop, minishop_graph, tmp_path):
    def break_health(repo: Path, i: int) -> None:
        rename_route(repo, i)
        update_callers(repo, i)
        p = repo / "payment" / "app.py"
        p.write_text(p.read_text().replace('return "OK"', 'return "ok"'))

    fb = FakeBackend(contract=WIDE, steps=[break_health])
    out, _ = run(minishop, minishop_graph, fb, tmp_path, max_attempts=1, stop_blocks=0)
    assert out.status == "failed"
    assert [f.id for f in out.report.failures] == ["keep-health"]
    assert "payment/app.py::health was changed" in out.report.failures[0].detail


def test_missing_protected_function_stops_the_run_before_work(minishop, minishop_graph, tmp_path):
    # A protected entry that names nothing guards nothing: the Dec 14 Mac run warned and went on with
    # GateSteps._security unguarded. Now it stops at the contract, before any work is paid for.
    c = {**WIDE, "protected_paths": ["payment/app.py::no_such_fn"]}
    fb = FakeBackend(contract=c, steps=[rename_route, update_callers])
    out, _ = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "failed"
    assert "work" not in fb.calls
    assert any("payment/app.py::no_such_fn" in w and "not found" in w and "unguarded" in w for w in out.warnings)


def test_change_outside_declared_scope_fails(minishop, minishop_graph, tmp_path):
    # The contract only touches payment; the worker edits the web gateway, which
    # loadgen calls, and nothing in the contract covers that.
    c = {
        "goal": "tidy payment",
        "services": ["payment"],
        "criteria": [{"id": "ok", "description": "d", "kind": "command", "run": "true"}],
        "waivers": [
            {"edge": "web->payment", "reason": "no API change"},
            {"edge": "loadgen->payment", "reason": "no API change"},
        ],
    }

    def edit_web(repo: Path, _: int) -> None:
        (repo / "gateway" / "nginx.conf").write_text("location /api/pay/ {}\n")

    fb = FakeBackend(contract=c, steps=[edit_web])
    out, _ = run(minishop, minishop_graph, fb, tmp_path, max_attempts=1, stop_blocks=0)
    assert out.status == "failed"
    f = out.report.failures[0]
    assert f.id == "impact-scope" and "web changed (gateway/nginx.conf)" in f.detail and "loadgen" in f.detail


def test_no_graph_means_no_impact_checks(sample_repo, tmp_path):
    from demo import FAKE_CONTRACT, step_partial, step_right

    fb = FakeBackend(contract=FAKE_CONTRACT, steps=[step_partial, step_right])
    out = Commander(fb, Store(tmp_path / "s.db"), RunConfig(deliver=False)).run("x", sample_repo)
    assert out.status == "done"
    assert not any(c.kind == "impact_scope" for c in out.contract.criteria)


def given_run(repo, graph, backend, tmp_path, contract):
    store = Store(tmp_path / "g.db")
    out = Commander(backend, store, RunConfig(deliver=False), graph=graph).run(
        "rename payment's /pay/<id> route to /checkout/<id>", repo, contract=contract
    )
    return out, store


def test_given_contract_skips_derivation(minishop, minishop_graph, tmp_path):
    # a contract written earlier, as `sarathi contract --out` saves it (auto checks included)
    first, _ = run(minishop, minishop_graph, FakeBackend(contract=WIDE), tmp_path / "a", **{"deliver": False})
    saved = first.contract.to_dict()
    assert any(c["kind"] == "function_unchanged" for c in saved["criteria"])
    fb = FakeBackend(contract=NARROW, steps=[rename_route, update_callers])
    out, store = given_run(minishop, minishop_graph, fb, tmp_path, saved)
    assert out.status == "done", out.warnings
    assert "derive" not in fb.calls
    ids = [c.id for c in out.contract.criteria]
    assert ids.count("keep-health") == 1 and ids.count("impact-scope") == 1  # re-added once, not duplicated
    assert next(n for n in store.nodes(out.run_id) if n.kind == "contract").title == "Check the given contract"


def test_given_contract_with_gaps_is_rejected(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract=WIDE, steps=[rename_route])
    out, _ = given_run(minishop, minishop_graph, fb, tmp_path, NARROW)
    assert out.status == "failed"
    assert "given contract leaves callers unchecked" in out.warnings[0]
    assert fb.calls == []


def test_plan_graph_as_dot(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract=WIDE, steps=[rename_route, update_callers])
    out, store = run(minishop, minishop_graph, fb, tmp_path)
    dot = store.to_dot(out.run_id)
    assert dot.startswith("digraph plan {") and dot.rstrip().endswith("}")
    assert "Check the given contract" not in dot and "Derive the goal contract" in dot
    assert "checks pass" in dot and "->" in dot
    assert '"' not in dot.split("label=")[1].split('",')[0][1:]  # quotes inside labels are escaped


def test_coverage_graph_marks_checked_waived_and_missing(minishop, minishop_graph, tmp_path):
    from sarathi import impact
    from sarathi.contract import GoalContract

    waived = {**WIDE, "criteria": WIDE["criteria"][:2], "waivers": [{"edge": "loadgen->payment", "reason": "test traffic"}]}
    c = GoalContract.from_dict(waived)
    callers = impact.callers_of(minishop_graph, minishop, c.services, 2)
    dot = impact.coverage_dot(c, callers)
    assert '"web" -> "payment" [label="checked: web-calls-new-route"' in dot
    assert "waived: test traffic" in dot and "style=dashed" in dot
    narrow = GoalContract.from_dict(NARROW)
    assert "not covered" in impact.coverage_dot(narrow, callers)


def test_unknown_caller_in_a_check_is_sent_back_with_pydantic_errors(minishop, minishop_graph, tmp_path):
    typo = {**WIDE, "criteria": [*WIDE["criteria"][:2], {**WIDE["criteria"][2], "protects": "load-gen->payment"}]}
    fb = FakeBackend(typo, revisions=[WIDE], steps=[rename_route, update_callers])
    out, _ = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "done", out.warnings
    assert fb.calls.count("derive") == 2
    sent = fb.feedback[1]
    # the model is told where (by id), what, and which names exist
    assert "criteria[2] (loadgen-calls-new-route)" in sent and "load-gen" in sent and "loadgen" in sent


def test_unknown_caller_in_a_given_contract_fails_before_work(minishop, minishop_graph, tmp_path):
    bad = {**WIDE, "waivers": [{"edge": "mobile->payment", "reason": "no such app"}]}
    store = Store(tmp_path / "s.db")
    fb = FakeBackend(WIDE, steps=[rename_route, update_callers])
    out = Commander(fb, store, RunConfig(deliver=False), graph=minishop_graph).run("rename", minishop, contract=bad)
    assert out.status == "failed" and "mobile" in out.warnings[0]
    assert "work" not in fb.calls
