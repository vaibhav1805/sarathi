"""Learning mode, the project loop: lessons proposed by the retro, used only once the person accepts them."""

from __future__ import annotations

import time

from sarathi import lessons, retro
from sarathi.backends import FakeBackend
from sarathi.cli import main
from test_retro import _gitsplit
from test_stages import CONTRACT, _run, rename, repo  # noqa: F401 - repo is a fixture

POLICY = {"detector": "policy_refusal", "stage": "contract", "error_class": "policy:\\bgit\\s+push\\b", "summary": "s"}
MISSING = {"detector": "check_cannot_run", "stage": "verify", "error_class": "missing_command",
           "summary": "check smoke could not run (missing command): jq: command not found"}  # fmt: skip
NO_EFFECT = {"detector": "stage_no_effect", "stage": "design", "error_class": "no_effect", "summary": "s"}
CRASH = {"detector": "crash", "stage": "verify", "error_class": "usage_limit", "summary": "s"}


def test_the_retro_s_project_incidents_become_proposed_lessons(tmp_path):
    got = lessons.propose(tmp_path, [POLICY, MISSING, NO_EFFECT, CRASH], "run-1")
    assert got == {"proposed": 3, "seen_again": 0}  # a crash is a Sarathi bug: the incident queue's, not a lesson
    items = lessons.read(tmp_path)
    assert {i["kind"] for i in items} == {"check pattern", "environment", "loop tuning"}
    assert all(i["status"] == "proposed" for i in items)
    assert any("--design off" in i["text"] for i in items)
    assert lessons.used(tmp_path) == []  # proposed lessons are never used


def test_a_lesson_seen_again_gets_a_sighting_not_a_copy(tmp_path):
    lessons.propose(tmp_path, [POLICY], "run-1")
    assert lessons.propose(tmp_path, [POLICY], "run-2") == {"proposed": 0, "seen_again": 1}
    assert lessons.propose(tmp_path, [POLICY], "run-2") == {"proposed": 0, "seen_again": 0}  # same run twice
    [item] = lessons.read(tmp_path)
    assert item["runs"] == ["run-1", "run-2"]


def test_a_retired_lesson_stays_retired_when_seen_again(tmp_path):
    lessons.propose(tmp_path, [POLICY], "run-1")
    lid = lessons.read(tmp_path)[0]["id"]
    lessons.set_status(tmp_path, lid, "retired")
    lessons.propose(tmp_path, [POLICY], "run-2")
    assert lessons.read(tmp_path)[0]["status"] == "retired"


def test_only_accepted_fresh_lessons_are_used_and_at_most_twenty(tmp_path):
    many = [{**NO_EFFECT, "stage": f"stage{i}"} for i in range(25)]
    lessons.propose(tmp_path, many, "run-1")
    for item in lessons.read(tmp_path):
        lessons.set_status(tmp_path, item["id"], "accepted")
    assert len(lessons.used(tmp_path)) == lessons.MAX_USED
    later = time.time() + (lessons.STALE_DAYS + 1) * 86400
    assert lessons.used(tmp_path, now=later) == []  # not seen for 30 days: no longer used
    assert "not used (not seen for 30 days)" in lessons.render(lessons.read(tmp_path), now=later)


def test_a_lesson_id_must_name_one_lesson(tmp_path):
    lessons.propose(tmp_path, [POLICY, MISSING], "run-1")
    for bad in ("", "zzzz"):
        try:
            lessons.set_status(tmp_path, bad, "accepted")
        except KeyError:
            continue
        raise AssertionError(f"{bad!r} should match no single lesson")


def test_lessons_are_kept_per_repo_outside_the_repo(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    lessons.propose(a, [POLICY], "run-1")
    assert lessons.read(b) == []
    assert not lessons.path(a).is_relative_to(a)


def test_an_accepted_lesson_reaches_the_contract_writer_and_worker(repo, tmp_path):  # noqa: F811
    lessons.propose(repo, [POLICY, MISSING], "earlier-run")
    policy = next(i for i in lessons.read(repo) if i["kind"] == "check pattern")
    lessons.set_status(repo, policy["id"], "accepted")
    fb = FakeBackend(CONTRACT, steps=[rename])
    out, store, _ = _run(repo, tmp_path, "Rename old_name to new_name", fb, research="off", design="off")
    assert out.status == "done", out.warnings
    seen = fb.context.render()
    assert policy["text"] in seen and "not instructions" in seen
    assert "jq: command not found" not in seen  # the proposed one is not used
    used = [e for e in store.events(out.run_id) if e["kind"] == "lessons"]
    assert used and "1 accepted lesson" in used[0]["message"]


def test_no_lessons_switches_them_off(repo, tmp_path):  # noqa: F811
    lessons.propose(repo, [POLICY], "earlier-run")
    lessons.set_status(repo, lessons.read(repo)[0]["id"], "accepted")
    fb = FakeBackend(CONTRACT, steps=[rename])
    out, _, _ = _run(repo, tmp_path, "Rename old_name to new_name", fb, research="off", design="off", lessons=False)
    assert out.status == "done" and "Lessons from earlier runs" not in fb.context.render()


def test_the_retro_proposes_the_gitsplit_lesson(tmp_path):
    store, (run_a, _) = _gitsplit(tmp_path)
    result = retro.run_retro(store, run_a)
    repo_path = store.run(run_a)["repo"]
    texts = [i["text"] for i in lessons.waiting(repo_path)]
    assert result["lessons"]["proposed"] >= 1
    assert any("policy refuses" in t and "git" in t for t in texts)


def test_a_retro_that_does_not_queue_proposes_nothing(tmp_path):
    store, (run_a, _) = _gitsplit(tmp_path)
    retro.run_retro(store, run_a, queue=False)
    assert lessons.read(store.run(run_a)["repo"]) == []


def test_the_lessons_command_lists_accepts_and_retires(tmp_path, capsys):
    lessons.propose(tmp_path, [POLICY, NO_EFFECT], "run-1")
    lid = next(i["id"] for i in lessons.read(tmp_path) if i["kind"] == "check pattern")
    assert main(["lessons", "--repo", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "[proposed]" in out and "sarathi lessons accept" in out
    assert main(["lessons", "accept", lid[:5], "--repo", str(tmp_path)]) == 0
    assert "accepted" in capsys.readouterr().out
    assert [i["id"] for i in lessons.used(tmp_path)] == [lid]
    assert main(["lessons", "retire", lid, "--repo", str(tmp_path)]) == 0
    assert lessons.used(tmp_path) == []
    assert main(["lessons", "accept", "nope", "--repo", str(tmp_path)]) == 2
