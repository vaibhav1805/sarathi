"""The run scorecard (issue #24): every run measures itself and keeps its record outside the repo
it changed. No model is called."""

import copy
import json
import sys
from pathlib import Path

import pytest
from demo import FAKE_CONTRACT, step_partial, step_right

from sarathi import cli, scorecard
from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store

FIELDS = {"checks", "findings", "stages", "cost", "questions", "time"}  # the table in issue #24


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "home"))  # never the real one


def _run(repo, store, backend=None, approve=None, **cfg):
    backend = backend or FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right])
    cfg = {"budget_usd": 1.0, "explore": False, **cfg}
    return Commander(backend, store, RunConfig(**cfg), approve=approve).run("slugs break for accented titles", repo)


@pytest.fixture
def done(sample_repo, tmp_path):
    """A scripted run: the Stop hook sends the worker back once, then every check passes."""
    store = Store(tmp_path / "state.db")
    return _run(sample_repo, store, approve=lambda contract: True), store, sample_repo


# --------------------------------------------------------------------------- a run writes its scorecard


def test_a_scripted_run_writes_a_valid_scorecard_with_every_field(done, tmp_path):
    out, store, repo = done
    path = tmp_path / "runs" / out.run_id / "scorecard.json"  # beside the state file
    assert out.scorecard_path == str(path) and path.is_file()
    card = json.loads(path.read_text())
    assert scorecard.validate(card) == []
    assert FIELDS <= set(card) and card["run_id"] == out.run_id and card["status"] == "done"
    assert card == out.scorecard == json.loads(store.run(out.run_id)["scorecard_json"])

    checks = card["checks"]  # 4 blocking checks; 2 of them failed before any work
    assert (checks["blocking_passed"], checks["blocking_total"], checks["baseline_failed"]) == (4, 4, 2)
    assert checks["attempts"] == 1 and checks["sent_back"] == {"stop_hook": 1, "verifier": 0}
    assert card["findings"]["security"] == {"raised": 0, "fixed": 0, "dismissed": 0, "open": 0}
    assert {s["stage"] for s in card["stages"]} >= {"verify", "security"}
    assert card["stages"] == [
        {**e.__dict__, "cost_usd": pytest.approx(e.cost_usd)} for e in out.effects
    ]  # the run's stage_effects
    cost = card["cost"]
    assert cost["total_usd"] == pytest.approx(out.cost_usd) and cost["unattributed_usd"] == 0
    assert sum(cost["by_stage"].values()) == pytest.approx(cost["total_usd"])
    assert set(cost["by_stage"]) == {"contract", "implement", "verify", "security"}
    assert (cost["cap_usd"], cost["buffer_usd"], cost["buffer_used_usd"]) == (1.0, 0.0, 0.0)
    assert cost["reserve_usd"] == pytest.approx(0.10)  # 5% of $1.00 is under one $0.10 call, so the reserve is one call
    assert card["questions"] == {"gates_asked": 1, "approvals": 1, "contract_edits": 0}
    assert card["time"]["total_seconds"] > 0 and {"implement", "verify", "deliver"} <= set(card["time"]["by_stage"])
    assert card["time"]["total_seconds"] >= card["time"]["by_stage"]["implement"] > 0


def test_the_scorecard_is_kept_outside_the_repo_the_run_changed(done):
    out, store, repo = done
    assert repo not in Path(out.scorecard_path).resolve().parents
    assert not list(repo.rglob("scorecard.json"))


def test_state_inside_the_repo_sends_the_scorecard_to_sarathi_home(sample_repo, tmp_path):
    store = Store(sample_repo / ".sarathi" / "sarathi.db")
    out = _run(sample_repo, store, deliver=False)
    assert out.scorecard_path == str(tmp_path / "home" / "runs" / out.run_id / "scorecard.json")
    assert Path(out.scorecard_path).is_file() and not list(sample_repo.rglob("scorecard.json"))


def test_a_store_in_memory_sends_the_scorecard_to_sarathi_home(sample_repo, tmp_path):
    out = _run(sample_repo, Store(":memory:"), deliver=False)
    assert Path(out.scorecard_path).parent == tmp_path / "home" / "runs" / out.run_id


