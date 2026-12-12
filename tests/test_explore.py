"""The discovery agent: what it may look at, how read-only is enforced, and how a run records it."""

import json
import os
import stat
import subprocess
import threading
import time
from pathlib import Path

import anyio
import pytest
from demo import FAKE_CONTRACT, step_partial, step_right

from sarathi import cli, explore, jobs, localtools, mcpctx, relevance
from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store
from sarathi.ticket import read
from test_commander_ticket import ISSUE, WITH_ASSUMPTIONS, rename_everything

OWN = f"mcp__{explore.LOCAL_SERVER}__"
REAL_AVAILABLE = localtools.available  # captured before conftest swaps it out for each test

# -- local tools: read-only allowlist ------------------------------------------


@pytest.mark.parametrize(
    "tool,args",
    [
        ("kubectl", ["get", "pods", "-n", "shop", "-o", "wide"]),
        ("kubectl", ["describe", "deploy", "payment"]),
        ("kubectl", ["config", "current-context"]),
        ("helm", ["list", "-A"]),
        ("docker", ["compose", "ps"]),
        ("git", ["log", "-5", "--oneline"]),
        ("git", ["branch", "-a"]),
        ("gh", ["issue", "view", "42"]),
        ("gh", ["search", "code", "crossdep", "--repo", "acme/shop"]),
        ("gh", ["search", "issues", "timeout", "--owner=acme"]),
        ("git", ["version"]),
        ("git", ["--version"]),
        ("aws", ["ecs", "describe-services", "--cluster", "shop"]),
        ("aws", ["sts", "get-caller-identity"]),
        ("gcloud", ["run", "services", "list"]),
        ("terraform", ["providers"]),
    ],
)
def test_read_only_commands_are_allowed(tool, args):
    assert localtools.check(tool, args) is None


@pytest.mark.parametrize(
    "tool,args,why",
    [
        ("kubectl", ["delete", "pod", "x"], "not allowed"),
        ("kubectl", ["exec", "-it", "x", "--", "sh"], "not allowed"),
        ("kubectl", ["apply", "-f", "x.yaml"], "not allowed"),
        ("kubectl", ["port-forward", "svc/x", "8080"], "not allowed"),
        ("kubectl", ["scale", "deploy/x", "--replicas=0"], "not allowed"),
        ("kubectl", ["rollout", "restart", "deploy/x"], "not allowed"),
        ("kubectl", ["get", "secrets", "-A"], "never read"),
        ("kubectl", ["get", "secret/db", "-o", "yaml"], "never read"),
        ("kubectl", ["describe", "pods,secrets"], "never read"),
        ("kubectl", ["get", "pods", "--context=prod"], "switches context"),
        ("kubectl", ["get", "pods", "--kubeconfig", "/tmp/k"], "switches context"),
        ("kubectl", ["config", "view", "--raw"], "switches context"),
        ("kubectl", ["config", "use-context", "prod"], "not allowed"),
        ("kubectl", ["cluster-info", "dump"], "dump"),
        ("helm", ["get", "values", "x"], "not allowed"),
        ("docker", ["inspect", "x"], "not allowed"),
        ("git", ["push"], "not allowed"),
        ("git", ["branch", "new-branch"], "create it"),
        ("git", ["-c", "core.pager=sh", "log"], "not allowed"),
        ("kubectl", ["-n", "shop", "get", "pods"], "subcommand first"),
        ("gh", ["api", "/user"], "not allowed"),
        ("gh", ["auth", "token"], "not allowed"),
        ("gh", ["search", "code", "crossdep"], "all of GitHub"),
        ("gh", ["search", "prs", "fix login"], "all of GitHub"),
        ("aws", ["secretsmanager", "list-secrets"], "secrets"),
        ("aws", ["ec2", "describe-instances", "--profile", "prod"], "switches context"),
        ("aws", ["s3", "cp", "a", "b"], "describe-*"),
        ("aws", ["lambda", "invoke", "f", "out"], "describe-*"),
        ("gcloud", ["auth", "print-access-token"], "credentials"),
        ("terraform", ["output"], "not allowed"),
        ("rm", ["-rf", "/"], "not one of the local tools"),
        ("bash", ["-c", "kubectl get pods"], "not one of the local tools"),
        ("kubectl", ["get", "pods", "--token=abc"], "credentials"),
        ("git", ["show", "HEAD:.env"], "secret"),
    ],
)
def test_everything_else_is_refused(tool, args, why):
    reason = localtools.check(tool, args)
    assert reason and why in reason, reason


