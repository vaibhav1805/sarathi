"""Learning mode, pass 1: the retro reads a run's record with free rule-based detectors.

Each detector gets a scripted run store with the incident in it, and a clean one without. The last
part replays the Dec 13 gitsplit runs, as far as their record is known, and checks that the retro
finds at least 6 of the 7 Sarathi bugs those runs showed. No model is called anywhere here."""

import json
import sys

import pytest
from demo import FAKE_CONTRACT, step_partial, step_right

from sarathi import cli, learnguard, protect, retro, scorecard
from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store

# --------------------------------------------------------------------------- scripted run stores


def _store(tmp_path, contract=None):
    store = Store(tmp_path / "state.db")
    rid = store.create_run("build gitsplit", str(tmp_path / "repo"), 200.0)
    if contract is not None:
        store.set_run(rid, contract_json=json.dumps(contract))
    return store, rid


def _node(store, rid, kind, title, detail, status="done", cost=0.0, attempt=0):
    n = store.add_node(rid, kind, title, attempt=attempt)
    store.set_node(n, status, detail)
    if cost:
        store.add_cost(rid, n, cost)
    return n


def _check(cid, passed, detail="", blocking=True):
    return {"id": cid, "passed": passed, "blocking": blocking, "detail": detail}


def _found(store, rid, **kw):
    return retro.run_retro(store, rid, **kw)["findings"]


def _detectors(findings):
    return {f["detector"] for f in findings}


CONTRACT = {"criteria": [{"id": "unit"}, {"id": "smoke-team-remote"}]}
REFUSED = "check command refused by policy (\\bgit\\s+push\\b): git push origin agent/a"


def test_a_clean_record_has_no_incidents(tmp_path):
    store, rid = _store(tmp_path, CONTRACT)
    _node(store, rid, "contract", "Derive the contract", {"criteria": CONTRACT["criteria"]}, cost=0.5)
    _node(store, rid, "implement", "Do the work", {}, cost=1.0, attempt=1)
    _node(store, rid, "verify", "Verify attempt 1", {"passed": True, "results": [_check("unit", True)]})
    store.log(rid, "run", "finished: done")
    store.set_run(rid, status="done")
    assert _found(store, rid) == []


# --------------------------------------------------------------------------- one test per detector


def test_policy_refusal_when_a_check_is_refused_as_it_runs(tmp_path):
    store, rid = _store(tmp_path, CONTRACT)
    results = [_check("smoke-team-remote", False, REFUSED)]
    v = _node(store, rid, "verify", "Verify attempt 1", {"passed": False, "results": results})
    [f] = [f for f in _found(store, rid) if f["detector"] == "policy_refusal"]
    assert f["error_class"] == "policy:\\bgit\\s+push\\b" and v in f["evidence"] and "check:smoke-team-remote" in f["evidence"]


def test_policy_refusal_when_a_reviewer_check_is_refused_at_the_gate(tmp_path):
    store, rid = _store(tmp_path)
    seat = {"lens": "tests", "added": [], "rejected": ["tests: " + REFUSED], "findings": [], "reason": ""}
    _node(store, rid, "council", "Council review of the plan", {"seats": [seat]})
    assert "policy_refusal" in _detectors(_found(store, rid))


def _v2_try1(tmp_path):
    """Run 20261214-102456-393ef8, the first gitsplit v2 try on the Mac (Dec 14), rebuilt from its report:
    the contract had a `git push` check, the policy refused it, the writer's fix went past the old 2,000-
    character limit and was refused too, and the run failed at the contract step for $7.22."""
    store, rid = _store(tmp_path)
    store.log(rid, "run", "started", data={"prompt": "build gitsplit v2", "flags": {"research_web": True}})
    _node(store, rid, "research", "Research", {"requirements": ["r1"], "open_questions": []}, cost=1.10)
    con = store.add_node(rid, "contract", "Derive the goal contract")
    store.add_cost(rid, con, 6.12)
    round1 = (
        "contract sent back (round 1): these checks can never pass: e2e-push: the check policy will refuse to run it"
        " (check command refused by policy (\\bgit\\s+push\\b): git push origin agent/a), so it can never pass;"
        " test the same thing without that command"
    )
    round2 = (
        "contract sent back (round 2): these checks can never pass: e2e-push: the check policy will refuse to run it"
        " (check command is too long), so it can never pass; test the same thing without that command"
    )
    store.log(rid, "contract", round1, con)
    store.log(rid, "contract", round2, con)
    error = "the contract was rejected. Fix every point and answer again.\n" + round2.split(": ", 1)[1]
    store.set_node(con, "failed", {"error": error})
    store.stop_run(rid, "failed", "finished: failed")
    return store, rid


