"""Learning mode in assisted mode (/sarathi:here): the session is on record as a run, so the retro can read it,
the project's accepted lessons are shown before planning, and the retro runs when the task ends."""

import json
import subprocess

import pytest

from sarathi import cli, here, lessons, retro
from sarathi.config import default_db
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
    "protected_paths": ["test_m.py"],
}
FOUND = "add is used by the billing job; it must keep its two-argument signature and return the sum of both."


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "home"))
    r = tmp_path / "repo"
    r.mkdir()
    (r / "m.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "test_m.py").write_text("from m import add\n")
    subprocess.run(["git", "init", "-q"], cwd=r, check=True)
    return r


def _agent(repo, who, said):
    return {
        "tool_name": "Task",
        "tool_input": {"subagent_type": f"sarathi:{who}"},
        "tool_response": {"content": [{"type": "text", "text": said}]},
        "cwd": str(repo),
    }


def _researched(repo):
    here.begin(repo, "make add add")
    here.note(repo, "angles", "users: who calls add; risks: what breaks if it changes")
    for angle in ("users", "risks"):
        here.record(_agent(repo, "research-expert", f"ANGLE: {angle}. FINDINGS: add is called by billing."))
    here.note(repo, "research", FOUND)


def _stop(r):
    return here.gate({"hook_event_name": "Stop", "cwd": str(r)})


def _run(repo):
    state = here.load(repo)
    store = Store(state.get("db") or default_db())
    return store, state["run_id"]


def test_a_here_session_is_recorded_as_a_run_the_retro_can_read(repo):
    _researched(repo)
    here.propose(repo, CONTRACT, prompt="make add add")
    here.approve(repo)
    assert _stop(repo)["decision"] == "block"  # add still subtracts
    (repo / "m.py").write_text("def add(a, b):\n    return a + b\n")
    here.record({"tool_name": "Edit", "tool_input": {"file_path": str(repo / "m.py")}, "cwd": str(repo)})
    here.record(_agent(repo, "product-reviewer", "VERDICT: approve. Every requirement is met."))
    assert "decision" not in _stop(repo)

    store, rid = _run(repo)
    run = store.run(rid)
    assert run["prompt"] == "make add add" and run["repo"] == str(repo.resolve()) and run["status"] == "passed"
    assert [c["id"] for c in json.loads(run["contract_json"])["criteria"]][0] == "tests"
    kinds = [n.kind for n in store.nodes(rid)]
    assert kinds.count("research") == 2 and "contract" in kinds and "implement" in kinds
    verifies = [n for n in store.nodes(rid) if n.kind == "verify"]
    assert [n.status for n in verifies] == ["failed", "done"]
    assert any(r["id"] == "tests" and not r["passed"] for r in verifies[0].detail["results"])
    council = [n for n in store.nodes(rid) if n.kind == "council"]
    assert council and council[0].detail["seats"][0]["lens"] == "product-reviewer"
    assert next(n for n in store.nodes(rid) if n.kind == "implement").status == "done"
    started = [e for e in store.events(rid) if e["kind"] == "run" and e["message"] == "started"]
    assert json.loads(started[0]["data_json"])["flags"] == {"assisted": True}
    assert any(e["kind"] == "file" for e in store.events(rid))
    # the retro read it when the task passed: a clean session has nothing to teach
    assert retro.view(store, rid).criteria()[0]["id"] == "tests"
    done = [n for n in store.nodes(rid) if n.kind == "retro"]
    assert done and done[0].detail["findings"] == []


def test_the_retro_runs_when_the_task_ends_and_finds_a_check_that_could_not_run(repo):
    _researched(repo)
    broken = {**CONTRACT, "criteria": [{**CONTRACT["criteria"][0], "run": "no-such-tool --check"}]}
    here.propose(repo, broken)
    here.approve(repo)
    for _ in range(here.MAX_BLOCKS):
        assert _stop(repo)["decision"] == "block"
    out = _stop(repo)
    assert here.load(repo)["status"] == "stuck"
    assert "retro:" in out["systemMessage"] and "sarathi here retro" in out["systemMessage"]

    store, rid = _run(repo)
    assert store.run(rid)["status"] == "stuck"
    done = [n for n in store.nodes(rid) if n.kind == "retro"]
    assert done, "the retro ran when the task ended"
    found = {f["detector"] for f in done[0].detail["findings"]}
    assert {"check_cannot_run", "late_check_failure", "stall_or_repeat"} <= found
    assert any(i["detector"] == "check_cannot_run" for i in retro.read_queue())


def test_here_retro_prints_the_retro_of_the_task(repo, capsys):
    _researched(repo)
    here.propose(repo, CONTRACT)
    here.approve(repo)
    here.stop(repo)  # the person ends it: the run says so and the retro still reads it
    store, rid = _run(repo)
    assert store.run(rid)["status"] == "stopped"
    assert cli.main(["here", "retro", "--repo", str(repo), "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["run_id"] == rid and body["pass"] == 1


def test_begin_shows_the_accepted_lessons_before_planning(repo, capsys):
    lessons._write(
        repo,
        [
            {"id": "aaa111", "kind": "check", "text": "the test suite needs PYTHONPATH=src", "status": "accepted",
             "confirmed": 9e12, "runs": ["r1"]},
            {"id": "bbb222", "kind": "check", "text": "never seen by a run", "status": "proposed", "confirmed": 9e12,
             "runs": ["r1"]},
        ],
    )  # fmt: skip
    assert cli.main(["here", "begin", "--repo", str(repo), "--prompt", "make add add"]) == 0
    out = capsys.readouterr().out
    assert "the test suite needs PYTHONPATH=src" in out and "never seen by a run" not in out
    assert "1 proposed lesson" in out
    store, rid = _run(repo)
    used = [e for e in store.events(rid) if e["kind"] == "lessons"]
    assert json.loads(used[0]["data_json"])["ids"] == ["aaa111"]


def test_a_note_without_begin_still_puts_the_task_on_record(repo):
    here.note(repo, "research", FOUND)
    store, rid = _run(repo)
    assert any(e["kind"] == "note" and e["message"].startswith("research:") for e in store.events(rid))


def test_the_record_never_breaks_the_session(repo, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(here, "_store", boom)
    _researched(repo)  # nothing raises
    state = here.load(repo)
    assert "disk full" in state["record_error"] and state["status"] == "started"


def test_the_retro_reviewer_settles_a_judgment_call_on_the_queue(repo):
    f = retro.Finding("promise_not_kept", "council", "change:product-reviewer", "the reviewer asked for a test")
    retro.enqueue([f], "r1")
    said = f"INCIDENT: {f.fingerprint}\nVERDICT: unconfirmed\nREASON: the session added the test it asked for."
    here.record(_agent(repo, "retro-reviewer", said))  # recorded with or without a here task open
    item = retro.read_queue()[0]
    assert item["status"] == "unconfirmed" and item["judged"]["reason"].startswith("the session added")
    q = retro.queue_path()
    q.write_text(q.read_text().replace('"unconfirmed"', '"dismissed"', 1))  # the person dismissed it
    here.record(_agent(repo, "retro-reviewer", said.replace("unconfirmed", "confirmed")))
    assert retro.read_queue()[0]["status"] == "dismissed"  # the person's word stands over a reviewer's


def test_learn_judge_records_a_verdict(repo, capsys):
    f = retro.Finding("promise_not_kept", "council", "change:scope", "asked for a check")
    retro.enqueue([f], "r1")
    assert cli.main(["learn", "judge", f.fingerprint[:6], "confirmed", "--reason", "nothing covers it"]) == 0
    assert retro.read_queue()[0]["status"] == "confirmed"
    assert cli.main(["learn", "judge", f.fingerprint, "dismissed"]) == 2  # not a reviewer's word to give


def test_a_judgment_call_is_marked_in_the_retro(repo):
    f = retro.Finding("promise_not_kept", "council", "change:scope", "asked for a check")
    assert f.to_dict()["needs_judgment"] is True
    assert retro.Finding("crash", "run", "x", "y").to_dict()["needs_judgment"] is False
    text = retro.render({"findings": [f.to_dict()], "queue": {}})
    assert "retro-reviewer" in text


def test_retro_evidence_gives_the_reviewer_what_the_finding_rests_on(repo, capsys):
    _researched(repo)
    here.propose(repo, CONTRACT)
    here.approve(repo)
    here.record(_agent(repo, "council-tests", "VERDICT: approve. It needs a test for negative numbers."))
    here.stop(repo)
    store, rid = _run(repo)
    found = [n for n in store.nodes(rid) if n.kind == "retro"][0].detail["findings"]
    judged = [f for f in found if f["needs_judgment"]]
    assert judged and judged[0]["detector"] == "promise_not_kept"
    fp = judged[0]["fingerprint"]
    assert cli.main(["--db", store.path, "retro", rid, "--evidence", fp[:6]]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["finding"]["fingerprint"] == fp
    seat = got["nodes"][0]["detail"]["seats"][0]
    assert seat["lens"] == "council-tests" and "negative numbers" in seat["reason"]
    assert got["contract"][0]["id"] == "tests" and "checks" in got
    assert cli.main(["--db", store.path, "retro", rid, "--evidence", "ffffff"]) == 2
    assert cli.main(["here", "retro", "--repo", str(repo), "--evidence", fp]) == 0  # the same, for this repo's task
    assert json.loads(capsys.readouterr().out)["finding"]["fingerprint"] == fp


def test_only_the_person_accepts_or_retires_a_lesson(repo):
    from sarathi import guard

    for cmd in ("sarathi lessons accept abc", "cd x && sarathi lessons retire abc", "python -m sarathi lessons accept a"):
        assert "Only the person" in guard.check({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(repo)}), cmd
    assert guard.check({"tool_name": "Bash", "tool_input": {"command": "sarathi lessons --repo ."}, "cwd": str(repo)}) is None
    kept = str(lessons.path(repo))
    assert guard.check({"tool_name": "Write", "tool_input": {"file_path": kept}, "cwd": str(repo)})
    assert guard.check({"tool_name": "Bash", "tool_input": {"command": f"echo x > {kept}"}, "cwd": str(repo)})
    queue = str(retro.queue_path())
    assert guard.check({"tool_name": "Edit", "tool_input": {"file_path": queue}, "cwd": str(repo)})


PLUGIN = __import__("pathlib").Path(__file__).parent.parent / "plugin"


def test_the_plugin_carries_learning_mode():
    retro_skill = (PLUGIN / "skills" / "retro" / "SKILL.md").read_text()
    assert "retro-reviewer" in retro_skill and "--evidence" in retro_skill and "sarathi here retro" in retro_skill
    lessons_skill = (PLUGIN / "skills" / "lessons" / "SKILL.md").read_text()
    assert "! sarathi lessons accept" in lessons_skill and "Never run `sarathi lessons accept`" in lessons_skill
    agent = (PLUGIN / "agents" / "retro-reviewer.md").read_text()
    assert "tools: Read, Grep, Glob\n" in agent  # read-only, like every reviewer
    assert all(line in agent for line in ("INCIDENT:", "VERDICT:", "REASON:"))
    skill = (PLUGIN / "skills" / "here" / "SKILL.md").read_text()
    assert "lessons" in skill and "`retro` skill" in skill and "retro-reviewer" in skill
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]
    post = [h for h in hooks["PostToolUse"] if "sarathi here record" in json.dumps(h)]
    assert post and "Task" in post[0]["matcher"] and "Agent" in post[0]["matcher"]  # the verdict reaches the queue