def test_write_also_copies_the_scorecard_to_a_folder(done, tmp_path):
    out, store, _ = done
    card, path = scorecard.write(store, out.run_id, extra_dir=tmp_path / "out")
    assert path == out.scorecard_path
    assert json.loads((tmp_path / "out" / "scorecard.json").read_text()) == card


def test_a_replan_and_a_turned_down_contract_show_in_the_scorecard(sample_repo, tmp_path):
    store = Store(tmp_path / "state.db")
    out = _run(sample_repo, store, stop_blocks=0, design="off")  # no Stop hook: the verifier sends the work back
    card = scorecard.build(store, out.run_id)
    assert card["checks"]["attempts"] == 2 and card["checks"]["sent_back"] == {"stop_hook": 0, "verifier": 1}
    assert card["questions"]["gates_asked"] == 0  # nobody was asked: no approval callback
    no = _run(sample_repo, store, approve=lambda contract: False)
    card = scorecard.build(store, no.run_id)
    assert no.status == "cancelled" and scorecard.validate(card) == []
    assert card["questions"] == {"gates_asked": 1, "approvals": 0, "contract_edits": 0}
    assert card["checks"]["blocking_total"] == 0 and card["checks"]["attempts"] == 0


def test_reviewer_findings_are_counted_as_raised_fixed_and_dismissed(sample_repo, tmp_path):
    high = {
        "verdict": "object",
        "reason": "shell injection",
        "findings": [
            {"level": "high", "issue": "user input reaches a shell", "evidence": "textkit/slug.py:3"},
            {"level": "low", "issue": "no type hints", "evidence": "textkit/slug.py:1"},
        ],
        "add_checks": [],
    }
    low = {**high, "verdict": "approve", "reason": "fixed", "findings": high["findings"][1:]}
    fb = FakeBackend(
        FAKE_CONTRACT, steps=[step_partial, step_right], council_answers={"change:security": [high, low]}
    )  # with no council, the backend reviews security
    store = Store(tmp_path / "state.db")
    out = _run(sample_repo, store, fb, design="off")
    card = scorecard.build(store, out.run_id)
    assert out.status == "done" and scorecard.validate(card) == []
    # the high finding sent the work back and was gone at the second look; the low one stayed a note
    assert card["findings"]["security"] == {"raised": 2, "fixed": 1, "dismissed": 1, "open": 0}
    assert card["findings"]["council"]["raised"] == 0
    assert card["checks"]["sent_back"]["verifier"] == 1 and card["checks"]["attempts"] == 2


# --------------------------------------------------------------------------- the schema


def test_validate_names_every_missing_field(done):
    out, _, _ = done
    assert scorecard.validate(out.scorecard) == []
    assert {p.split(" ")[0] for p in scorecard.validate({})} == set(scorecard.SCHEMA)
    assert scorecard.validate(None) == ["the scorecard is not an object"]
    for field in FIELDS:
        card = copy.deepcopy(out.scorecard)
        del card[field]
        assert scorecard.validate(card) == [f"{field} is missing"]


@pytest.mark.parametrize(
    "path, value, problem",
    [
        (("checks", "blocking_passed"), "4", "checks.blocking_passed has the wrong type (str)"),
        (("checks", "attempts"), True, "checks.attempts has the wrong type (bool)"),
        (("checks", "sent_back"), 1, "checks.sent_back is not an object"),
        (("findings", "security", "fixed"), None, "findings.security.fixed has the wrong type (NoneType)"),
        (("stages",), {}, "stages has the wrong type (dict)"),
        (("cost", "total_usd"), "0.06", "cost.total_usd has the wrong type (str)"),
        (("cost", "by_stage"), {"verify": "free"}, "cost.by_stage.verify is not a number"),
        (("questions", "approvals"), 1.5, "questions.approvals has the wrong type (float)"),
        (("time", "by_stage"), {"verify": None}, "time.by_stage.verify is not a number"),
    ],
)
def test_validate_checks_types(done, path, value, problem):
    card = copy.deepcopy(done[0].scorecard)
    at = card
    for key in path[:-1]:
        at = at[key]
    at[path[-1]] = value
    assert scorecard.validate(card) == [problem]


def test_validate_checks_each_stage_entry(done):
    card = copy.deepcopy(done[0].scorecard)
    del card["stages"][0]["how"]
    card["stages"].append("verify")
    assert scorecard.validate(card) == ["stages[0].how is missing", f"stages[{len(card['stages']) - 1}] is not an object"]


