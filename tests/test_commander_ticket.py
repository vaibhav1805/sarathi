"""A run that starts from a ticket: discovery, recorded context, and assumptions for what the ticket leaves open."""

import json
from pathlib import Path

from sarathi import cli
from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store
from sarathi.ticket import read

ISSUE = str(Path(__file__).parent / "fixtures" / "issues" / "gh-vague.json")
ROUTE_OK = (
    "python -c \"import sys; sys.path.insert(0, 'payment'); import app; "
    "assert '/checkout/<id>' in app.ROUTES and '/pay/<id>' not in app.ROUTES\""
)
CONTRACT = {
    "goal": "payment's pay route is called /checkout/<id>, and its callers use the new path",
    "services": ["payment"],
    "criteria": [
        {"id": "route", "description": "route renamed", "kind": "command", "run": ROUTE_OK},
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
WITH_ASSUMPTIONS = {
    **CONTRACT,
    "assumptions": [
        "'pay endpoint' means payment's /pay/<id> route; it becomes /checkout/<id>",
        "the old path is removed, not kept as an alias",
        "callers found in web and loadgen are updated in the same change",
    ],
}


def rename_everything(repo: Path, _: int) -> None:
    p = repo / "payment" / "app.py"
    p.write_text(p.read_text().replace('"/pay/<id>"', '"/checkout/<id>"'))
    for rel in ("web/static/app.js", "loadgen/run.py"):
        p = repo / rel
        p.write_text(p.read_text().replace("/api/payment/pay/", "/api/payment/checkout/"))


def run(repo, graph, fb, tmp_path):
    store = Store(tmp_path / "s.db")
    out = Commander(fb, store, RunConfig(deliver=False), graph=graph).run("", repo, ticket=read(ISSUE))
    return out, store


def test_ticket_run_discovers_and_records_context(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract=WITH_ASSUMPTIONS, steps=[rename_everything])
    out, store = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "done", out.warnings
    nodes = store.nodes(out.run_id)
    kinds = [n.kind for n in nodes]
    assert kinds[:8] == ["context", "ticket", "discover", "loop", "relevance", "impact", "design", "contract"]
    assert any(c["stage"] == "design" for c in nodes[3].detail["stages"])  # the ticket leaves 2+ points open
    ticket_node, disc = nodes[1], nodes[2]
    assert ticket_node.detail["key"] == "acme/minishop#12" and ticket_node.detail["gaps"]
    refs = {i["ref"]: i["why"] for i in disc.detail["items"]}
    assert "payment/app.py" in refs and refs["payment/app.py"].startswith("mentions pay")
    # the model was handed the discovery and the open points, and the ticket as quoted data
    assert "payment/app.py" in fb.context.discovery and fb.context.gaps
    assert "payment/app.py" in fb.context.render()
    assert "<ticket>" in out.contract.prompt
    # no service was named, so the callers of the services discovery found were shown up front
    assert "web->payment" in fb.context.impact
    dot = store.to_dot(out.run_id)
    assert "acme/minishop#12" in dot and "code" in dot


def test_contract_without_assumptions_is_sent_back(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract=CONTRACT, revisions=[WITH_ASSUMPTIONS], steps=[rename_everything])
    out, store = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "done", out.warnings
    assert fb.calls.count("derive") == 2
    assert "states no assumptions" in fb.feedback[1] and "how to test" in fb.feedback[1]
    assert out.contract.assumptions


def test_contract_that_never_states_assumptions_fails(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract=CONTRACT, revisions=[CONTRACT])
    out, _ = run(minishop, minishop_graph, fb, tmp_path)
    assert out.status == "failed"
    assert "work" not in fb.calls


def test_plain_prompt_runs_are_unchanged(minishop, minishop_graph, tmp_path):
    fb = FakeBackend(contract=CONTRACT, steps=[rename_everything])
    store = Store(tmp_path / "s.db")
    out = Commander(fb, store, RunConfig(deliver=False), graph=minishop_graph).run(
        "rename payment's /pay/<id> route to /checkout/<id>", minishop
    )
    assert out.status == "done"
    assert fb.context.discovery == "" and fb.context.gaps == []


def test_cli_discover(minishop, capsys):
    assert cli.main(["discover", "--issue", ISSUE, "--repo", str(minishop)]) == 0
    text = capsys.readouterr().out
    assert text.startswith("acme/minishop#12: Pay endpoint should be called checkout")
    assert "payment/app.py" in text and "What the ticket leaves open" in text
    assert cli.main(["discover", "--issue", ISSUE, "--repo", str(minishop), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ticket"]["key"] == "acme/minishop#12" and data["discovery"]["items"]


def test_cli_needs_a_request_or_a_ticket(tmp_path):
    import pytest

    with pytest.raises(SystemExit, match="give a request"):
        cli.main(["--db", str(tmp_path / "s.db"), "contract"])
    with pytest.raises(SystemExit, match="could not read"):
        cli.main(["--db", str(tmp_path / "s.db"), "contract", "--issue", "not a ticket"])
