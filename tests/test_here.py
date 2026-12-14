"""Assisted mode (/sarathi:here): the contract, the Stop-hook gate, the guard and the status line (#42)."""

import io
import json
import subprocess
from pathlib import Path

import pytest

from sarathi import cli, guard, here, livestatus
from sarathi.store import Store

CONTRACT = {
    "goal": "add adds",
    "services": [],
    "criteria": [
        {
            "id": "tests",
            "description": "add works",
            "kind": "command",
            "run": "python -c 'from m import add; assert add(2, 3) == 5'",
        }
    ],
    "waivers": [],
    "assumptions": ["only add changes"],
    "out_of_scope": [],
    "protected_paths": ["test_m.py", "k.py::keep"],
}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "home"))
    r = tmp_path / "repo"
    r.mkdir()
    (r / "m.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "test_m.py").write_text("from m import add\n")
    (r / "k.py").write_text("def keep():\n    return 1\n")
    subprocess.run(["git", "init", "-q"], cwd=r, check=True)
    return r


FOUND = "add is used by the billing job; it must keep its two-argument signature and return the sum of both."


def _researched(repo):
    """A task with research on record, which Sarathi asks for before it takes a contract."""
    here.begin(repo, "make add add")
    here.note(repo, "angles", "users: who calls add; risks: what breaks if it changes")
    for angle in ("users", "risks"):  # Sarathi's hook records each expert of the research council
        here.record(_agent(repo, "research-expert", f"ANGLE: {angle}. FINDINGS: add is called by billing."))
    here.note(repo, "research", FOUND)


def _agent(repo, who, said):
    """The PostToolUse event Claude Code sends when a subagent finishes."""
    return {
        "tool_name": "Task",
        "tool_input": {"subagent_type": f"sarathi:{who}"},
        "tool_response": {"content": [{"type": "text", "text": said}]},
        "cwd": str(repo),
    }


def _stop(r):
    return here.gate({"hook_event_name": "Stop", "cwd": str(r)})


def test_the_gate_holds_the_session_until_the_checks_pass(repo):
    _researched(repo)
    state = here.propose(repo, CONTRACT, prompt="fix add")
    assert state["status"] == "proposed" and state["mode"] == "assisted mode"
    ids = [c["id"] for c in state["contract"]["criteria"]]
    assert ids[0] == "tests" and any(i.startswith("keep-") for i in ids)  # protected function snapshotted
    assert _stop(repo) == {}  # not approved yet: the gate stays out of the way

    here.approve(repo)
    out = _stop(repo)
    assert out["decision"] == "block" and "1/2 blocking checks pass" in out["reason"] and "[FAIL] tests" in out["reason"]

    (repo / "m.py").write_text("def add(a, b):\n    return a + b\n")
    here.record({"tool_name": "Edit", "tool_input": {"file_path": str(repo / "m.py")}, "cwd": str(repo)})
    out = _stop(repo)  # the checks pass, but nobody has judged the product against the research yet
    assert out["decision"] == "block" and "product-reviewer" in out["reason"]
    here.record(_agent(repo, "product-reviewer", "VERDICT: object. Missing: the saving is never shown."))
    out = _stop(repo)
    assert out["decision"] == "block" and "did not approve" in out["reason"] and "never shown" in out["reason"]
    here.record(_agent(repo, "product-reviewer", "VERDICT: approve. Every requirement is met."))
    here.record({"tool_name": "Edit", "tool_input": {"file_path": str(repo / "m.py")}, "cwd": str(repo)})
    assert _stop(repo)["decision"] == "block"  # the files changed after that review: it has to run again
    here.record(_agent(repo, "product-reviewer", "VERDICT: approve. Every requirement is met."))
    out = _stop(repo)
    assert "decision" not in out and "all 2 blocking checks pass" in out["systemMessage"]
    assert here.load(repo)["status"] == "passed"
    assert _stop(repo) == {}  # done: later turns end freely


def test_changing_a_protected_function_fails_the_gate(repo):
    _researched(repo)
    here.propose(repo, CONTRACT)
    here.approve(repo)
    (repo / "m.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "k.py").write_text("def keep():\n    return 2\n")
    out = _stop(repo)
    assert out["decision"] == "block" and "protected" in out["reason"]


def test_the_gate_lets_go_after_too_many_blocks(repo):
    _researched(repo)
    here.propose(repo, CONTRACT)
    here.approve(repo)
    for _ in range(here.MAX_BLOCKS):
        assert _stop(repo)["decision"] == "block"
    out = _stop(repo)
    assert "decision" not in out and "letting the session stop" in out["systemMessage"]
    assert here.load(repo)["status"] == "stuck"


def test_a_contract_that_can_never_pass_is_refused(repo):
    bad = {**CONTRACT, "criteria": [{**CONTRACT["criteria"][0], "run": "grep -E 'foo$(' m.py"}]}
    with pytest.raises(here.HereError):
        here.propose(repo, bad)
    with pytest.raises(here.HereError):
        here.approve(repo)  # nothing is waiting


def test_the_agent_cannot_approve_or_end_its_own_contract_or_touch_protected_files(repo):
    _researched(repo)
    here.propose(repo, CONTRACT)
    for cmd in ("sarathi here approve", "cd x && sarathi here stop", "python -m sarathi here reject"):
        assert guard.check({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(repo)}), cmd
    kept = str(here.state_path(repo))
    assert guard.check({"tool_name": "Write", "tool_input": {"file_path": kept}, "cwd": str(repo)})
    assert guard.check({"tool_name": "Bash", "tool_input": {"command": f"cat > {kept}"}, "cwd": str(repo)})
    assert guard.check({"tool_name": "Bash", "tool_input": {"command": "sarathi here status"}, "cwd": str(repo)}) is None

    edit = {"tool_name": "Edit", "tool_input": {"file_path": "test_m.py"}, "cwd": str(repo)}
    assert guard.check(edit) is None  # only once the person has approved
    here.approve(repo)
    assert "protected" in guard.check(edit)
    assert guard.check({**edit, "tool_input": {"file_path": str(repo / "m.py")}}) is None


def test_status_line_for_assisted_mode_and_for_a_run(repo, tmp_path):
    _researched(repo)
    here.propose(repo, CONTRACT)
    assert livestatus.line(livestatus.for_repo(repo)) == "sarathi:here · approval · 0/2 checks"
    here.stop(repo)

    db = tmp_path / "state.db"
    store = Store(db)
    rid = store.create_run("fix add", str(repo), 200.0)
    store.add_node(rid, "implement", "Worker attempt 2", attempt=2)
    v = store.add_node(rid, "verify", "Check", attempt=2)
    results = [{"id": "a", "passed": True, "blocking": True}, {"id": "b", "passed": False, "blocking": True}]
    store.set_node(v, "failed", {"results": results})
    store.add_cost(rid, v, 14.2)
    store.log(rid, "warning", "something to see")
    store.close()
    st = livestatus.for_repo(repo / "sub", db=str(db))
    assert st["source"] == "run" and st["alerts"][0]["message"] == "something to see"
    assert livestatus.line(st) == "sarathi · verify · try 2 · $14.20/$200 · 1/2 checks"


def test_notices_are_only_what_is_new(repo, tmp_path, capsys):
    db = tmp_path / "state.db"
    store = Store(db)
    rid = store.create_run("fix add", str(repo), 200.0)
    store.add_node(rid, "implement", "Worker attempt 1", attempt=1)
    store.log(rid, "council", "scope seat blocks: no test for the empty list")
    store.close()
    st = livestatus.for_repo(repo, db=str(db))
    assert livestatus.notices(st, None) == []  # a session's first look replays nothing
    assert livestatus.notices(st, 0) == ["sarathi council: scope seat blocks: no test for the empty list"]
    later = st["alerts"][0]["ts"]
    assert livestatus.notices(st, later) == []

    store = Store(db)
    store.set_run(rid, status="over_budget")
    store.close()
    st = livestatus.for_repo(repo, db=str(db))
    assert livestatus.notices(st, later) == ["sarathi stopped: the budget ran out"]
    many = {**st, "alerts": [{"kind": "warning", "message": str(i), "ts": later + 1} for i in range(9)]}
    assert len(livestatus.notices(many, later)) == livestatus.MAX_NOTICES

    assert cli.main(["--db", str(db), "status", "--repo", str(repo), "--json", "--since", str(later)]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["line"].startswith("sarathi · over_budget") and body["notices"] and body["now"] > later


def test_statusline_command_reads_claude_codes_json(repo, monkeypatch, capsys):
    _researched(repo)
    here.propose(repo, CONTRACT)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"workspace": {"current_dir": str(repo)}})))
    assert cli.main(["statusline"]) == 0
    assert capsys.readouterr().out.strip() == "sarathi:here · approval · 0/2 checks"
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    cli.main(["statusline"])  # never fails the prompt


