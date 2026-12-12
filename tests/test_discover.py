"""Discovery: what Sarathi finds for a ticket, why, and what it never reads."""

import subprocess

from sarathi.discover import discover, terms_of
from sarathi.hooks import make_secret_guard
from sarathi.secretfiles import is_secret_path, mask
from sarathi.ticket import Ticket

VAGUE = Ticket(
    "github",
    "acme/minishop#12",
    "Pay endpoint should be called checkout",
    "The pay endpoint should be called checkout to match the UI wording. Not sure what else uses it.",
)


def commit(repo, msg):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", msg], cwd=repo, check=True)


def test_terms_prefer_specific_words():
    t = Ticket("github", "a#1", "Rename route", "Change `/pay/<id>` in payment/app.py; see pay_handler and PayClient.")
    terms = terms_of(t)
    assert terms[:2] == ["/pay/<id>", "payment/app.py"]
    assert "pay_handler" in terms and "PayClient" in terms
    assert "rename" not in [x.lower() for x in terms]  # stop words dropped


def test_vague_ticket_finds_the_route_and_its_callers(minishop, minishop_graph):
    d = discover(minishop, VAGUE, minishop_graph)
    code = [i.ref for i in d.of("code")]
    assert set(code) >= {"payment/app.py", "web/static/app.js", "loadgen/run.py"}
    assert {i.ref for i in d.of("service")} >= {"payment", "web", "loadgen"}
    item = next(i for i in d.of("code") if i.ref == "payment/app.py")
    assert "pay" in item.why and any('@route("/pay/<id>")' in ln for ln in item.lines)
    # every item says why it was picked
    assert all(i.why for i in d.items)
    # the ticket names no service but the code spans three: that is an open point
    assert any("names no service" in g for g in d.gaps)
    text = d.render()
    assert "payment/app.py" in text and "assumptions" in text


def test_history_and_pr_numbers(minishop):
    (minishop / "payment" / "app.py").write_text((minishop / "payment" / "app.py").read_text() + "\n")
    commit(minishop, "Add the pay route for orders (#7)")
    d = discover(minishop, VAGUE)
    hist = d.of("history")
    assert any("PR #7" in i.why for i in hist)
    assert all(len(i.ref) >= 7 for i in hist)


def test_secret_files_are_never_read(minishop):
    (minishop / ".env").write_text("PAY_TOKEN=pay-secret-value-123456\n")
    (minishop / "payment" / "deploy.key").write_text("pay checkout\n")
    (minishop / "payment" / "settings.py").write_text('PAY_URL = "/pay"\napi_key = "pay-abcdefghijklmnop"\n')
    commit(minishop, "settings")
    d = discover(minishop, VAGUE)
    refs = [i.ref for i in d.items]
    assert ".env" not in refs and "payment/deploy.key" not in refs
    assert d.skipped_secret == 2
    text = d.render()
    assert "pay-secret-value" not in text and "pay-abcdefghijklmnop" not in text


def test_graphify_nodes_are_used_when_present(minishop):
    out = minishop / "graphify-out"
    out.mkdir()
    (out / "graph.json").write_text(
        '{"nodes": [{"id": "n1", "label": "pay", "source_file": "payment/app.py"}, {"id": "n2", "label": "health"}]}'
    )
    d = discover(minishop, VAGUE)
    assert [i.ref for i in d.of("graph")] == ["n1"]


def test_nothing_matches():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "a.py").write_text("x = 1\n")
        d = discover(tmp, Ticket("github", "a#1", "Speed up the importer", "It is slow."))
        assert not d.of("code") and any("no code" in g for g in d.gaps)
        assert "nothing matched" in d.render()


def test_secret_paths_and_lines():
    for p in (".env", "config/.env.prod", "certs/server.pem", "id_rsa", "home/.ssh/config", "prod.tfvars", ".npmrc"):
        assert is_secret_path(p), p
    for p in (".env.example", "src/env.py", "docs/keys.md", "app/config.yaml"):
        assert not is_secret_path(p), p
    assert "AKIA" not in mask("aws = AKIAABCDEFGHIJKLMNOP")
    assert mask("route = '/pay'") == "route = '/pay'"


def test_read_guard_refuses_secret_files():
    import anyio

    guard = make_secret_guard()

    def ask(tool, **inp):
        return anyio.run(guard, {"tool_name": tool, "tool_input": inp}, None, None)

    assert ask("Read", file_path="/repo/.env")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert ask("Glob", pattern="**/*.pem")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert ask("Read", file_path="/repo/payment/app.py") == {}
    assert ask("Grep", pattern="pay", path="/repo") == {}


def test_read_guard_lets_grep_search_for_the_word_credentials():
    import anyio

    guard = make_secret_guard()
    out = anyio.run(guard, {"tool_name": "Grep", "tool_input": {"pattern": "credentials", "path": "src"}}, None, None)
    assert out == {}
    out = anyio.run(guard, {"tool_name": "Grep", "tool_input": {"pattern": "x", "glob": ".env"}}, None, None)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