def test_contract_rejected_when_the_run_fails_at_the_contract_step(tmp_path):
    store, rid = _v2_try1(tmp_path)
    found = _found(store, rid)
    [f] = [f for f in found if f["detector"] == "contract_rejected"]
    assert f["error_class"] == "failed:policy" and f["severity"] == "high" and f["stage"] == "contract"
    assert "after 2 send-back(s)" in f["summary"] and "before any work" in f["summary"]
    assert len([e for e in f["evidence"] if e.startswith("event:")]) == 2  # both send-backs
    # the round-1 refusal was only in the send-back log; the retro used to miss it and report 0 incidents
    [p] = [f for f in found if f["detector"] == "policy_refusal"]
    assert p["error_class"] == "policy:\\bgit\\s+push\\b"


def test_contract_rejected_for_a_given_contract_with_no_send_backs(tmp_path):
    store, rid = _store(tmp_path)
    _node(store, rid, "contract", "Check the given contract", {"error": "given contract leaves callers unchecked: a"}, "failed")
    [f] = [f for f in _found(store, rid) if f["detector"] == "contract_rejected"]
    assert f["error_class"] == "failed:unchecked_callers" and "send-back" not in f["summary"]


def test_contract_sent_back_again_and_again_but_accepted(tmp_path):
    store, rid = _store(tmp_path, CONTRACT)
    con = _node(store, rid, "contract", "Derive the goal contract", {"criteria": CONTRACT["criteria"]})
    store.log(rid, "contract", "contract sent back (round 1): malformed contract:\n criteria: missing", con)
    store.log(rid, "contract", "contract sent back (round 2): these callers ... no blocking check with protects set: a", con)
    store.log(rid, "contract", "contract sent back (round 1): these callers ... no blocking check with protects set: b", con)
    [f] = [f for f in _found(store, rid) if f["detector"] == "contract_rejected"]
    assert f["error_class"] == "sent_back:unchecked_callers" and f["severity"] == "medium"
    assert "sent back 3 times" in f["summary"] and "malformed x1" in f["summary"]

    store2, rid2 = _store(tmp_path / "b", CONTRACT)  # one send-back is the loop working as designed
    con2 = _node(store2, rid2, "contract", "Derive the goal contract", {"criteria": CONTRACT["criteria"]})
    store2.log(rid2, "contract", "contract sent back (round 1): malformed contract", con2)
    assert "contract_rejected" not in _detectors(_found(store2, rid2))


def test_a_usage_limit_at_the_contract_step_is_the_crash_detectors(tmp_path):
    store, rid = _store(tmp_path)
    _node(store, rid, "contract", "Derive the goal contract", {"error": "Claude AI usage limit reached"}, "failed")
    assert "contract_rejected" not in _detectors(_found(store, rid))


def test_a_real_run_that_fails_at_the_contract_step_gets_an_incident(sample_repo, tmp_path):
    # end to end: the commander sends a refused check back, the writer answers with another refused check
    refused = {
        **FAKE_CONTRACT,
        "criteria": [
            *FAKE_CONTRACT["criteria"],
            {
                "id": "e2e-push",
                "description": "pushes",
                "kind": "command",
                "run": "git push origin main",
                "blocking": True,
            },
        ],
    }
    store = Store(tmp_path / "state.db")
    backend = FakeBackend(refused, revisions=[refused])
    out = Commander(backend, store, RunConfig(budget_usd=1.0, explore=False), approve=lambda c: True).run("x", sample_repo)
    assert out.status == "failed"
    result = json.loads((tmp_path / "runs" / out.run_id / "retro.json").read_text())
    by = {f["detector"]: f for f in result["findings"]}
    assert by["contract_rejected"]["error_class"] == "failed:policy"
    assert by["policy_refusal"]["error_class"] == "policy:\\bgit\\s+push\\b"


def test_check_cannot_run_is_an_environment_error_not_a_failed_assertion(tmp_path):
    store, rid = _store(tmp_path, CONTRACT)
    missing = "`gitsplit-smoke` exit 127 (want 0)\nbash: gitsplit-smoke: command not found"
    _node(store, rid, "verify", "Baseline", {"results": [_check("unit", False, "`go test` exit 1 (want 0)\nFAIL")]})
    _node(store, rid, "verify", "Verify attempt 1", {"results": [_check("smoke-team-remote", False, missing)]})
    found = [f for f in _found(store, rid) if f["detector"] == "check_cannot_run"]
    assert [f["error_class"] for f in found] == ["missing_command"]  # the plain test failure is not one


