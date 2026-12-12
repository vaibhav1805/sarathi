import json
import os
from pathlib import Path

from demo import FAKE_CONTRACT

from sarathi import cli
from sarathi.backends import ClaudeBackend, Hooks
from sarathi.context import gather
from sarathi.contract import GoalContract


def test_cli_verify_and_show(sample_repo, tmp_path, capsys):
    cfile = tmp_path / "c.json"
    cfile.write_text(json.dumps(FAKE_CONTRACT))
    assert cli.main(["verify", str(cfile), "--repo", str(sample_repo)]) == 1  # bug not fixed yet
    assert "[FAIL] accents-fixed" in capsys.readouterr().out
    assert cli.main(["--db", str(tmp_path / "s.db"), "show"]) == 0


def test_cli_verify_with_crossdep_and_protected_function(minishop, tmp_path, capsys, monkeypatch):
    from pathlib import Path

    from sarathi import protect

    fake = Path(__file__).parent / "fakes"
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    (tmp_path / "x.db").write_text("")
    c = {
        "goal": "g",
        "services": ["payment"],
        "criteria": [
            {"id": "ok", "description": "d", "kind": "command", "run": "true"},
            {
                "id": "keep-health",
                "description": "d",
                "kind": "function_unchanged",
                "path": "payment/app.py",
                "pattern": "health",
                "expect": protect.snapshot(minishop, "payment/app.py::health"),
            },
            {"id": "impact-scope", "description": "d", "kind": "impact_scope"},
        ],
    }
    cfile = tmp_path / "c.json"
    cfile.write_text(json.dumps(c))
    args = ["verify", str(cfile), "--repo", str(minishop), "--crossdep-db", str(tmp_path / "x.db")]
    assert cli.main(args) == 0
    (minishop / "gateway" / "nginx.conf").write_text("changed\n")
    (minishop / "payment" / "app.py").write_text((minishop / "payment" / "app.py").read_text().replace('"OK"', '"ok"'))
    assert cli.main(args) == 1
    out = capsys.readouterr().out
    assert "[FAIL] keep-health" in out and "[FAIL] impact-scope: web changed" in out


def test_context(sample_repo):
    ctx = gather(sample_repo)
    assert "textkit/slug.py" in ctx.files and "python -m pytest -q" in ctx.test_commands
    assert not any(f.startswith(".git/") for f in ctx.files) and "README" in ctx.render()


class _Capture(ClaudeBackend):
    def __init__(self, result):
        super().__init__(model="claude-test-model")
        self.result, self.opts = result, []

    def _run(self, prompt, options):  # no CLI, no network
        self.opts.append((prompt, options))
        return self.result, 0.12, "text"


def test_claude_backend_wires_options(sample_repo, tmp_path):
    db = tmp_path / "cd.db"
    db.write_text("")
    ctx = gather(sample_repo, crossdep_db=str(db))
    ctx.crossdep_bin = "/usr/local/bin/crossdep"
    b = _Capture({"structured": FAKE_CONTRACT, "error": None, "sid": "s1"})

    raw, cost = b.derive_contract("fix it", ctx)
    assert raw == FAKE_CONTRACT and cost == 0.12
    _, o = b.opts[-1]
    assert o.output_format["type"] == "json_schema"
    assert "Write" in o.disallowed_tools and "Bash" in o.disallowed_tools
    assert o.mcp_servers["crossdep"]["args"] == ["mcp", "--db", str(db)]
    assert "mcp__crossdep" in o.allowed_tools and o.model == "claude-test-model"
    assert o.cli_path is None

    stop, guard = object(), object()
    r = b.work("brief", Path(sample_repo), Hooks(stop=stop, guard=guard), 0.75)
    _, o = b.opts[-1]
    assert r.cost_usd == 0.12 and o.max_budget_usd == 0.75
    assert o.hooks["Stop"][0].hooks == [stop] and o.hooks["PreToolUse"][0].hooks == [guard]
    assert "Bash" in o.hooks["PreToolUse"][0].matcher
    assert o.permission_mode == "acceptEdits"

    b.result = {"structured": {"verdict": True, "reason": "fine"}, "error": None, "sid": "s2"}
    ok, why, _ = b.review("q?", Path(sample_repo), GoalContract.from_dict(FAKE_CONTRACT))
    assert ok and why == "fine"


def test_claude_backend_rejects_missing_structured_output(sample_repo):
    b = _Capture({"structured": None, "error": "error_max_turns", "sid": None})
    try:
        b.derive_contract("x", gather(sample_repo))
    except RuntimeError as exc:
        assert "error_max_turns" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_cli_path_from_env(monkeypatch):
    monkeypatch.setenv("SARATHI_CLAUDE_CLI", "/opt/claude/bin/claude")
    assert ClaudeBackend().cli_path == "/opt/claude/bin/claude"


def test_cli_show_dot(tmp_path, capsys):
    from sarathi.store import Store

    s = Store(tmp_path / "s.db")
    rid = s.create_run('fix "quoted" bug', "/r", 1.0)
    a = s.add_node(rid, "context", "Gather repo context")
    b = s.add_node(rid, "contract", 'Derive "the" contract', after=a)
    s.set_node(b, "failed", {"error": "x"})
    s.close()
    assert cli.main(["--db", str(tmp_path / "s.db"), "show", rid, "--dot"]) == 0
    dot = capsys.readouterr().out
    assert dot.startswith("digraph plan {") and 'Derive \\"the\\" contract' in dot and "#c5221f" in dot
    assert f'"{a}" -> "{b}";' in dot
