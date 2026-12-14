"""Runs started from Claude Code: jobs, the person's approval, the MCP server and the guard hook. No model."""

import io
import json
import os
import threading
import time

import pytest
from demo import FAKE_CONTRACT, PROMPT, step_partial, step_right

from sarathi import cli, guard, jobs, mcp_server
from sarathi.backends import FakeBackend


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CROSSDEP_DB", raising=False)
    return tmp_path / "state"


def _offered(repo, text='{"goal": "g"}'):
    job = jobs.new("fix it", str(repo))
    jobs.offer_contract(job, text, "# contract\n- check one")
    return jobs.load(job.id)


# ----------------------------------------------------------------------------- jobs


def test_decision_is_bound_to_the_offered_contract(tmp_path):
    job = _offered(tmp_path)
    assert job.status == jobs.WAITING and job.contract_text().startswith("# contract")
    jobs.decide(job.id, True, by="test")
    assert jobs.wait_for_decision(job, timeout=2, poll=0.01) is True
    assert jobs.load(job.id).status == "running" and jobs.load(job.id).approved_by == "test"


def test_changed_contract_cannot_be_approved(tmp_path):
    job = _offered(tmp_path)
    (job.dir / "contract.json").write_text('{"goal": "something else"}')
    with pytest.raises(ValueError, match="changed after it was offered"):
        jobs.decide(job.id, True, by="test")


def test_an_approval_for_another_contract_does_not_start_work(tmp_path):
    job = _offered(tmp_path)
    (job.dir / "approval.json").write_text(json.dumps({"approve": True, "contract_sha256": "0" * 64}))
    assert jobs.wait_for_decision(job, timeout=2, poll=0.01) is False
    assert jobs.load(job.id).status == "rejected"


def test_unanswered_contract_expires(tmp_path):
    job = _offered(tmp_path)
    assert jobs.wait_for_decision(job, timeout=0.05, poll=0.01) is False
    assert jobs.load(job.id).status == "expired"


def test_job_ids_cannot_leave_the_jobs_folder():
    for bad in ("../x", ".hidden", "", "a/b"):
        with pytest.raises(KeyError):
            jobs.load(bad)


def test_a_dead_background_run_shows_as_failed(tmp_path):
    job = jobs.new("t", str(tmp_path))
    job.status, job.pid = "deriving", 2**22 + 12345  # no such process
    job.save()
    assert jobs.load(job.id).status == "failed"


# ----------------------------------------------------------------------------- approval stays with the person


def test_cli_approve_needs_a_terminal(tmp_path, monkeypatch, capsys):
    job = _offered(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    assert cli.main(["approve", job.id]) == 2
    assert "needs a terminal" in capsys.readouterr().err
    assert not (job.dir / "approval.json").exists()


@pytest.mark.parametrize(
    "event",
    [
        {"tool_name": "Bash", "tool_input": {"command": "sarathi approve 1212-101010-ab12"}},
        {"tool_name": "Bash", "tool_input": {"command": "cd x && python -m sarathi approve 1212"}},
        {"tool_name": "Bash", "tool_input": {"command": "echo '{}' > ~/.local/state/sarathi/jobs/x/approval.json"}},
        {"tool_name": "Write", "tool_input": {"file_path": "/h/.local/state/sarathi/jobs/x/approval.json"}},
    ],
)
def test_guard_denies_the_agent_approving(event):
    assert guard.check(event) == guard.REASON


@pytest.mark.parametrize(
    "event",
    [
        {"tool_name": "Bash", "tool_input": {"command": "sarathi jobs"}},
        {"tool_name": "Bash", "tool_input": {"command": "git commit -m 'approve the design'"}},
        {"tool_name": "Write", "tool_input": {"file_path": "src/approval.py"}},
    ],
)
def test_guard_lets_other_calls_through(event):
    assert guard.check(event) is None


def test_guard_hook_output(monkeypatch, capsys):
    ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "sarathi approve x"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(ev)))
    assert cli.main(["guard-approval"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


# ----------------------------------------------------------------------------- background run


def _run_job_in_thread(job, tmp_path, monkeypatch, fb):
    monkeypatch.setattr(cli, "_backend", lambda args: fb)
    argv = ["--db", str(tmp_path / "s.db"), "run", job.prompt, "--repo", job.repo, "--job", job.id, "--approval-timeout", "20"]
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("rc", cli.main(argv)))
    t.start()
    return t, box


def _wait_status(job_id, statuses, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        j = jobs.load(job_id)
        if j.status in statuses:
            return j
        time.sleep(0.05)
    raise AssertionError(f"job stayed {jobs.load(job_id).status}")


def test_background_run_waits_for_approval_then_works(sample_repo, tmp_path, monkeypatch):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right])
    job = jobs.new(PROMPT, str(sample_repo), db=str(tmp_path / "s.db"))
    t, box = _run_job_in_thread(job, tmp_path, monkeypatch, fb)
    waiting = _wait_status(job.id, {jobs.WAITING})
    assert fb.calls.count("work") == 0  # nothing touched before the person says yes
    assert "accents-fixed" in waiting.contract_text() and waiting.run_id
    assert waiting.cost_usd > 0  # what the contract cost is on the job while it waits
    jobs.decide(job.id, True, by="test")
    t.join(60)
    done = jobs.load(job.id)
    assert box["rc"] == 0 and done.status == "done" and done.delivery and done.cost_usd > 0
    assert fb.calls.count("work") >= 1