def test_text_a_test_prints_is_not_a_missing_command(tmp_path):
    """Mac test, Dec 14: a test's own assertion output quoted "command not found" and "exit 127", and the
    retro called the check a missing command. Only the check's own exit code, or the shell's own
    message, says a command is missing."""
    store, rid = _store(tmp_path, CONTRACT)
    printed = (
        "`pytest -q` exit 1 (want 0)\n"
        "E   AssertionError: assert 'bash: gitsplit: command not found' == ''\n"
        "E     the hook printed: exit 127\n"
        "1 failed, 12 passed"
    )
    piped = "`gitsplit-smoke | tee out.log` exit 1 (want 0)\nbash: gitsplit-smoke: command not found"
    _node(store, rid, "verify", "Verify attempt 1", {"results": [_check("unit", False, printed), _check("smoke", False, piped)]})
    found = [f for f in _found(store, rid) if f["detector"] == "check_cannot_run"]
    assert [(f["error_class"], f["evidence"][0]) for f in found] == [("missing_command", "check:smoke")]


def test_late_check_failure_needs_the_check_to_have_passed_the_gate(tmp_path):
    store, rid = _store(tmp_path, CONTRACT)
    _node(store, rid, "council", "Council review of the plan", {"seats": []})
    _node(store, rid, "implement", "Do the work", {}, attempt=1)
    _node(store, rid, "verify", "Verify attempt 1", {"results": [_check("smoke-team-remote", False, REFUSED)]})
    [f] = [f for f in _found(store, rid) if f["detector"] == "late_check_failure"]
    assert "plan council" in f["summary"] and f["severity"] == "high"

    store2, rid2 = _store(tmp_path / "b", CONTRACT)  # refused before any work: the gate could still catch it
    _node(store2, rid2, "verify", "Baseline", {"results": [_check("smoke-team-remote", False, REFUSED)]})
    assert "late_check_failure" not in _detectors(_found(store2, rid2))


def test_crash_on_a_usage_limit_is_its_own_class(tmp_path):
    store, rid = _store(tmp_path)
    _node(store, rid, "verify", "Verify attempt 1", {}, status="running")
    store.stop_run(rid, "failed", "crashed: ProcessError: Claude usage limit reached; your limit resets at 11:40")
    [f] = [f for f in _found(store, rid) if f["detector"] == "crash"]
    assert f["error_class"] == "usage_limit" and f["stage"] == "verify" and "resumed" in f["summary"]


def test_crash_by_exception_and_a_stopped_run_is_not_one(tmp_path):
    store, rid = _store(tmp_path)
    store.stop_run(rid, "failed", "crashed: KeyError: 'criteria'")
    assert [f["error_class"] for f in _found(store, rid) if f["detector"] == "crash"] == ["KeyError"]
    store2, rid2 = _store(tmp_path / "b")
    store2.stop_run(rid2, "stopped", "stopped mid-run")  # Ctrl-C is a person's choice, not a crash
    assert "crash" not in _detectors(_found(store2, rid2))


def test_a_clean_stop_on_a_usage_limit_is_recorded_as_external_not_a_bug(tmp_path):
    # found by the scripted learning-mode trial (Dec 13): once a usage limit stops a run cleanly, with the
    # work kept and a resume command, the stopped stage still carries the limit error. That is an outside
    # limit, handled well, not the usage-limit crash (bug 3), so it must not share the crash's fingerprint.
    store, rid = _store(tmp_path)
    why = "a usage or rate limit was reached (Claude AI usage limit reached). Run again with --contract c.json"
    _node(store, rid, "work", "Work attempt 1", {}, status="running")
    store.stop_run(rid, "stopped", why)
    [f] = [f for f in _found(store, rid) if f["detector"] == "crash"]
    assert f["error_class"] == "usage_limit_stop" and f["category"] == "external" and f["severity"] == "low"


def test_stage_bloat_on_a_research_merge_past_the_limits(tmp_path):
    store, rid = _store(tmp_path)
    detail = {"requirements": [f"r{i}" for i in range(123)], "open_questions": [f"q{i}" for i in range(68)], "experts": [1, 2, 3]}
    _node(store, rid, "research", "Research", detail)
    [f] = _found(store, rid)
    assert f["detector"] == "stage_bloat" and "123 requirements and 68 open points after merging 3 experts" in f["summary"]