def test_cli_here_round_trip(repo, tmp_path, capsys, monkeypatch):
    path = tmp_path / "c.json"
    path.write_text(json.dumps(CONTRACT))
    assert cli.main(["here", "propose", str(path), "--repo", str(repo)]) == 1  # research comes first
    assert "research comes first" in capsys.readouterr().err
    _researched(repo)
    assert cli.main(["here", "propose", str(path), "--repo", str(repo)]) == 0
    assert "! sarathi here approve" in capsys.readouterr().out
    monkeypatch.chdir(repo)
    assert cli.main(["here", "approve"]) == 0
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["status"] == "approved"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cwd": str(repo)})))
    assert cli.main(["here", "gate"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "block"


def test_audit_lists_a_runs_activity_in_time_order(repo, tmp_path, capsys):
    db = tmp_path / "state.db"
    store = Store(db)
    rid = store.create_run("fix add", str(repo), 10.0)
    store.log(rid, "run", "started")
    imp = store.add_node(rid, "implement", "Worker", attempt=1)
    store.add_cost(rid, imp, 2.5)
    store.set_node(imp, "done")
    v = store.add_node(rid, "verify", "Check", attempt=1)
    results = [{"id": "a", "passed": True, "blocking": True}, {"id": "b", "passed": False, "blocking": False}]
    store.set_node(v, "failed", {"results": results})
    store.log(rid, "council", "scope seat approves\nsecond line", v)
    store.close()

    st = livestatus.for_repo(repo, db=str(db))
    got = livestatus.audit(st, repo, db=str(db))
    texts = [r["text"] for r in got["rows"]]
    assert got["left_usd"] == 7.5
    assert texts[0] == "started" and "implement (try 1) started: Worker" in texts
    assert "model call $2.5000" in texts and "implement (try 1) done · $2.50" in texts
    assert "PASS a" in texts and "FAIL b (advisory)" in texts
    assert "scope seat approves" in texts and "second line" in texts  # a verdict keeps its lines
    assert [r["ts"] for r in got["rows"]] == sorted(r["ts"] for r in got["rows"])
    assert next(r for r in got["rows"] if r["text"].startswith("model call"))["stage"] == "implement"

    assert cli.main(["--db", str(db), "status", "--repo", str(repo), "--json", "--audit"]) == 0
    assert json.loads(capsys.readouterr().out)["audit"]["rows"]
    assert cli.main(["--db", str(db), "status", "--repo", str(repo), "--json"]) == 0
    assert "audit" not in json.loads(capsys.readouterr().out)  # only when asked


def test_audit_for_assisted_mode_shows_the_contract_and_your_decision(repo):
    assert livestatus.audit(None, repo) == {"rows": [], "left_usd": None}
    _researched(repo)
    here.propose(repo, CONTRACT)
    here.approve(repo)
    got = livestatus.audit(livestatus.for_repo(repo), repo)
    assert [r["text"] for r in got["rows"]][-2:] == ["contract proposed: 2 check(s), 2 blocking", "contract approved by you"]


def test_assisted_mode_is_on_record_from_the_first_step(repo, capsys):
    assert cli.main(["here", "begin", "--repo", str(repo), "--prompt", "make add add"]) == 0
    st = livestatus.for_repo(repo)
    assert livestatus.line(st) == "sarathi:here · shaping"  # shown before any contract exists
    assert cli.main(["here", "note", "--repo", str(repo), "design", "keep   add's\nsignature"]) == 0
    with pytest.raises(here.HereError, match="research comes first"):
        here.propose(repo, CONTRACT)  # no research on record yet
    here.note(repo, "research", "done")  # too short to carry findings
    with pytest.raises(here.HereError, match="research comes first"):
        here.propose(repo, CONTRACT)
    here.note(repo, "research", FOUND)
    with pytest.raises(here.HereError, match="angles"):
        here.propose(repo, CONTRACT)  # findings alone are not enough: no angles, no council of experts
    here.note(repo, "angles", "users: who calls add; risks: what breaks")
    here.record(_agent(repo, "research-expert", "ANGLE: users. FINDINGS: billing calls add."))
    with pytest.raises(here.HereError, match="1 on record"):
        here.propose(repo, CONTRACT)  # one expert is not a council
    here.record(_agent(repo, "research-expert", "ANGLE: risks. FINDINGS: a sign flip breaks invoices."))
    here.propose(repo, CONTRACT, prompt="make add add")  # the same task: the log carries over
    here.approve(repo)
    here.gate({"cwd": str(repo)})  # add still subtracts, so the check fails
    rows = livestatus.audit(livestatus.for_repo(repo), repo)["rows"]
    texts = [r["text"] for r in rows]
    assert texts[:9] == [
        "task began: make add add",
        "design: keep add's signature",
        "research: done",
        "research: " + FOUND,
        "angles: users: who calls add; risks: what breaks",
        "expert: ANGLE: users. FINDINGS: billing calls add.",
        "expert: ANGLE: risks. FINDINGS: a sign flip breaks invoices.",
        "contract proposed: 2 check(s), 2 blocking",
        "contract approved by you",
    ]
    assert "Stop hook ran the checks (try 1): 1/2 pass" in texts and "FAIL tests" in texts
    assert (
        rows[1]["kind"] == "note" and rows[5]["kind"] == "research" and rows[8]["kind"] == "gate"
    )  # the session's words are marked as its own
    assert [r["ts"] for r in rows] == sorted(r["ts"] for r in rows)

    with pytest.raises(here.HereError):
        here.begin(repo)  # an approved contract stays open until the person ends it
    here.stop(repo)
    assert here.begin(repo, "next task")["log"][0]["text"] == "task began: next task"  # a new task starts a new log


def test_the_contract_format_comes_from_a_command_not_from_sarathis_source(repo, capsys):
    assert cli.main(["here", "schema"]) == 0
    out = capsys.readouterr().out
    assert '"criteria"' in out and '"protected_paths"' in out and "sarathi here propose" in out
    _researched(repo)
    with pytest.raises(here.HereError, match="unguarded"):  # it protects a test, which must exist
        here.propose(repo, here.EXAMPLE)
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_slugify.py").write_text("def test_spaces():\n    assert True\n")
    here.propose(repo, here.EXAMPLE)  # the example it prints is itself a contract Sarathi accepts
    for cmd in ("sarathi here begin --prompt x", "sarathi here note design 'y'", "sarathi here schema"):
        assert guard.check({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(repo)}) is None
    blocked = {"tool_name": "Bash", "tool_input": {"command": "sarathi here approve"}, "cwd": str(repo)}
    assert guard.check(blocked) is not None
    skill = (Path(__file__).parent.parent / "plugin" / "skills" / "here" / "SKILL.md").read_text()
    assert "sarathi here schema" in skill and "sarathi here begin" in skill and "sarathi here note" in skill


def test_a_waiting_run_shows_what_it_did_to_get_its_contract(repo, tmp_path):
    from sarathi import jobs

    db = tmp_path / "state.db"
    store = Store(db)
    rid = store.create_run("add subtract", str(repo), 10.0)
    n = store.add_node(rid, "contract", "Derive the goal contract")
    store.add_cost(rid, n, 1.36)
    store.close()
    job = jobs.new("add subtract", str(repo), budget_usd=10.0, db=str(db))
    job.run_id = rid
    jobs.offer_contract(job, "{}", "# contract")
    texts = [r["text"] for r in livestatus.audit(livestatus.for_repo(repo), repo)["rows"]]
    assert "contract started: Derive the goal contract" in texts and "model call $1.3600" in texts
    assert texts[-1] == "waiting for your approval"


def test_a_run_waiting_for_approval_shows_what_it_already_spent(repo, tmp_path):
    from sarathi import jobs

    db = tmp_path / "state.db"
    store = Store(db)
    rid = store.create_run("add subtract", str(repo), 10.0)
    n = store.add_node(rid, "contract", "Derive the goal contract")
    store.add_cost(rid, n, 1.36)  # the contract is derived, and paid for, before the person is asked
    store.close()
    job = jobs.new("add subtract", str(repo), budget_usd=10.0, db=str(db))
    job.run_id = rid
    jobs.offer_contract(job, "{}", "# contract")
    st = livestatus.for_repo(repo, db=str(db))
    assert st["source"] == "job" and st["budget_usd"] == 10.0
    assert livestatus.line(st) == "sarathi · approval · $1.36/$10"


def test_files_changed_and_reviewer_verdicts_go_on_the_log(repo):
    _researched(repo)
    here.propose(repo, CONTRACT)
    here.approve(repo)
    edit = {"tool_name": "Edit", "tool_input": {"file_path": str(repo / "m.py")}, "cwd": str(repo)}
    here.record(edit)
    here.record({**edit, "tool_input": {"file_path": "/tmp/contract.json"}})  # outside the repo: not the task's change
    said = {"content": [{"type": "text", "text": "Approves.\nNo test was weakened."}]}
    task = {"tool_name": "Task", "tool_input": {"subagent_type": "sarathi:council-tests"}, "tool_response": said}
    here.record({**task, "cwd": str(repo)})
    here.record({**task, "tool_input": {"subagent_type": "Explore"}, "cwd": str(repo)})  # not a reviewer
    rows = livestatus.audit(livestatus.for_repo(repo), repo)["rows"]
    kinds = [(r["kind"], r["text"]) for r in rows[-2:]]
    assert kinds == [("file", "file changed: m.py (Edit)"), ("review", "council-tests: Approves. No test was weakened.")]

    forged = {"tool_name": "Bash", "tool_input": {"command": "echo '{}' | sarathi here record"}, "cwd": str(repo)}
    assert guard.check(forged) is not None  # only the hook writes these rows, never the session itself
    hooks = json.loads((Path(__file__).parent.parent / "plugin" / "hooks" / "hooks.json").read_text())["hooks"]
    assert hooks["PostToolUse"][0]["hooks"][0]["command"] == "sarathi here record"


def test_a_run_logs_each_file_the_worker_changed_once(repo, tmp_path):
    from types import SimpleNamespace

    from sarathi.commander import Commander

    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=repo, check=True)
    db = tmp_path / "state.db"
    store = Store(db)
    rid = store.create_run("fix add", str(repo), 10.0)
    n = store.add_node(rid, "implement", "Worker", attempt=1)
    (repo / "m.py").write_text("def add(a, b):\n    return a + b\n")
    me = SimpleNamespace(store=store)
    seen = Commander._log_changed_files(me, rid, n, repo, set())
    (repo / "new.py").write_text("x = 1\n")
    seen = Commander._log_changed_files(me, rid, n, repo, seen)  # a second attempt lists only what is new
    store.close()
    rows = livestatus.audit(livestatus.for_repo(repo, db=str(db)), repo, db=str(db))["rows"]
    assert [r["text"] for r in rows if r["kind"] == "file"] == ["file changed: m.py", "file changed: new.py"]


def test_the_audit_says_what_each_stage_found_and_gives_every_row_a_tone(repo, tmp_path):
    db = tmp_path / "state.db"
    store = Store(db)
    rid = store.create_run("build it", str(repo), 10.0)

    def stage(kind, detail, status="done"):
        n = store.add_node(rid, kind, kind)
        store.set_node(n, status, detail)
        return n

    stage("discover", {"terms": ["cart"], "items": [{"ref": "cart.py", "why": "mentions cart"}]})
    stage("explore", {"mcp_servers": [{"name": "jira"}], "local_tools": ["gh"], "items": [{"ref": "PR 9", "why": "same area"}]})
    stage("relevance", {"kept": 1, "dropped": [{"ref": "old.py"}]})
    r = stage("research", {"summary": "A discount for returning customers.", "requirements": ["guests never get it"],
                           "open_questions": ["do refunds count?"]})  # fmt: skip
    store.log(rid, "research", "expert on users (a marketer): one paid order counts", r)
    stage("design", {"approach": "a discount step in cart.py", "files": ["cart.py"], "risks": ["rounding"]})
    stage("contract", {"goal": "g", "criteria": [{"id": "a", "description": "works", "blocking": True}]})
    seats = [{"lens": "product", "verdict": "object", "reason": "the saving is never shown", "findings": [], "added": []}]
    c = stage("council", {"stage": "change", "seats": seats}, "failed")
    store.log(rid, "council", "council (change gate, 1 seat):\n  product: objects", c)
    stage("implement", {"summary": "added the step", "error": "ran out of budget"}, "failed")
    stage("deliver", {"note": "committed 1 file(s) on sarathi/x"})
    store.close()

    rows = livestatus.audit(livestatus.for_repo(repo, db=str(db)), repo, db=str(db))["rows"]
    tone = {r["text"]: r["tone"] for r in rows}
    for text, want in {
        "discovered: cart.py (mentions cart)": "info",
        "explored: MCP servers jira; local tools gh": "info",
        "explored: PR 9: same area": "info",
        "relevance: kept 1, dropped 1": "info",
        "researched: A discount for returning customers.": "info",
        "requirement: guests never get it": "info",
        "left open: do refunds count?": "warn",
        "expert on users (a marketer): one paid order counts": "info",
        "design: a discount step in cart.py": "info",
        "risk: rounding": "warn",
        "contract: 1 check(s), 1 blocking": "info",
        "product reviewer: object. the saving is never shown": "bad",
        "worker says: added the step": "info",
        "error: ran out of budget": "bad",
        "delivered: committed 1 file(s) on sarathi/x": "ok",
        "council failed": "bad",
        "research started: research": "head",
    }.items():
        assert tone.get(text) == want, (text, tone.get(text))
    assert not any(r["text"].startswith("council (") for r in rows)  # the seats' own rows say it in full
    assert all(r.get("tone") for r in rows)

    _researched(repo)  # assisted mode: the same tones, from the task's own log
    here.propose(repo, CONTRACT)
    here.approve(repo)
    here.record(_agent(repo, "product-reviewer", "VERDICT: object. Missing: the saving."))
    got = {r["kind"]: (r["tone"], r["stage"]) for r in livestatus.audit(livestatus.for_repo(repo), repo)["rows"]}
    assert got["task"] == ("head", "task") and got["note"] == ("note", "research") and got["research"] == ("info", "research")
    assert got["gate"] == ("ok", "gate") and got["review"] == ("bad", "review")
