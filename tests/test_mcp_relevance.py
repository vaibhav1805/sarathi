"""Finding the MCP servers already set up, judging tools read-only by name, and the relevance review."""

import json

from sarathi import mcpctx, relevance
from sarathi.backends import FakeBackend
from sarathi.discover import Discovery, Item

# -- finding servers ---------------------------------------------------------


def test_find_servers_reads_project_local_and_user_configs(tmp_path):
    repo, home = tmp_path / "repo", tmp_path / "home"
    repo.mkdir(), home.mkdir()
    (repo / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "tracker": {"command": "/opt/bin/tracker-mcp", "args": ["--token", "s3cret"], "env": {"TOKEN": "x"}},
                    "sarathi": {"command": "sarathi", "args": ["mcp"]},  # Sarathi itself is skipped
                    "broken": {"note": "no command or url"},
                }
            }
        )
    )
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "wiki": {"type": "http", "url": "https://wiki.example.com/mcp?key=abc"},
                    "tracker": {"url": "https://x"},
                },
                "projects": {
                    str(repo.resolve()): {"mcpServers": {"crossdep": {"command": "crossdep"}, "logs": {"command": "logs-mcp"}}}
                },
            }
        )
    )
    servers = mcpctx.find_servers(repo, home)
    assert [(s.name, s.source) for s in servers] == [
        ("tracker", "project .mcp.json"),
        ("logs", "Claude Code local config"),
        ("wiki", "Claude Code user config"),
    ]
    described = json.dumps([s.describe() for s in servers])
    assert "s3cret" not in described and "TOKEN" not in described and "key=abc" not in described
    assert servers[2].describe() == {
        "name": "wiki",
        "source": "Claude Code user config",
        "type": "http",
        "where": "wiki.example.com",
    }


def test_no_config_means_no_servers(tmp_path):
    assert mcpctx.find_servers(tmp_path, tmp_path) == []


# -- read-only tools only ----------------------------------------------------


def test_read_only_tools_by_name():
    for ok in ("get_issue", "mcp__gh__search_code", "searchJiraIssuesUsingJql", "getConfluencePage", "list_commits", "query"):
        assert mcpctx.read_only_reason(ok) is None, ok
    for bad in (
        "create_issue",
        "addCommentToJiraIssue",
        "mcp__gh__merge_pull_request",
        "delete_file",
        "get_and_update",
        "run_workflow",
        "do_thing",
    ):
        assert mcpctx.read_only_reason(bad), bad


# -- relevance review --------------------------------------------------------


def _found():
    return Discovery(
        terms=["pay"],
        items=[
            Item("service", "payment", "the ticket names it"),
            Item("code", "payment/app.py", "mentions pay", 3),
            Item("doc", "docs/pay-raise-policy.md", "mentions pay", 1),
            Item("code", "web/static/app.js", "mentions pay", 2),
        ],
    )


def test_drops_only_what_every_reviewer_calls_unrelated():
    fb = FakeBackend(
        contract={},
        ratings={
            "change": {"docs/pay-raise-policy.md": 1, "web/static/app.js": 2, "payment": 0},
            "risk": {"docs/pay-raise-policy.md": 0, "web/static/app.js": 8, "payment": 0},
        },
    )
    found = _found()
    res = relevance.review(fb, "Ticket: rename the pay endpoint", found)
    relevance.apply(found, res)
    assert [i.ref for i in found.items] == ["payment", "payment/app.py", "web/static/app.js"]  # service always kept
    assert [d["ref"] for d in found.dropped] == ["docs/pay-raise-policy.md"]
    assert found.dropped[0]["reviews"]["change"]["score"] == 1
    assert "1 more item was found" in found.render()
    assert found.to_dict()["dropped"][0]["ref"] == "docs/pay-raise-policy.md"


def test_ticket_named_items_are_kept():
    fb = FakeBackend(contract={}, ratings={lens: {"docs/pay-raise-policy.md": 0} for lens in relevance.LENSES})
    found = _found()
    relevance.apply(found, relevance.review(fb, "See docs/pay-raise-policy.md", found))
    assert not found.dropped


def test_a_failed_reviewer_drops_nothing():
    fb = FakeBackend(contract={}, rating_fails=True)
    found = _found()
    res = relevance.review(fb, "t", found)
    relevance.apply(found, res)
    assert len(found.items) == 4 and not found.dropped
    assert len(res.errors) == 2