def test_cost_mismatch_between_the_job_and_its_run(tmp_path):
    store, rid = _store(tmp_path)
    _node(store, rid, "contract", "Derive the contract", {}, cost=6.79)
    jobs = tmp_path / "jobs" / "1213-133051-4a99"
    jobs.mkdir(parents=True)
    (jobs / "job.json").write_text(json.dumps({"id": "1213-133051-4a99", "run_id": rid, "status": "waiting", "cost_usd": 0.0}))
    [f] = _found(store, rid, jobs_dir=tmp_path / "jobs")
    assert f["error_class"] == "job_vs_run" and "$0.00" in f["summary"] and "$6.79" in f["summary"]


def test_cost_mismatch_finds_the_job_without_its_run_id_and_beside_the_database(tmp_path, monkeypatch):
    """Mac test, Dec 14: the real job record was missed. A job stopped before its run id was saved still
    matches its run by repo, prompt and start time, and jobs beside the run's database are read too."""
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "elsewhere"))
    store, rid = _store(tmp_path)
    _node(store, rid, "contract", "Derive the contract", {}, cost=6.79)
    run = store.run(rid)
    jobs = tmp_path / "jobs" / "1213-133051-4a99"  # beside state.db, not under SARATHI_HOME
    jobs.mkdir(parents=True)
    record = {"id": "1213-133051-4a99", "prompt": run["prompt"], "repo": run["repo"], "status": "cancelled"}
    record |= {"created": run["created_at"] - 1.0, "cost_usd": 0.0}
    (jobs / "job.json").write_text(json.dumps(record))
    [f] = _found(store, rid)
    assert f["error_class"] == "job_vs_run" and "$6.79" in f["summary"]


def test_cost_mismatch_between_nodes_and_the_run_row(tmp_path):
    store, rid = _store(tmp_path)
    _node(store, rid, "contract", "Derive the contract", {}, cost=1.0)
    store.add_cost(rid, None, 0.5)  # spent with no node to carry it
    assert {f["error_class"] for f in _found(store, rid)} == {"nodes_vs_run"}


def test_promise_not_kept_when_a_reviewer_asks_for_checks_and_adds_none(tmp_path):
    store, rid = _store(tmp_path, CONTRACT)
    seat = {
        "lens": "tests",
        "verdict": "approve",
        "reason": "Approve, but this needs checks for concurrent submits and for a conflicting push.",
        "findings": [],
        "added": [],
        "rejected": [],
    }
    _node(store, rid, "council", "Council review of the plan", {"seats": [seat]})
    [f] = _found(store, rid)
    assert f["detector"] == "promise_not_kept" and f["error_class"] == "plan:tests"


def test_promise_kept_or_refused_with_a_reason_is_not_an_incident(tmp_path):
    store, rid = _store(tmp_path, {"criteria": [{"id": "unit"}, {"id": "tests-concurrency"}]})
    kept = {"lens": "tests", "reason": "needs a check for concurrency", "findings": [], "added": ["tests-concurrency"]}
    kept["rejected"] = []
    said_why = {"lens": "security", "reason": "needs a check for secrets", "findings": [], "added": []}
    said_why["rejected"] = ["secrets: kind=scan is added by Sarathi itself"]
    _node(store, rid, "council", "Council review of the plan", {"seats": [kept, said_why]})
    assert _found(store, rid) == []


def test_a_reviewer_whose_checks_were_all_refused_did_not_get_its_checks(tmp_path):
    """Mac test, Dec 14: the tests reviewer's 3 refused checks were read as a reason given."""
    store, rid = _store(tmp_path, CONTRACT)
    rejected = ["concurrent: can never pass (x)", "conflict: not a valid check (y)", "push: " + REFUSED]
    seat = {"lens": "tests", "reason": "needs checks for concurrent submits", "findings": [], "added": [], "rejected": rejected}
    _node(store, rid, "council", "Council review of the plan", {"seats": [seat]})
    [f] = [f for f in _found(store, rid) if f["detector"] == "promise_not_kept"]
    assert f["error_class"] == "plan:tests" and "3" in f["summary"] and "refused" in f["summary"]


def test_a_reviewer_describing_the_change_promised_nothing(tmp_path):
    """Mac test, Dec 14: both feature runs flagged a reviewer that only described the diff."""
    store, rid = _store(tmp_path, CONTRACT)
    seat = {"lens": "tests", "verdict": "approve", "findings": [], "added": [], "rejected": []}
    seat["reason"] = "The change adds tests that cover expiry, and added assertions for the edge cases."
    _node(store, rid, "council", "Council review of the change", {"seats": [seat]})
    assert _found(store, rid) == []