def _fake_tool(tmp_path: Path, name: str, body: str) -> str:
    """A stand-in for an installed CLI: a script that prints what a real one might, and leaves a mark when run."""
    p = tmp_path / "bin" / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(f"#!/bin/sh\necho ran >> {tmp_path / (name + '.ran')}\n{body}\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


KUBECTL_OUT = r"""cat <<'OUT'
Name: payment
Environment:
  DB_PASSWORD:  hunter2hunter2
  API_URL:      http://payment:8080
  TOKEN:        <set to the key 'token' in secret 'payment'>
Image: shop/payment:1.4
OUT
echo "args: $*"
echo "seen ANTHROPIC_AUTH_TOKEN=${ANTHROPIC_AUTH_TOKEN:-none}"
echo "db=postgres://app:sup3rsecret@db:5432/shop"
"""


def test_run_executes_without_a_shell_and_hides_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-ant-should-never-reach-a-tool")
    tools = {"kubectl": _fake_tool(tmp_path, "kubectl", KUBECTL_OUT)}
    res = localtools.run("kubectl", ["describe", "deploy", "payment;rm -rf /"], tools, str(tmp_path))
    out = res["output"]
    assert res["allowed"] and res["exit"] == 0
    assert "args: describe deploy payment;rm -rf /" in out  # one argument, never a shell
    assert "hunter2" not in out and "API_URL:  [hidden]" in out and "<set to the key" in out
    assert "sk-ant" not in out and "seen ANTHROPIC_AUTH_TOKEN=none" in out
    assert "sup3rsecret" not in out and "Image: shop/payment:1.4" in out

    refused = localtools.run("kubectl", ["delete", "pod", "x"], tools, str(tmp_path))
    assert not refused["allowed"] and (tmp_path / "kubectl.ran").read_text().count("ran") == 1  # never executed
    missing = localtools.run("helm", ["list"], tools, str(tmp_path))
    assert not missing["allowed"] and "not installed" in missing["denied"]


def test_available_offers_only_installed_catalog_tools():
    found = REAL_AVAILABLE(which=lambda n: f"/usr/bin/{n}" if n in ("kubectl", "gh", "rm") else None)
    assert found == {"kubectl": "/usr/bin/kubectl", "gh": "/usr/bin/gh"}


# -- files: the repo and the workspace's other repos -----------------------------


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    repo, other = ws / "payment-svc", ws / "web-app"
    for r in (repo, other):
        (r / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("ROUTES = ['/pay/<id>']\n")
    (repo / ".env").write_text("DB_PASSWORD=hunter2hunter2\n")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("run: pytest\n")
    (repo / ".idea").mkdir()
    (repo / ".idea" / "notes.txt").write_text("/pay/ personal notes\n")
    (other / "src" / "client.js").write_text("fetch('/api/payment/pay/' + id)\nconst key = 'api_key=abcdefgh12345678'\n")
    (other / "config").mkdir()
    (other / "config" / "credentials.json").write_text('{"pay": "secret"}\n')
    (ws / "outside.txt").write_text("/pay/ not in any repo\n")
    return repo, other


def _box(repo, other, **kw):
    src = explore.Sources(repo=repo.resolve(), roots=[repo.resolve(), other.resolve()], **kw)
    return explore.Toolbox(src, [])


def test_files_stay_inside_the_repos_and_away_from_secrets(workspace):
    repo, other = workspace
    box = _box(repo, other)
    assert "ROUTES" in box.handle("read_file", {"path": "src/app.py"})
    assert "pytest" in box.handle("read_file", {"path": ".github/workflows/ci.yml"})
    for path in (".env", "../outside.txt", "/etc/passwd", ".idea/notes.txt", str(other / "config" / "credentials.json")):
        box.handle("read_file", {"path": path})
    assert [c["allowed"] for c in box.calls] == [True, True, False, False, False, False, False]
    assert "hunter2" not in json.dumps(box.calls)

    hits = box.handle("search_files", {"pattern": "/pay/|pay"})
    assert "src/app.py:1:" in hits and "web-app/src/client.js:1:" in hits
    assert "credentials" not in hits and ".env" not in hits and "outside" not in hits and "personal notes" not in hits
    assert "abcdefgh12345678" not in hits  # the credential-looking line is hidden
    listed = box.handle("list_files", {"path": str(other)})
    assert "src/client.js" in listed and "credentials" not in listed


def test_toolbox_records_every_call_and_stops_at_its_limit(workspace):
    repo, other = workspace
    box = _box(repo, other)
    box.max_calls = 2
    box.handle("list_sources", {})
    box.handle("read_file", {"path": "src/app.py"})
    assert "call limit" in box.handle("read_file", {"path": "src/app.py"})
    assert [c["tool"] for c in box.calls] == [f"{explore.LOCAL_SERVER}:{n}" for n in ("list_sources", "read_file", "read_file")]
    assert box.calls[1]["found"].startswith("1: ROUTES") and box.calls[2]["denied"] == "call limit reached"


# -- the guard and the agent's answer -----------------------------------------------


def test_guard_allows_own_tools_and_mcp_lookups_only():
    calls: list[dict] = []
    guard = explore.make_guard(calls)

    def decision(tool, args=None):
        out = anyio.run(guard, {"tool_name": tool, "tool_input": args or {}}, None, None)
        return out.get("hookSpecificOutput", {}).get("permissionDecision", "allow")

    assert decision(OWN + "run_command", {"tool": "kubectl"}) == "allow"
    assert decision("mcp__datadog__search_logs", {"query": "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789"}) == "allow"
    assert decision("mcp__atlassian__addCommentToJiraIssue") == "deny"
    for builtin in ("Bash", "Read", "Write", "WebFetch", "Task"):
        assert decision(builtin) == "deny"
    assert [c["tool"] for c in calls][:2] == ["mcp__datadog__search_logs", "mcp__atlassian__addCommentToJiraIssue"]
    assert "ghp_" not in json.dumps(calls)  # own tools record themselves; the rest are recorded masked


def test_clean_items_keeps_only_sources_the_agent_really_had(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "app.js").write_text("fetch('/pay/')\n")
    (tmp_path / ".env").write_text("X=1\n")
    src = explore.Sources(
        repo=tmp_path, roots=[tmp_path], tools={"kubectl": "/k"}, servers=[mcpctx.Server("datadog", "x", {"url": "u"})]
    )
    raw = [
        {"source": "local:kubectl", "via": "get deploy", "ref": "deploy/payment", "summary": "2 replicas", "why": "w"},
        {"source": "local:helm", "via": "list", "ref": "x", "summary": "not installed", "why": "w"},
        {"source": "mcp:datadog", "via": "search_logs", "ref": "monitor 7", "summary": "password=hunter2hunter2", "why": "w"},
        {"source": "mcp:jira", "via": "get", "ref": "x", "summary": "unknown server", "why": "w"},
        {"source": "files", "via": "read_file", "ref": "web/app.js:1", "summary": "calls /pay/", "why": "w"},
        {"source": "files", "via": "read_file", "ref": "", "summary": "no ref", "why": "w"},
        {"source": "files", "via": "read_file", "ref": "web/missing.js", "summary": "made up", "why": "w"},
        {"source": "files", "via": "read_file", "ref": ".env", "summary": "a secret file", "why": "w"},
    ]
    items = explore.clean_items(raw, src, 12)
    assert [i["source"] for i in items] == ["local:kubectl", "mcp:datadog", "files"]
    assert "hunter2" not in items[1]["summary"]
    assert [explore.kind_of(i["source"]) for i in items] == ["local", "mcp", "repo"]


# -- in a run -----------------------------------------------------------------


def _shop_with_everything(minishop: Path, tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    (minishop / "docs").mkdir(exist_ok=True)
    (minishop / "docs" / "offsite-notes.md").write_text("Notes from the 2019 endpoint naming contest for the team offsite.\n")
    (minishop / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"atlassian": {"command": "atlassian-mcp", "env": {"T": "secret"}}}})
    )
    subprocess.run(["git", "add", "-A"], cwd=minishop, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "noise"], cwd=minishop, check=True
    )
    mobile = tmp_path / "mobile-app"
    mobile.mkdir()
    (mobile / "api.ts").write_text("post(`/api/payment/pay/${id}`)\n")
    (mobile / ".env").write_text("API_KEY=sk-live-abcdefghijklmnopqrstuvwxyz\n")
    kubectl = _fake_tool(tmp_path, "kubectl", KUBECTL_OUT)
    monkeypatch.setattr("sarathi.localtools.available", lambda *a, **k: {"kubectl": kubectl})
    return minishop, mobile


