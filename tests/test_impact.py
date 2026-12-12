import json
import os
import subprocess
from pathlib import Path

from sarathi import impact
from sarathi.contract import GoalContract

FAKE_CROSSDEP = str(Path(__file__).parent / "fakes" / "crossdep")


def contract(**kw):
    base = {
        "goal": "rename payment's pay route",
        "services": ["payment"],
        "criteria": [{"id": "c", "description": "d", "kind": "command", "run": "true"}],
    }
    base.update(kw)
    return GoalContract.from_dict(base)


def test_call_sites_find_every_caller(minishop):
    hits = {(f, n) for f, n, _ in impact.call_sites(minishop, "payment")}
    assert ("web/static/app.js", 3) in hits
    assert ("gateway/nginx.conf", 1) in hits
    assert ("loadgen/run.py", 5) in hits
    assert not any(f.startswith("payment/") for f, _ in hits)


def test_callers_include_transitive_with_call_sites(minishop, minishop_graph):
    callers = {c.edge: c for c in impact.callers_of(minishop_graph, minishop, ["payment"], depth=2)}
    assert set(callers) == {"web->payment", "loadgen->payment"}
    web = callers["web->payment"]
    assert web.depth == 1
    assert {e.file for e in web.evidence} >= {"docker-compose.yaml", "web/static/app.js", "gateway/nginx.conf"}
    lg = callers["loadgen->payment"]
    assert lg.depth == 2 and lg.via == "web"
    assert any(e.file == "loadgen/run.py" and e.origin == "call-site" for e in lg.evidence)
    text = impact.render(list(callers.values()))
    assert "loadgen->payment" in text and "2 hops via web" in text and "loadgen/run.py:5" in text


def test_only_direct_callers_at_depth_one(minishop, minishop_graph):
    assert [c.edge for c in impact.callers_of(minishop_graph, minishop, ["payment"], depth=1)] == ["web->payment"]


def test_services_named():
    assert impact.services_named("Rename payment's /pay route", ["payment", "web", "load-gen"]) == ["payment"]
    assert impact.services_named("the load-gen breaks", ["load", "load-gen"]) == ["load-gen"]


def test_coverage_gaps_and_waivers(minishop, minishop_graph):
    callers = impact.callers_of(minishop_graph, minishop, ["payment"], depth=2)
    assert impact.coverage_gaps(contract(), callers) == ["web->payment", "loadgen->payment"]
    c = contract(
        criteria=[
            {"id": "web", "description": "d", "kind": "command", "run": "true", "protects": "web->payment"},
            {
                "id": "adv",
                "description": "d",
                "kind": "command",
                "run": "true",
                "protects": "loadgen->payment",
                "blocking": False,
            },
        ]
    )
    assert impact.coverage_gaps(c, callers) == ["loadgen->payment"]  # advisory checks don't count
    c.waivers = GoalContract.from_dict(
        {**c.to_dict(), "waivers": [{"edge": "loadgen->payment", "reason": "load tests only"}]}
    ).waivers
    assert impact.coverage_gaps(c, callers) == []


def test_scope_violations(minishop, minishop_graph):
    assert impact.scope_violations(minishop_graph, minishop, contract()) == ([], "changed services: none")
    (minishop / "payment" / "app.py").write_text("# changed\n")
    (minishop / "web" / "static" / "app.js").write_text("// changed\n")
    bad, _ = impact.scope_violations(minishop_graph, minishop, contract())
    assert len(bad) == 1 and bad[0].startswith("web changed") and "loadgen" in bad[0]
    ok = contract(criteria=[{"id": "w", "description": "d", "kind": "command", "run": "true", "protects": "web->payment"}])
    assert impact.scope_violations(minishop_graph, minishop, ok)[0] == []  # updating a protected caller is fine


def test_scope_outside_git(tmp_path, minishop_graph):
    assert impact.scope_violations(minishop_graph, tmp_path, contract())[0] == []


def test_repo_relative(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "Dockerfile").write_text("x")
    assert impact.repo_relative(tmp_path, "robot-shop/web/Dockerfile") == "web/Dockerfile"
    assert impact.repo_relative(tmp_path, "elsewhere/x") == "elsewhere/x"


def test_crossdep_cli_graph(minishop):
    g = impact.CrossdepGraph(FAKE_CROSSDEP, "unused.db", minishop)
    assert g.services() == ["payment", "web", "loadgen"]
    assert g.owner("gateway/nginx.conf") == "web"
    assert g.owner("nowhere/x") is None
    assert g.dependents("payment", 2) == [("web", 1, 0.75), ("loadgen", 2, 0.75)]
    ev = g.evidence("web", "payment")
    assert ev[0].file == "shop/docker-compose.yaml" and ev[0].line == 12 and ev[0].origin == "crossdep:compose"
    edges = [c.edge for c in impact.callers_of(g, minishop, ["payment"], 2)]
    assert edges == ["web->payment", "loadgen->payment"]