def test_rejected_contract_does_no_work(sample_repo, tmp_path, monkeypatch):
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right])
    job = jobs.new(PROMPT, str(sample_repo), db=str(tmp_path / "s.db"))
    t, box = _run_job_in_thread(job, tmp_path, monkeypatch, fb)
    _wait_status(job.id, {jobs.WAITING})
    jobs.decide(job.id, False, by="test")
    t.join(60)
    assert jobs.load(job.id).status == "rejected" and fb.calls.count("work") == 0


# ----------------------------------------------------------------------------- MCP server


def _fake_spawn(job):
    """Stands in for the background process: offers a contract shortly after starting."""

    def child():
        time.sleep(0.1)
        j = jobs.load(job.id)
        j.status = "deriving"
        j.save()
        time.sleep(0.1)
        jobs.offer_contract(jobs.load(job.id), '{"goal": "g"}', "Goal: g\n- [command] tests pass")

    threading.Thread(target=child, daemon=True).start()
    return job


def _server(elicit=True, answer=None):
    srv = mcp_server.Server(io.StringIO(), io.StringIO(), db="x.db", spawn=_fake_spawn, poll=0.02)
    caps = {"elicitation": {}} if elicit else {}
    srv.handle("initialize", {"protocolVersion": "2025-06-18", "capabilities": caps})
    asked = []
    if answer is not None:

        def request(method, params, timeout):
            asked.append((method, params))
            return answer

        srv.request = request
    return srv, asked


def _call(srv, name, **args):
    res = srv.handle("tools/call", {"name": name, "arguments": args})
    return res["content"][0]["text"], res["isError"]


def test_handshake_and_tools():
    srv, _ = _server()
    init = srv.handle("initialize", {"protocolVersion": "1999-01-01", "capabilities": {}})
    assert init["protocolVersion"] == mcp_server.PROTOCOLS[0] and init["serverInfo"]["name"] == "sarathi"
    names = {t["name"] for t in srv.handle("tools/list", {})["tools"]}
    assert names == {"start_run", "approve_contract", "run_status", "list_runs", "stop_run"}


def test_start_run_asks_the_person_and_records_their_yes(sample_repo):
    srv, asked = _server(answer={"action": "accept", "content": {"decision": "approve"}})
    text, err = _call(srv, "start_run", task="fix slugs", repo=str(sample_repo), budget_usd=2)
    assert not err and "approved" in text
    (method, params) = asked[0]
    assert method == "elicitation/create" and "fix slugs" in params["message"] and "$2" in params["message"]
    assert params["requestedSchema"]["properties"]["decision"]["enum"] == ["approve", "reject"]
    job = jobs.all_jobs()[0]
    rec = json.loads((job.dir / "approval.json").read_text())
    assert rec["approve"] is True and rec["by"] == "Claude Code approval dialog"


def test_start_run_records_a_no(sample_repo):
    srv, _ = _server(answer={"action": "decline"})
    text, _ = _call(srv, "start_run", task="t", repo=str(sample_repo))
    assert "rejected" in text
    assert json.loads((jobs.all_jobs()[0].dir / "approval.json").read_text())["approve"] is False


def test_closing_the_dialog_leaves_the_run_waiting(sample_repo):
    srv, _ = _server(answer={"action": "cancel"})
    text, _ = _call(srv, "start_run", task="t", repo=str(sample_repo))
    job = jobs.all_jobs()[0]
    assert "still waits" in text and not (job.dir / "approval.json").exists()
    srv.request = lambda m, p, t: {"action": "accept", "content": {"decision": "approve"}}
    text, _ = _call(srv, "approve_contract", job_id=job.id)
    assert "approved" in text


def test_without_dialogs_the_person_approves_in_a_terminal(sample_repo):
    srv, asked = _server(elicit=False, answer={"action": "accept", "content": {"decision": "approve"}})
    text, _ = _call(srv, "start_run", task="t", repo=str(sample_repo))
    job = jobs.all_jobs()[0]
    assert f"sarathi approve {job.id}" in text and "tests pass" in text
    assert asked == [] and not (job.dir / "approval.json").exists()