# --------------------------------------------------------------------------- sarathi show


def _show(db, run_id, capsys):
    capsys.readouterr()
    assert cli.main(["--db", str(db), "show", run_id]) == 0
    return capsys.readouterr().out


def test_show_prints_the_scorecard_and_spend_by_stage(done, tmp_path, capsys):
    out, store, _ = done
    shown = _show(tmp_path / "state.db", out.run_id, capsys)
    assert shown.startswith(f"run {out.run_id}  status=done")  # the plan graph first
    assert scorecard.render(out.scorecard).splitlines()[1] in shown
    assert "scorecard (done):" in shown
    assert "4 of 4 blocking checks pass; 2 failed before any work; 1 attempt(s)" in shown
    assert "work sent back 1x by the Stop hook, 0x by the verifier" in shown
    assert "security findings: 0 raised, 0 fixed, 0 dismissed" in shown
    assert "spend by stage:" in shown and "contract   $0.0100" in shown and "implement  $0.0200" in shown
    assert "total $0.0500 | cap $1.00 | buffer used $0.00 of $0.00 | floor reserve $0.10" in shown
    assert "questions to you: 1 asked, 1 approved; 0 contract edit(s)" in shown
    assert "time: " in shown and "stopped:" not in shown


def test_show_says_why_money_stopped_a_run(sample_repo, tmp_path, capsys):
    store = Store(tmp_path / "state.db")
    fb = FakeBackend(FAKE_CONTRACT, steps=[step_partial, step_right], cost_per_call=0.1)
    out = _run(sample_repo, store, fb, budget_usd=0.5, stop_blocks=0, design="off")
    shown = _show(tmp_path / "state.db", out.run_id, capsys)
    assert out.status == "over_budget"
    assert shown.rstrip().splitlines()[-1] == "stopped: " + store.run(out.run_id)["stop_reason"]  # the final line
    assert "scorecard (over_budget):" in shown and "floor reserve $0.10" in shown


def test_show_builds_the_scorecard_for_a_run_that_never_finished(sample_repo, tmp_path, capsys):
    store = Store(tmp_path / "state.db")
    rid = store.create_run("x", str(sample_repo), 2.0)
    n = store.add_node(rid, "contract", "Derive the goal contract")
    store.add_cost(rid, n, 0.2)
    store.add_cost(rid, None, 0.1)  # spend no stage owns, as older runs have
    store.stop_run(rid, "stopped", "killed")
    assert store.run(rid)["scorecard_json"] is None
    shown = _show(tmp_path / "state.db", rid, capsys)
    assert "scorecard (stopped):" in shown and "contract   $0.2000" in shown and "(no stage) $0.1000" in shown
    card = scorecard.build(store, rid)
    assert scorecard.validate(card) == [] and card["cost"]["unattributed_usd"] == pytest.approx(0.1)


# --------------------------------------------------------------------------- store and demo


def test_an_older_state_file_gains_the_budget_and_scorecard_columns(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, prompt TEXT NOT NULL, repo TEXT NOT NULL, status TEXT NOT NULL,"
        " contract_json TEXT, budget_usd REAL, cost_usd REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL,"
        " updated_at REAL NOT NULL)"
    )
    db.execute("INSERT INTO runs VALUES ('r1', 'p', '/repo', 'done', NULL, 5.0, 0.5, 1.0, 2.0)")
    db.commit()
    db.close()
    store = Store(path)
    run = store.run("r1")
    assert {"buffer_usd", "reserve_usd", "stop_reason", "scorecard_json"} <= set(run)
    card = scorecard.build(store, "r1")  # an old run still has a scorecard
    assert scorecard.validate(card) == [] and card["cost"]["unattributed_usd"] == 0.5


def test_the_textkit_demo_keeps_its_scorecard_in_the_out_folder(tmp_path, monkeypatch, capsys):
    import demo

    monkeypatch.setattr(sys, "argv", ["demo.py", "--out", str(tmp_path / "out")])
    assert demo.main() == 0
    card = json.loads((tmp_path / "out" / "scorecard.json").read_text())
    assert scorecard.validate(card) == [] and FIELDS <= set(card)
    assert card["cost"]["unattributed_usd"] == 0 and "=== scorecard ===" in capsys.readouterr().out
