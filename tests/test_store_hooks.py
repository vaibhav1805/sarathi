import anyio

from sarathi.contract import Criterion, GoalContract
from sarathi.hooks import make_guard_hook, make_stop_hook
from sarathi.store import Store
from sarathi.verifier import Verifier


def test_store_graph_and_costs(tmp_path):
    s = Store(tmp_path / "s.db")
    rid = s.create_run("p", "/r", 1.0)
    a = s.add_node(rid, "context", "ctx")
    b = s.add_node(rid, "contract", "con", after=a)
    s.set_node(b, "done", {"x": 1})
    assert s.add_cost(rid, b, 0.25) == 0.25
    s.add_cost(rid, None, 0.5)
    s.log(rid, "note", "hello", b, {"k": "v"})
    assert [n.kind for n in s.nodes(rid)] == ["context", "contract"]
    assert s.nodes(rid)[1].detail == {"x": 1} and s.nodes(rid)[1].cost_usd == 0.25
    assert s.edges(rid) == [(a, b, "")]
    assert s.run(rid)["cost_usd"] == 0.75
    assert s.events(rid)[0]["message"] == "hello"
    assert "cap $1.00" in s.render(rid)
    s.set_run(rid, status="done", bogus="ignored")
    assert s.runs()[0]["status"] == "done"
    s.close()
    # The file persists and reopens.
    assert Store(tmp_path / "s.db").run(rid)["status"] == "done"


def _call(hook, data):
    return anyio.run(hook, data, None, None)


def test_stop_hook_blocks_until_pass_then_gives_up(tmp_path):
    flag = tmp_path / "done"
    contract = GoalContract(goal="g", criteria=[Criterion(id="flag", description="", kind="file_exists", path="done")])
    seen = []
    hook = make_stop_hook(Verifier(tmp_path), contract, max_blocks=2, on_report=lambda r, b: seen.append(b))
    out = _call(hook, {"hook_event_name": "Stop", "stop_hook_active": False})
    assert out["decision"] == "block" and "flag" in out["reason"]
    assert _call(hook, {})["decision"] == "block"
    assert _call(hook, {}) == {}  # out of retries: let it stop, commander re-plans
    assert seen == [True, True, False]
    flag.write_text("")
    hook2 = make_stop_hook(Verifier(tmp_path), contract)
    assert _call(hook2, {}) == {}


def _decision(out):
    return out.get("hookSpecificOutput", {}).get("permissionDecision")


def test_guard_hook(tmp_path):
    g = make_guard_hook(tmp_path, ["tests/test_a.py", "fixtures/"])
    deny = lambda tool, inp: _decision(_call(g, {"tool_name": tool, "tool_input": inp})) == "deny"  # noqa: E731
    assert deny("Edit", {"file_path": str(tmp_path / "tests/test_a.py")})
    assert deny("Write", {"file_path": "fixtures/x.json"})
    assert deny("Write", {"file_path": "/etc/hosts"})
    assert deny("Write", {"file_path": str(tmp_path / ".sarathi/state")})
    assert deny("Bash", {"command": "git push origin HEAD"})
    assert deny("Bash", {"command": "gh pr merge 1"})
    assert deny("Bash", {"command": "git reset --hard HEAD~1"})
    assert not deny("Edit", {"file_path": str(tmp_path / "src/app.py")})
    assert not deny("Bash", {"command": "python -m pytest -q"})
    assert not deny("Read", {"file_path": "/etc/hosts"})


def test_guard_hook_refuses_shell_reads_of_secrets(tmp_path):
    (tmp_path / "credentials").write_text("x")
    g = make_guard_hook(tmp_path, [])
    deny = lambda cmd: _decision(_call(g, {"tool_name": "Bash", "tool_input": {"command": cmd}})) == "deny"  # noqa: E731
    for cmd in [
        "cat .env",
        "source .env.local && pytest",
        "docker run --env-file=.env app",
        "grep -r key ~/.aws/",
        "less ~/.ssh/id_rsa",
        "cat config/prod.pem",
        "cat credentials",
        "terraform show terraform.tfstate",
        "printenv",
        "env | grep ANTHROPIC",
        "echo $ANTHROPIC_AUTH_TOKEN",
        "cat /proc/self/environ",
    ]:
        assert deny(cmd), cmd
    for cmd in [
        "python -m pytest -q",
        "cat .env.example",
        "env FOO=1 pytest",
        "echo $HOME",
        "export PATH=$PATH:/opt/bin",
        "pytest tests/test_secretfiles.py",
        "grep -F '$' app.py",
    ]:
        assert not deny(cmd), cmd