def test_promise_not_kept_when_an_added_check_falls_off_the_contract(tmp_path):
    store, rid = _store(tmp_path, CONTRACT)
    seat = {"lens": "tests", "reason": "ok", "findings": [], "added": ["tests-concurrency"], "rejected": []}
    _node(store, rid, "council", "Council review of the plan", {"seats": [seat]})
    [f] = _found(store, rid)
    assert "tests-concurrency" in f["summary"]


def test_flag_ignored_when_research_web_finds_and_says_nothing(tmp_path):
    store, rid = _store(tmp_path)
    _node(store, rid, "loop", "Pick the stages", {"stages": [{"stage": "research"}], "flags": {"research_web": True}})
    r = _node(store, rid, "research", "Research", {"requirements": ["a"], "prior_art": [], "prior_art_note": ""})
    [f] = _found(store, rid)
    assert f["detector"] == "flag_ignored" and r in f["evidence"]

    store2, rid2 = _store(tmp_path / "b")  # the flag off, or a note saying why nothing was found: fine
    _node(store2, rid2, "loop", "Pick the stages", {"stages": [{"stage": "research"}], "flags": {"research_web": False}})
    _node(store2, rid2, "research", "Research", {"prior_art": []})
    assert _found(store2, rid2) == []


def test_flag_ignored_reads_the_flags_the_run_started_with(tmp_path):
    """Mac test, Dec 14: the Dec 13 run did not record its flags. A run now logs them as it starts, and
    --research-web on a run where no research stage ran (a given contract skips it) is caught."""
    store, rid = _store(tmp_path)
    store.log(rid, "run", "started", data={"prompt": "x", "flags": {"research_web": True, "contract_given": True}})
    _node(store, rid, "contract", "Use the given contract", {})
    [f] = _found(store, rid)
    assert f["detector"] == "flag_ignored" and f["error_class"] == "research_web_no_stage"
    assert "given a contract" in f["summary"]


def test_a_run_logs_its_flags_as_it_starts(sample_repo, tmp_path):
    store = Store(tmp_path / "s.db")
    out = _scripted_run(sample_repo, store, research_web=True)
    started = [e for e in store.events(out.run_id) if e["kind"] == "run" and e["message"] == "started"]
    flags = json.loads(started[0]["data_json"])["flags"]
    assert flags["research_web"] is True and flags["contract_given"] is False and "explore" in flags


def test_stall_or_repeat_from_the_loop_warnings_and_refinement(tmp_path):
    store, rid = _store(tmp_path)
    store.log(rid, "warning", "stopped early: the same checks failed on two attempts in a row (unit)")
    _node(store, rid, "refine", "Refine checks", {})
    assert {f["error_class"] for f in _found(store, rid)} == {"same_checks", "refinement"}


def test_stage_no_effect_reads_the_stage_effects_record(tmp_path):
    store, rid = _store(tmp_path)
    effects = [
        {"stage": "design", "ran": True, "cost_usd": 0.76, "changed_outcome": False, "how": "the contract did not use it"},
        {"stage": "research", "ran": True, "cost_usd": 0.19, "changed_outcome": True, "how": "added 3 checks"},
        {"stage": "explore", "ran": True, "cost_usd": 0.10, "changed_outcome": None, "how": "could not tell"},
        {"stage": "security", "ran": True, "cost_usd": 0.90, "changed_outcome": False, "how": "found nothing to fix"},
        {"stage": "relevance", "ran": True, "cost_usd": 0.05, "changed_outcome": False, "how": "kept everything"},
    ]
    _node(store, rid, "loop", "Record which stages changed the outcome", {"effects": effects})
    [f] = _found(store, rid)  # the security review is the floor, and $0.05 is not worth a look
    assert f["detector"] == "stage_no_effect" and f["stage"] == "design" and f["category"] == "project"


def test_a_broken_detector_is_reported_and_the_others_still_run(tmp_path, monkeypatch):
    store, rid = _store(tmp_path)
    store.log(rid, "warning", "stopped early: the same checks failed on two attempts in a row (unit)")

    def boom(v):
        raise ValueError("bad record")

    monkeypatch.setitem(retro.DETECTORS, "crash", boom)
    result = retro.run_retro(store, rid)
    assert result["broken_detectors"] == ["crash: ValueError: bad record"] and result["by_detector"] == {"stall_or_repeat": 1}


# --------------------------------------------------------------------------- the record it leaves