def test_crossdep_cli_failure_is_empty(tmp_path):
    g = impact.CrossdepGraph(str(tmp_path / "missing-binary"), "x.db", tmp_path)
    assert g.services() == [] and g.dependents("a", 1) == [] and g.owner("a") is None


def test_fake_cli_is_valid_json():
    out = subprocess.run([FAKE_CROSSDEP, "services", "--json"], capture_output=True, text=True, env=os.environ)
    assert json.loads(out.stdout)


def test_callers_evidenced_only_in_a_same_named_service_repo_are_set_aside(minishop, monkeypatch):
    # crossdep#2: other-shop deploys its own payment; its compose file says front-end -> payment.
    monkeypatch.setenv("FAKE_CROSSDEP_CLASH", "1")
    g = impact.CrossdepGraph(FAKE_CROSSDEP, "unused.db", minishop)
    assert g.shadow_repos("payment") == {"other-shop"}
    assert g.shadow_repos("web") == set()
    callers = impact.callers_of(g, minishop, ["payment"], 2)
    edges = [c.edge for c in callers]
    # the real cross-repo caller (mobile app) stays; other-shop's front-end is set aside
    assert "mobile->payment" in edges and "web->payment" in edges and "front-end->payment" not in edges
    assert [(a.edge, a.repos) for a in g.set_aside] == [("front-end->payment", ["other-shop"])]
    text = impact.render(callers, g.set_aside)
    assert "Set aside, unverified" in text and "front-end->payment (evidence only in other-shop)" in text
    note = impact.collision_note(g, ["payment", "web"])
    assert "other-shop also deploys a service called payment" in note and "- web:" not in note
    assert g.name_collisions() == {"payment": ["other-shop"]}
    # the set-aside caller is never required to be checked
    c = contract()
    assert "front-end->payment" not in impact.coverage_gaps(c, callers)


def test_scope_check_ignores_set_aside_callers(minishop, monkeypatch):
    monkeypatch.setenv("FAKE_CROSSDEP_CLASH", "1")
    g = impact.CrossdepGraph(FAKE_CROSSDEP, "unused.db", minishop)
    assert [n for n, _, _ in g.dependents("payment", 1)] == ["web", "mobile"]


def test_crossdep_split_names(minishop, monkeypatch):
    # crossdep 0.2.3+: two repos' `payment` services are separate, repo-qualified nodes.
    monkeypatch.setenv("FAKE_CROSSDEP_SPLIT", "1")
    g = impact.CrossdepGraph(FAKE_CROSSDEP, "unused.db", minishop)
    svcs = g.services()
    # a bare `payment` in the request means this repo's payment
    assert impact.services_named("Rename payment's /pay route", svcs, "shop") == ["shop/payment"]
    # without a repo to prefer, every repo's payment is meant
    assert impact.services_named("Rename payment's /pay route", svcs) == ["shop/payment", "other-shop/payment"]
    # a full id is taken as given, and its short name is not counted again
    assert impact.services_named("fix other-shop/payment", svcs, "shop") == ["other-shop/payment"]
    # a file is owned by this repo's service, never another repo's same-named folder
    assert g.owner("payment/payment.py") == "shop/payment"
    assert g.owner("gateway/default.conf") == "web"
    callers = impact.callers_of(g, minishop, ["shop/payment"], 2)
    edges = [c.edge for c in callers]
    assert edges == ["web->shop/payment", "mobile->shop/payment", "loadgen->shop/payment"]
    assert "front-end->shop/payment" not in edges and g.set_aside == []
    # call sites are found by the short name (routes say /api/payment/, not /api/shop/payment/)
    web = next(c for c in callers if c.caller == "web")
    assert any(e.origin == "call-site" for e in web.evidence)
    assert g.name_collisions() == {} and impact.collision_note(g, ["shop/payment"]) == ""
    # every node kind counts: a shared broker is split the same way (sarathi#13)
    assert g.qualified_names() == {
        "payment": ["other-shop/payment", "shop/payment"],
        "rabbitmq": ["other-shop/rabbitmq", "shop/rabbitmq"],
    }
    assert "shop/rabbitmq" not in svcs  # services() still lists services only
    assert impact.short_name("shop/payment") == "payment" and impact.short_name("web") == "web"