def _explore_script():
    return [
        (OWN + "list_sources", {}),
        (OWN + "run_command", {"tool": "kubectl", "args": ["describe", "deploy", "payment"]}),
        (OWN + "run_command", {"tool": "kubectl", "args": ["delete", "pod", "payment-0"]}),
        (OWN + "run_command", {"tool": "kubectl", "args": ["get", "secrets"]}),
        (OWN + "search_files", {"pattern": "/api/payment/pay/"}),
        (OWN + "read_file", {"path": "../mobile-app/.env"}),
        ("mcp__atlassian__getJiraIssue", {"issueIdOrKey": "SHOP-9"}),
        ("mcp__atlassian__addCommentToJiraIssue", {"issueIdOrKey": "SHOP-9", "body": "hi"}),
        ("Bash", {"command": "kubectl delete pod payment-0"}),
    ]


EXPLORE_ITEMS = [
    {
        "source": "files",
        "via": "search_files",
        "ref": "mobile-app/api.ts",
        "summary": "The mobile app also posts to /api/payment/pay/",
        "why": "a caller outside this repo",
    },
    {
        "source": "local:kubectl",
        "via": "kubectl describe deploy payment",
        "ref": "deploy/payment",
        "summary": "payment runs image shop/payment:1.4",
        "why": "what is deployed now",
    },
    {
        "source": "mcp:atlassian",
        "via": "getJiraIssue",
        "ref": "SHOP-9",
        "summary": "Partner integrations still call /pay/ until March",
        "why": "the old route may need to stay",
    },
]