def test_retro_records_a_node_a_file_and_the_queue_and_dedupes(tmp_path):
    store, rid = _store(tmp_path)
    store.stop_run(rid, "failed", "crashed: KeyError: 'criteria'")
    first = retro.run_retro(store, rid)
    assert first["queue"] == {"new": 1, "repeats": 0, "queued": True} and first["model_cost_usd"] == 0.0
    assert json.loads((tmp_path / "runs" / rid / "retro.json").read_text())["findings"] == first["findings"]
    again = retro.run_retro(store, rid)  # the same run again: same node, no new sighting
    assert again["queue"]["new"] == 0 and [n.kind for n in store.nodes(rid)].count("retro") == 1

    rid2 = store.create_run("again", str(tmp_path / "repo"), 200.0)  # the same incident in another run
    store.stop_run(rid2, "failed", "crashed: KeyError: 'contract'")
    assert retro.run_retro(store, rid2)["queue"] == {"new": 0, "repeats": 1, "queued": True}
    [item] = retro.read_queue()
    assert item["runs"] == [rid, rid2] and item["status"] == "new"
    assert "seen in 2 runs" in retro.render_queue(retro.read_queue())


def test_a_fixed_incident_that_comes_back_is_marked_regressed(tmp_path):
    store, rid = _store(tmp_path)
    store.stop_run(rid, "failed", "crashed: KeyError: 'criteria'")
    retro.run_retro(store, rid)
    q = retro.queue_path()
    q.write_text(q.read_text().replace('"status": "new"', '"status": "fixed"'))
    rid2 = store.create_run("again", str(tmp_path / "repo"), 200.0)
    store.stop_run(rid2, "failed", "crashed: KeyError: 'x'")
    retro.run_retro(store, rid2)
    assert retro.read_queue()[0]["status"] == "regressed"


def _scripted_run(repo, store, **cfg):
    backend = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right])
    cfg = {"budget_usd": 1.0, "explore": False, **cfg}
    return Commander(backend, store, RunConfig(**cfg), approve=lambda c: True).run("slugs break for accented titles", repo)


def test_every_run_ends_with_a_retro_and_its_scorecard_says_so(sample_repo, tmp_path):
    store = Store(tmp_path / "state.db")
    out = _scripted_run(sample_repo, store)
    retros = [n for n in store.nodes(out.run_id) if n.kind == "retro"]
    assert len(retros) == 1 and retros[0].cost_usd == 0
    card = out.scorecard
    assert scorecard.validate(card) == [] and card["version"] == 2
    assert card["learning"]["retro_ran"] is True and card["learning"]["model_cost_usd"] == 0.0
    assert (tmp_path / "runs" / out.run_id / "retro.json").is_file()


def test_no_retro_when_it_is_off(sample_repo, tmp_path):
    store = Store(tmp_path / "state.db")
    out = _scripted_run(sample_repo, store, retro=False)
    assert "retro" not in {n.kind for n in store.nodes(out.run_id)}
    assert out.scorecard["learning"] == {
        "retro_ran": False,
        "incidents": 0,
        "by_detector": {},
        "new": 0,
        "repeats": 0,
        "model_cost_usd": 0.0,
    }


def test_a_crashed_run_still_gets_a_retro(sample_repo, tmp_path):
    store = Store(tmp_path / "state.db")

    def limit(*a, **k):
        raise RuntimeError("Claude AI usage limit reached")

    backend = FakeBackend(FAKE_CONTRACT, steps=[limit])
    with pytest.raises(RuntimeError):
        Commander(backend, store, RunConfig(budget_usd=1.0, explore=False), approve=lambda c: True).run("x", sample_repo)
    [run] = store.runs()
    result = json.loads((tmp_path / "runs" / run["id"] / "retro.json").read_text())
    assert [f["error_class"] for f in result["findings"] if f["detector"] == "crash"] == ["usage_limit"]


def test_the_retro_and_learn_commands(tmp_path, monkeypatch, capsys):
    store, rid = _store(tmp_path)
    store.stop_run(rid, "failed", "crashed: KeyError: 'criteria'")
    db = str(tmp_path / "state.db")
    monkeypatch.setattr(sys, "argv", ["sarathi"])
    assert cli.main(["--db", db, "retro", rid]) == 0
    assert "crash (run): the run crashed (KeyError)" in capsys.readouterr().out
    assert cli.main(["--db", db, "retro", rid, "--json", "--no-queue"]) == 0
    assert json.loads(capsys.readouterr().out)["queue"]["queued"] is False
    assert cli.main(["--db", db, "learn", "list"]) == 0
    assert "1 incident(s) in the learning queue" in capsys.readouterr().out
    assert cli.main(["--db", db, "retro", "nope"]) == 2