def test_start_run_needs_one_repo(tmp_path, monkeypatch):
    srv, _ = _server()
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    text, err = _call(srv, "start_run", task="t", repo=str(tmp_path))
    assert err and "not a git repo" in text


def test_status_list_and_stop(sample_repo):
    srv, _ = _server(answer={"action": "cancel"})
    _call(srv, "start_run", task="the task", repo=str(sample_repo))
    job = jobs.all_jobs()[0]
    text, _ = _call(srv, "run_status", job_id=job.id)
    assert "awaiting_approval" in text and "approve_contract" in text
    assert job.id in _call(srv, "list_runs")[0]
    assert "stopped" in _call(srv, "stop_run", job_id=job.id)[0]
    text, err = _call(srv, "run_status", job_id="nope")
    assert err and "no job" in text


def test_stdio_round_trip_with_a_dialog(sample_repo):
    """The real transport: the server asks the client mid-call and keeps reading meanwhile."""
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    cin, sin = os.fdopen(w_in, "w"), os.fdopen(r_in)
    sout, cout = os.fdopen(w_out, "w"), os.fdopen(r_out)
    srv = mcp_server.Server(sin, sout, db="x.db", spawn=_fake_spawn, poll=0.02)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    def send(msg):
        cin.write(json.dumps(msg) + "\n")
        cin.flush()

    def recv():
        return json.loads(cout.readline())

    init = {"protocolVersion": "2025-06-18", "capabilities": {"elicitation": {}}}
    send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init})
    assert recv()["result"]["serverInfo"]["name"] == "sarathi"
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    args = {"task": "t", "repo": str(sample_repo)}
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "start_run", "arguments": args}})
    ask = recv()
    assert ask["method"] == "elicitation/create"
    send({"jsonrpc": "2.0", "id": 3, "method": "ping"})  # still answering while the dialog is open
    assert recv() == {"jsonrpc": "2.0", "id": 3, "result": {}}
    send({"jsonrpc": "2.0", "id": ask["id"], "result": {"action": "accept", "content": {"decision": "approve"}}})
    res = recv()
    assert res["id"] == 2 and "approved" in res["result"]["content"][0]["text"]
    cin.close()
    th.join(5)


def test_start_run_from_a_ticket(sample_repo):
    srv, asked = _server(answer={"action": "accept", "content": {"decision": "approve"}})
    text, err = _call(srv, "start_run", issue="acme/shop#42", repo=str(sample_repo))
    assert not err and "approved" in text
    assert "Ticket: acme/shop#42" in asked[0][1]["message"]
    assert jobs.all_jobs()[0].issue == "acme/shop#42"
    text, err = _call(srv, "start_run", repo=str(sample_repo))
    assert err and "give a task" in text


def test_spawn_passes_the_ticket_on(tmp_path, monkeypatch):
    seen = {}

    class P:
        pid = 4242

    monkeypatch.setattr(jobs.subprocess, "Popen", lambda cmd, **k: seen.setdefault("cmd", cmd) and P())
    job = jobs.spawn(jobs.new("", str(tmp_path), issue="SHOP-1", open_pr=True))
    cmd = seen["cmd"]
    assert cmd[cmd.index("--issue") + 1] == "SHOP-1" and "--pr" in cmd and cmd[cmd.index("--job") + 1] == job.id
    assert jobs.load(job.id).pid == 4242


def _waiting_job_with_spend(repo, tmp_path, usd=6.79):
    """A job waiting for approval whose run has already spent money (contract, research, council)."""
    from sarathi.store import Store

    db = str(tmp_path / "state.db")
    store = Store(db)
    rid = store.create_run("build gitsplit", str(repo), 200.0)
    n = store.add_node(rid, "contract", "Derive the contract")
    store.add_cost(rid, n, usd)
    job = _offered(repo)
    job.run_id, job.db = rid, db
    job.save()
    return job


def test_the_job_list_shows_what_a_waiting_job_has_spent(tmp_path, capsys):
    job = _waiting_job_with_spend(tmp_path, tmp_path)
    assert job.status == jobs.WAITING and job.cost_usd == 0.0  # the job record is written in full only at the end
    assert jobs.spent(job) == pytest.approx(6.79)
    assert cli.main(["jobs"]) == 0
    assert "$6.7900" in capsys.readouterr().out


def test_the_mcp_job_list_and_status_show_what_a_waiting_job_has_spent(tmp_path):
    job = _waiting_job_with_spend(tmp_path, tmp_path)
    srv, _ = _server()
    assert "$6.79" in _call(srv, "list_runs")[0]
    assert "Cost so far: $6.7900" in _call(srv, "run_status", job_id=job.id)[0]