def test_ticket_run_explores_records_every_call_then_prunes(minishop, minishop_graph, tmp_path, monkeypatch):
    repo, mobile = _shop_with_everything(minishop, tmp_path, monkeypatch)
    fb = FakeBackend(
        contract=WITH_ASSUMPTIONS,
        steps=[rename_everything],
        explore_calls=_explore_script(),
        explore_items=EXPLORE_ITEMS + [{"source": "mcp:datadog", "via": "x", "ref": "x", "summary": "y", "why": "z"}],
        ratings={lens: {"docs/offsite-notes.md": 1} for lens in relevance.LENSES},
    )
    store = Store(tmp_path / "s.db")
    cfg = RunConfig(deliver=False, workspace_repos=[str(mobile)])
    out = Commander(fb, store, cfg, graph=minishop_graph).run("", repo, ticket=read(ISSUE))
    assert out.status == "done", out.warnings
    assert [n.kind for n in store.nodes(out.run_id)][:9] == [
        "context",
        "ticket",
        "discover",
        "loop",
        "explore",
        "relevance",
        "impact",
        "design",  # the ticket leaves several points open
        "contract",
    ]
    assert fb.calls[:5] == ["explore", "rate:change", "rate:risk", "design", "derive"]

    node = {n.kind: n for n in store.nodes(out.run_id)}["explore"].detail
    assert node["mcp_servers"] == [
        {"name": "atlassian", "source": "project .mcp.json", "type": "stdio", "where": "atlassian-mcp"}
    ]
    assert node["local_tools"] == ["kubectl"] and node["repos"][1] == str(mobile.resolve())
    assert [i["ref"] for i in node["items"]] == ["mobile-app/api.ts", "deploy/payment", "SHOP-9"]  # datadog was not set up
    allowed = [(c["tool"], c["allowed"]) for c in node["calls"]]
    assert allowed == [
        (f"{explore.LOCAL_SERVER}:list_sources", True),
        ("local:kubectl", True),
        ("local:kubectl", False),
        ("local:kubectl", False),
        (f"{explore.LOCAL_SERVER}:search_files", True),
        (f"{explore.LOCAL_SERVER}:read_file", False),
        ("mcp__atlassian__getJiraIssue", True),
        ("mcp__atlassian__addCommentToJiraIssue", False),
        ("Bash", False),
    ]
    assert node["denied_calls"] == 5
    assert "mobile-app/api.ts:1:" in node["calls"][4]["found"]  # what each call found is on the plan graph
    recorded = json.dumps(node)
    for secret in ("hunter2", "sk-live", 'secret"', "sup3rsecret"):
        assert secret not in recorded
    assert (tmp_path / "kubectl.ran").read_text().count("ran") == 1  # only the allowed command ran

    seen = fb.context.discovery
    assert "From the workspace's other repos:" in seen and "files: mobile-app/api.ts" in seen
    assert "From local tools, read-only" in seen and "local:kubectl: deploy/payment" in seen
    assert "From connected tools" in seen and "Partner integrations still call /pay/" in seen
    assert "offsite-notes" not in seen and "1 more item was found" in seen
    assert "Find what else a developer should know" in fb.explore_asked[0] and "SHOP" not in fb.explore_asked[0][:0]