def test_retro_no_queue_only_prints(tmp_path, monkeypatch, capsys):
    """Mac test, Dec 14: `retro --no-queue` on a real run still wrote a retro node and retro.json."""
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "home"))
    store, rid = _store(tmp_path)
    store.stop_run(rid, "failed", "crashed: KeyError: 'criteria'")
    assert cli.main(["--db", str(tmp_path / "state.db"), "retro", rid, "--no-queue"]) == 0
    assert "crash (run)" in capsys.readouterr().out
    after = Store(tmp_path / "state.db")
    assert [n for n in after.nodes(rid) if n.kind == "retro"] == []
    assert [e for e in after.events(rid) if e["kind"] == "retro"] == []
    assert not list((tmp_path / "home").rglob("retro.json")) and retro.read_queue() == []


# --------------------------------------------------------------------------- the Dec 13 gitsplit runs


def _gitsplit(tmp_path):
    """The two Dec 13 gitsplit runs, rebuilt from what was reported about them, not from their state file
    (that is on the Mac that ran them). Each value below is one the reports gave. Since the Dec 14 Mac
    test it follows the real record more closely: the tests seat's checks were refused rather than
    missing, and the job record sits beside the database. One part can't match the Dec 13 record: those
    runs logged no flags, so the flags here are logged as a run now logs them when it starts."""
    contract = {"criteria": [{"id": f"c{i}"} for i in range(1, 20)] + [{"id": "smoke-team-remote"}]}
    store, a = _store(tmp_path, contract)  # run 20261213-135145-da7e1d, from job 1213-133051-4a99
    store.log(a, "run", "started", data={"prompt": "build gitsplit", "flags": {"research_web": True}})
    research = {
        "requirements": [f"req {i}" for i in range(123)],  # bug 4: 123 requirements, 68 open points
        "open_questions": [f"open {i}" for i in range(68)],
        "experts": ["git internals", "agent tooling", "cli ux"],
        "prior_art": [],  # bug 7: --research-web, and no prior-art search recorded
    }
    _node(store, a, "research", "Research", research, cost=0.19)
    _node(store, a, "contract", "Derive the contract", {"criteria": contract["criteria"]}, cost=0.75)
    tests_seat = {  # bug 6: the tests seat promised checks that never reached the contract
        "lens": "tests",
        "verdict": "approve",
        "reason": "Approve; the contract needs checks for concurrent submits and for a rebase conflict handed back.",
        "findings": [],
        "added": [],
        "rejected": [  # the Mac record: three checks proposed, all refused, none on the contract
            "tests-concurrent-submit: can never pass (exits 0 on a fresh repo)",
            "tests-rebase-conflict: not a valid check (run is empty)",
            "tests-push-conflict: " + REFUSED,
        ],
    }
    _node(store, a, "council", "Council review of the plan", {"seats": [tests_seat]}, cost=2.23)
    _node(store, a, "implement", "Do the work", {}, cost=17.0, attempt=1)
    results = [_check(c["id"], True) for c in contract["criteria"][:-1]]
    results.append(_check("smoke-team-remote", False, REFUSED))  # bugs 1 and 2
    _node(store, a, "verify", "Verify attempt 1", {"passed": False, "results": results}, status="failed")
    store.set_run(a, status="stopped")
    jobs = tmp_path / "jobs" / "1213-133051-4a99"  # beside state.db, not under SARATHI_HOME
    jobs.mkdir(parents=True)  # bug 5: `sarathi jobs` showed $0.00 for the job while its run spent money
    run = store.run(a)
    job = {"id": "1213-133051-4a99", "prompt": run["prompt"], "repo": run["repo"], "status": "waiting", "cost_usd": 0.0}
    (jobs / "job.json").write_text(json.dumps(job | {"created": run["created_at"] - 1.0}))  # no run id saved

    b = store.create_run("build gitsplit (contract v2)", str(tmp_path / "repo"), 200.0)  # 20261213-144421-6d8a2e
    _node(store, b, "implement", "Do the work", {}, cost=0.79, attempt=1)
    _node(store, b, "verify", "Verify attempt 1", {}, status="running")
    store.stop_run(b, "failed", "crashed: ProcessError: Claude AI usage limit reached")  # bug 3
    return store, [a, b]


BUGS = {
    1: lambda f: f["detector"] == "policy_refusal",
    2: lambda f: f["detector"] == "late_check_failure",
    3: lambda f: f["detector"] == "crash" and f["error_class"] == "usage_limit",
    4: lambda f: f["detector"] == "stage_bloat" and f["stage"] == "research",
    5: lambda f: f["detector"] == "cost_mismatch" and f["error_class"] == "job_vs_run",
    6: lambda f: f["detector"] == "promise_not_kept",
    7: lambda f: f["detector"] == "flag_ignored",
}


