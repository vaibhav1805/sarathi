"""A run whose process dies (Ctrl-C, SIGTERM, a crash, a kill -9) must not show "running" forever,
and what is known of the spend in progress is recorded."""

from __future__ import annotations

import socket
import subprocess
import sys

import claude_agent_sdk
import pytest
from claude_agent_sdk import AssistantMessage, TextBlock
from demo import FAKE_CONTRACT

from sarathi import backends
from sarathi.backends import ClaudeBackend, FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _running(store: Store, pid, host=None, age: float = 0.0) -> tuple[str, str]:
    rid = store.create_run("x", "/repo", None)
    nid = store.add_node(rid, "implement", "work")
    store.set_node(nid, "running")
    store.db.execute(
        "UPDATE runs SET pid=?, host=?, updated_at=updated_at-? WHERE id=?",
        (pid, host or socket.gethostname(), age, rid),
    )
    store.db.commit()
    return rid, nid


def test_a_run_whose_process_is_gone_is_marked_stopped(tmp_path):
    db = tmp_path / "s.db"
    rid, nid = _running(Store(db), _dead_pid())
    store = Store(db)  # opening the state file looks for orphans
    assert store.reaped == [rid]
    assert store.run(rid)["status"] == "stopped"
    node = next(n for n in store.nodes(rid) if n.id == nid)
    assert node.status == "stopped" and "is gone" in node.detail["error"]
    assert any("not in its cost" in e["message"] for e in store.events(rid))


def test_a_live_run_and_another_hosts_run_are_left_alone(tmp_path):
    db = tmp_path / "s.db"
    s = Store(db)
    live, _ = _running(s, None)
    s.db.execute("UPDATE runs SET pid=NULL WHERE id=?", (live,))  # fresh, from an older Sarathi
    mine = s.create_run("y", "/repo", None)  # this process: alive
    other, _ = _running(s, _dead_pid(), host="some-other-host")
    s.db.commit()
    store = Store(db)
    assert store.reaped == []
    assert {store.run(r)["status"] for r in (live, mine, other)} == {"running"}


def test_an_old_run_with_no_process_recorded_is_stopped_once_stale(tmp_path):
    db = tmp_path / "s.db"
    s = Store(db)
    rid, _ = _running(s, None, age=7200)
    s.db.execute("UPDATE runs SET pid=NULL WHERE id=?", (rid,))
    s.db.commit()
    assert Store(db).run(rid)["status"] == "stopped"


def test_an_older_state_file_gains_the_process_columns(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, prompt TEXT NOT NULL, repo TEXT NOT NULL, status TEXT NOT NULL,"
        " contract_json TEXT, budget_usd REAL, cost_usd REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL,"
        " updated_at REAL NOT NULL)"
    )
    con.execute("INSERT INTO runs VALUES ('r1','p','/repo','running',NULL,NULL,0.5,0,0)")
    con.commit()
    con.close()
    store = Store(db)
    assert store.run("r1")["status"] == "stopped" and store.run("r1")["cost_usd"] == 0.5
    rid = store.create_run("x", "/repo", None)
    assert store.run(rid)["pid"] and store.run(rid)["host"]


def _killed_in_work(repo, _turn):
    backends._INFLIGHT.usage = {
        "model": "m",
        "input_tokens": 1200,
        "output_tokens": 300,
        "cache_read_input_tokens": 5000,
        "cache_creation_input_tokens": 0,
    }
    raise KeyboardInterrupt


def test_a_run_killed_mid_stage_is_stopped_with_the_tokens_in_progress(sample_repo, tmp_path):
    store = Store(tmp_path / "s.db")
    cmd = Commander(FakeBackend(FAKE_CONTRACT, steps=[_killed_in_work]), store, RunConfig(deliver=False))
    with pytest.raises(KeyboardInterrupt):
        cmd.run("x", sample_repo)
    run = store.run(cmd.run_id)
    assert run["status"] == "stopped"
    assert "running" not in {n.status for n in store.nodes(cmd.run_id)}
    last = store.events(cmd.run_id)[-1]
    assert "1200 input" in last["message"] and "not in the run's cost" in last["message"]
    assert '"output_tokens": 300' in last["data_json"]
    assert backends.inflight_usage() is None


def _crash(repo, _turn):
    raise ValueError("boom")


def test_a_crash_marks_the_run_failed(sample_repo, tmp_path):
    store = Store(tmp_path / "s.db")
    cmd = Commander(FakeBackend(FAKE_CONTRACT, steps=[_crash]), store, RunConfig(deliver=False))
    with pytest.raises(ValueError):
        cmd.run("x", sample_repo)
    assert store.run(cmd.run_id)["status"] == "failed"
    assert "boom" in [e for e in store.events(cmd.run_id) if e["kind"] == "run"][-1]["message"]


def test_the_sdk_call_counts_tokens_until_it_is_killed(monkeypatch, tmp_path):
    def query(*, prompt, options):
        async def gen():
            for mid in ("a", "a", "b"):  # two blocks of message a repeat its usage
                yield AssistantMessage(
                    content=[TextBlock(text="...")],
                    model="m",
                    message_id=mid,
                    usage={"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 0},
                )
            raise KeyboardInterrupt

        return gen()

    monkeypatch.setattr(claude_agent_sdk, "query", query)
    with pytest.raises(KeyboardInterrupt):
        ClaudeBackend._run("p", object())
    usage = backends.inflight_usage()
    assert usage["input_tokens"] == 200 and usage["output_tokens"] == 20 and usage["model"] == "m"
    backends.clear_inflight()