def test_plain_prompt_runs_explore_too(sample_repo, tmp_path, monkeypatch):
    kubectl = _fake_tool(tmp_path, "kubectl", "echo ok")
    monkeypatch.setattr("sarathi.localtools.available", lambda *a, **k: {"kubectl": kubectl})
    item = {"source": "local:kubectl", "via": "get deploy", "ref": "deploy/blog", "summary": "blog runs 2 pods", "why": "w"}
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], explore_items=[item])
    store = Store(tmp_path / "s.db")
    out = Commander(fb, store, RunConfig(budget_usd=1.0, deliver=False)).run("slugs break for accented titles", sample_repo)
    assert out.status == "done"
    assert [n.kind for n in store.nodes(out.run_id)][:5] == ["context", "loop", "explore", "relevance", "contract"]
    assert "Context Sarathi found for the request." in fb.context.discovery and "deploy/blog" in fb.context.discovery
    assert not fb.context.gaps


def test_switches_turn_each_source_off(minishop, minishop_graph, tmp_path, monkeypatch):
    repo, mobile = _shop_with_everything(minishop, tmp_path, monkeypatch)

    def sources(**cfg):
        fb = FakeBackend(contract=WITH_ASSUMPTIONS, steps=[rename_everything], explore_items=EXPLORE_ITEMS)
        store = Store(tmp_path / f"{len(os.listdir(tmp_path))}.db")
        run_cfg = RunConfig(deliver=False, relevance=False, workspace_repos=[str(mobile)], **cfg)
        out = Commander(fb, store, run_cfg, graph=minishop_graph).run("", repo, ticket=read(ISSUE))
        node = {n.kind: n for n in store.nodes(out.run_id)}.get("explore")
        return node and node.detail, fb

    node, _ = sources(mcp=False)
    assert node["mcp_servers"] == [] and node["local_tools"] == ["kubectl"]
    assert [i["ref"] for i in node["items"]] == ["mobile-app/api.ts", "deploy/payment"]
    node, _ = sources(local_tools=False, workspace=False)
    assert node["local_tools"] == [] and len(node["repos"]) == 1
    assert [i["ref"] for i in node["items"]] == ["SHOP-9"]  # mobile-app/api.ts is not a file it could have read
    node, fb = sources(mcp=False, local_tools=False, workspace=False)
    assert node is None and "explore" not in fb.calls  # nothing beyond the repo: no agent
    node, fb = sources(explore=False)
    assert node is None and "explore" not in fb.calls


def test_agent_budget_fits_inside_the_run(sample_repo, tmp_path, monkeypatch):
    kubectl = _fake_tool(tmp_path, "kubectl", "echo ok")
    monkeypatch.setattr("sarathi.localtools.available", lambda *a, **k: {"kubectl": kubectl})
    seen = {}

    class Recording(FakeBackend):
        def explore(self, ask, box, max_items=12, max_turns=30, budget_usd=None):
            seen.update(max_items=max_items, max_turns=max_turns, budget=budget_usd)
            return super().explore(ask, box, max_items, max_turns, budget_usd)

    fb = Recording(FAKE_CONTRACT, steps=[step_partial, step_right])
    cfg = RunConfig(budget_usd=0.2, explore_budget_usd=0.5, security_budget_usd=0.05, deliver=False)
    Commander(fb, Store(tmp_path / "s.db"), cfg).run("x", sample_repo)
    # what is left of the run's own cap, less the reserve for the security review, is lower than 0.5
    assert seen == {"max_items": 12, "max_turns": 30, "budget": pytest.approx(0.15)}