def test_the_retro_finds_the_gitsplit_bugs_at_no_cost(tmp_path, monkeypatch):
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "elsewhere"))
    store, runs = _gitsplit(tmp_path)
    results = [retro.run_retro(store, r) for r in runs]
    found = [f for r in results for f in r["findings"]]
    caught = {bug for bug, hit in BUGS.items() if any(hit(f) for f in found)}
    assert len(caught) >= 6, f"caught {sorted(caught)}"  # the design's done condition
    assert caught == set(BUGS)  # today all seven
    assert all(r["model_cost_usd"] == 0.0 for r in results)


# --------------------------------------------------------------------------- the protected list


def test_learnguard_flags_protected_files_and_functions_only(tmp_path):
    jobs_base = "def decide(job_id):\n    return 1\n\n\ndef load():\n    return 1\n"
    other_fn = jobs_base.replace("def load():\n    return 1", "def load():\n    return 2")
    gate_fn = jobs_base.replace("    return 1\n\n\ndef load", "    return 2\n\n\ndef load")
    assert learnguard.violations({"src/sarathi/jobs.py": (jobs_base, other_fn)}) == []
    assert learnguard.violations({"src/sarathi/jobs.py": (jobs_base, gate_fn)}) == [
        "src/sarathi/jobs.py::decide: protected function changed"
    ]
    budget = learnguard.violations({"src/sarathi/budget.py": ("a = 1\n", "a = 2\n")})
    assert budget == ["src/sarathi/budget.py: protected file changed"]
    assert learnguard.violations({"src/sarathi/retro.py": ("x = 1\n", None)}) == ["src/sarathi/retro.py: protected file changed"]


def test_learnguard_protects_existing_tests_but_allows_new_ones(tmp_path):
    base = "def test_a():\n    assert 1\n"
    assert learnguard.violations({"tests/test_x.py": (base, base + "\n\ndef test_b():\n    assert 2\n")}) == []
    assert learnguard.violations({"tests/test_x.py": (base, "def test_a():\n    assert 0\n")}) == [
        "tests/test_x.py::test_a: existing test changed"
    ]
    assert learnguard.violations({"tests/test_x.py": (base, "")}) == ["tests/test_x.py::test_a: existing test removed"]
    assert learnguard.violations({"tests/learned/test_r.py": (base, "")}) == []  # repro tests are the fix's own


def test_the_protected_list_names_files_that_exist():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for entry in learnguard.PROTECTED:
        path, _, name = entry.partition("::")
        assert (root / path).is_file(), path
        if name:
            assert name in learnguard.functions((root / path).read_text()), entry
            # and the run-time guard finds it too (the Mac run logged GateSteps._security as not found)
            assert protect.snapshot(root, entry) is not None, entry


def test_over_cap_when_a_run_spent_past_its_cap_and_buffer(tmp_path):
    store, rid = _store(tmp_path)
    store.set_run(rid, budget_usd=20.0, buffer_usd=0.0)
    _node(store, rid, "implement", "Worker attempt 1", {}, cost=20.168, attempt=1)
    [f] = [f for f in _found(store, rid) if f["detector"] == "over_cap"]
    assert f["severity"] == "high" and "$20.17" in f["summary"] and "$0.17 over" in f["summary"]
    store2, rid2 = _store(tmp_path / "b")
    store2.set_run(rid2, budget_usd=20.0, buffer_usd=0.5)
    _node(store2, rid2, "implement", "Worker attempt 1", {}, cost=20.3, attempt=1)
    assert "over_cap" not in _detectors(_found(store2, rid2))  # inside the buffer is what the buffer is for


def test_an_advisory_check_whose_review_hit_its_cap_never_ran(tmp_path):
    store, rid = _store(tmp_path)
    unpaid = "not run (budget): the review reached its $0.15 cap before it answered"
    results = [_check("unit", True), _check("review-docs", False, unpaid, blocking=False)]
    v = _node(store, rid, "verify", "Independent verification", {"passed": True, "results": results})
    [f] = [f for f in _found(store, rid) if f["detector"] == "check_unpaid"]
    assert "review-docs" in f["summary"] and "$0.15" in f["summary"] and v in f["evidence"]
    assert f["error_class"] == "advisory"


def test_the_unpaid_marker_matches_the_backends():
    from sarathi import backends

    assert retro.NOT_PAID == backends.NOT_PAID