def test_background_run_from_claude_code_explores_too(sample_repo, tmp_path, monkeypatch):
    kubectl = _fake_tool(tmp_path, "kubectl", "echo ok")
    monkeypatch.setattr("sarathi.localtools.available", lambda *a, **k: {"kubectl": kubectl})
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right])
    monkeypatch.setattr(cli, "_backend", lambda args: fb)
    job = jobs.new("slugs break for accented titles", str(sample_repo), db=str(tmp_path / "s.db"))
    argv = ["--db", job.db, "run", job.prompt, "--repo", job.repo, "--job", job.id, "--approval-timeout", "20"]
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("rc", cli.main(argv)))
    t.start()
    end = time.time() + 20
    while jobs.load(job.id).status != jobs.WAITING and time.time() < end:
        time.sleep(0.05)
    assert fb.calls[:1] == ["explore"]  # explored before the contract was offered
    jobs.decide(job.id, False, by="test")
    t.join(60)


def test_cli_flags_reach_the_run_config():
    seen = {}

    def grab(args):
        seen.update(cli._context_cfg(args))
        return 0

    for cmd in ("run", "contract"):
        p_argv = [cmd, "x", "--no-mcp", "--no-local-tools", "--no-workspace", "--explore-budget", "0.25", "--no-relevance"]
        orig = {"run": cli.cmd_run, "contract": cli.cmd_contract}[cmd]
        try:
            setattr(cli, f"cmd_{cmd}", grab)
            cli.main(p_argv)
        finally:
            setattr(cli, f"cmd_{cmd}", orig)
        assert {
            k: seen[k] for k in ("explore", "mcp", "local_tools", "workspace", "mcp_configs", "explore_budget_usd", "relevance")
        } == {
            "explore": True,
            "mcp": False,
            "local_tools": False,
            "workspace": False,
            "mcp_configs": [],
            "explore_budget_usd": 0.25,
            "relevance": False,
        }


def test_claude_backend_agent_has_no_builtin_tools(monkeypatch, tmp_path):
    """The real backend's options, checked without a model."""
    from sarathi.backends import ClaudeBackend

    seen = []

    def fake_run(prompt, options):
        seen.append(options)
        if options.output_format["schema"] is relevance.RELEVANCE_SCHEMA:
            out = {"scores": [{"id": "i1", "score": 2, "reason": "r"}]}
        else:
            out = {"items": [EXPLORE_ITEMS[2]]}
        return {"structured": out, "error": None, "sid": "x"}, 0.01, ""

    monkeypatch.setattr(ClaudeBackend, "_run", staticmethod(fake_run))
    b = ClaudeBackend(model="m")
    src = explore.Sources(repo=tmp_path, roots=[tmp_path], servers=[mcpctx.Server("atlassian", "x", {"command": "a"})])
    items, cost, err = b.explore("ask", explore.Toolbox(src, []), budget_usd=0.3, max_turns=12)
    assert items[0]["ref"] == "SHOP-9" and not err
    o = seen[0]
    assert o.tools == [] and o.strict_mcp_config and o.setting_sources == []
    assert list(o.mcp_servers) == ["atlassian", explore.LOCAL_SERVER]
    assert o.allowed_tools == ["mcp__atlassian", f"mcp__{explore.LOCAL_SERVER}", "StructuredOutput"]
    assert o.mcp_servers[explore.LOCAL_SERVER]["type"] == "sdk"
    assert o.max_budget_usd == 0.3 and o.max_turns == 12
    assert o.hooks["PreToolUse"][0].matcher == ".*"

    scores, _ = b.rate_context("ticket", "[i1] code a.py: x", "change", relevance.LENSES["change"])
    assert scores[0]["score"] == 2 and seen[1].tools == [] and not seen[1].mcp_servers
