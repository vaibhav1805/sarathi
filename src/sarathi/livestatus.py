"""Where Sarathi stands for one repo, in a form a status line or the Claude Code mod can show (issue #42).

``for_repo`` looks at three places, newest first: an assisted-mode contract (/sarathi:here), a run started
from Claude Code that waits for the person's approval, and the newest run in the run store for that repo.
It reads only; it starts nothing and costs nothing.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import here
from .store import Store

ACTIVE_RUN = {"running"}
ALERT_KINDS = ("warning", "stop", "council", "security", "budget")
STALE_AFTER = 6 * 3600  # a finished run older than this is not shown
HERE_STAGE = {"started": "shaping", "proposed": "approval", "approved": "work", "stuck": "stuck", "passed": "done"}


def _checks(detail: dict[str, Any] | None) -> tuple[int, int] | None:
    results = (detail or {}).get("results")
    if not isinstance(results, list):
        return None
    blocking = [r for r in results if isinstance(r, dict) and r.get("blocking")]
    return sum(1 for r in blocking if r.get("passed")), len(blocking)


def _run_status(store: Store, repo: Path) -> dict[str, Any] | None:
    root = str(repo)
    for r in store.runs(limit=50):
        try:
            same = Path(r["repo"]).resolve() == repo or str(Path(r["repo"]).resolve()).startswith(root + "/")
        except OSError:
            same = False
        if not same:
            continue
        if r["status"] not in ACTIVE_RUN and time.time() - float(r["updated_at"]) > STALE_AFTER:
            return None
        nodes = store.nodes(r["id"])
        current = next((n for n in reversed(nodes) if n.status == "running"), nodes[-1] if nodes else None)
        checks = None
        for n in reversed(nodes):
            if n.kind == "verify" and n.detail:
                checks = _checks(n.detail)
                if checks:
                    break
        alerts = [
            {"kind": e["kind"], "message": str(e["message"])[:300], "ts": e["ts"]}
            for e in store.events(r["id"])
            if e["kind"] in ALERT_KINDS
        ][-5:]
        return {
            "source": "run",
            "id": r["id"],
            "status": r["status"],
            "stage": current.kind if current else "",
            "attempt": max((n.attempt for n in nodes), default=0),
            "spent_usd": round(float(r["cost_usd"] or 0), 4),
            "budget_usd": r["budget_usd"],
            "checks": {"passed": checks[0], "total": checks[1]} if checks else None,
            "alerts": alerts,
            "updated_at": r["updated_at"],
        }
    return None


def _spent_so_far(job: Any) -> float:
    """What the job's run has cost: the contract is derived (and paid for) before the person is asked."""
    db = getattr(job, "db", "") or ""
    run_id = getattr(job, "run_id", "") or ""
    if not (db and run_id and Path(db).exists()):
        return float(job.cost_usd or 0)
    store = Store(db)
    try:
        return float(store.run(run_id)["cost_usd"] or 0)
    except KeyError:
        return float(job.cost_usd or 0)
    finally:
        store.close()


def _waiting_job(repo: Path) -> dict[str, Any] | None:
    from . import jobs

    try:
        every = jobs.all_jobs()
    except OSError:
        return None
    for j in every:
        if j.status == jobs.WAITING and Path(j.repo).resolve() == repo:
            return {"source": "job", "id": j.id, "status": j.status, "stage": "approval", "attempt": 0,
                    "spent_usd": round(_spent_so_far(j), 4), "budget_usd": j.budget_usd or None, "checks": None,
                    "alerts": [], "updated_at": time.time(), "run_id": j.run_id, "db": j.db}  # fmt: skip
    return None


def for_repo(path: str | Path, db: str | None = None) -> dict[str, Any] | None:
    repo = here.repo_root(path)
    state = here.load(repo)
    if state is not None and state.get("status") in ("started", "proposed", "approved", "stuck", "passed"):
        return {
            "source": "here",
            "id": here.state_path(repo).stem,
            "status": state["status"],
            "stage": HERE_STAGE[state["status"]],
            "attempt": state.get("attempts", 0),
            "spent_usd": None,
            "budget_usd": None,
            "checks": state.get("checks"),
            "alerts": [],
            "mode": here.LABEL,
            "updated_at": state.get("last_check_at") or state.get("proposed_at") or state.get("started_at"),
        }
    job = _waiting_job(repo)
    if job:
        return job
    if db is None:
        from .config import default_db

        db = default_db()
    if not Path(db).exists():
        return None
    store = Store(db)
    try:
        return _run_status(store, repo)
    finally:
        store.close()


def line(status: dict[str, Any] | None) -> str:
    """One short line: `sarathi · verify · try 2 · $14.20/$200 · 31/35 checks`."""
    if not status:
        return ""
    parts = ["sarathi" + (":here" if status["source"] == "here" else ""), status["stage"] or status["status"]]
    if status["source"] == "run" and status["status"] not in ACTIVE_RUN:
        parts[1] = status["status"]
    if status.get("attempt"):
        parts.append(f"try {status['attempt']}")
    spent, budget = status.get("spent_usd"), status.get("budget_usd")
    if spent is not None:
        parts.append(f"${spent:.2f}/${budget:.0f}" if budget else f"${spent:.2f}")
    checks = status.get("checks")
    if checks and checks.get("total"):
        parts.append(f"{checks['passed']}/{checks['total']} checks")
    return " · ".join(parts)


FINISHED = {
    "done": "finished: all checks pass",
    "passed": "finished: all checks pass",
    "contract": "finished: the contract is ready",
    "answered": "finished: the question is answered",
    "failed": "stopped: it failed",
    "stuck": "stuck: the checks still fail",
    "over_budget": "stopped: the budget ran out",
    "council_blocked": "stopped: the council blocked the contract",
    "cancelled": "stopped: cancelled",
    "stopped": "stopped",
}
MAX_NOTICES = 3


def notices(status: dict[str, Any] | None, since: float | None) -> list[str]:
    """What changed after `since`, worth a toast: new alerts, and the run or contract finishing.

    With no `since` (the first look of a session) nothing is new, so old news is never replayed.
    """
    if not status or since is None:
        return []
    name = "sarathi" + (":here" if status["source"] == "here" else "")
    out = [f"{name} {a['kind']}: {a['message'][:160]}" for a in status.get("alerts") or [] if float(a.get("ts") or 0) > since]
    done = FINISHED.get(status.get("status") or "")
    if done and float(status.get("updated_at") or 0) > since:
        out.append(f"{name} {done}")
    return out[-MAX_NOTICES:]


AUDIT_ROWS = 300
VERDICT_KINDS = ("council", "security")
VERDICT_LINES = 8
OPEN_NODE = ("pending", "running")


def _first_line(text: str, limit: int = 200) -> str:
    return (str(text).strip().splitlines() or [""])[0][:limit]


def _run_audit(store: Store, run_id: str) -> list[dict[str, Any]]:
    """One run's activity in time order: stages starting and ending, paid calls, checks, verdicts, gates."""
    nodes = store.nodes(run_id)
    kind_of = {n.id: n.kind for n in nodes}
    rows: list[dict[str, Any]] = []
    for n in nodes:
        try_ = f" (try {n.attempt})" if n.attempt else ""
        rows.append({"ts": n.created_at, "kind": "stage", "stage": n.kind, "text": f"{n.kind}{try_} started: {n.title}"})
        if n.status in OPEN_NODE:
            continue
        cost = f" · ${n.cost_usd:.2f}" if n.cost_usd else ""
        rows.append({"ts": n.updated_at, "kind": "stage", "stage": n.kind, "text": f"{n.kind}{try_} {n.status}{cost}"})
        results = (n.detail or {}).get("results")
        if n.kind == "verify" and isinstance(results, list):
            for r in results:
                if not isinstance(r, dict):
                    continue
                mark = "PASS" if r.get("passed") else "FAIL"
                advisory = "" if r.get("blocking") else " (advisory)"
                rows.append({"ts": n.updated_at, "kind": "check", "stage": n.kind, "text": f"{mark} {r.get('id')}{advisory}"})
    for e in store.events(run_id, costs=True):
        stage = kind_of.get(e["node_id"] or "", "")
        if e["kind"] == "cost":
            texts = [f"model call {e['message']}"]
        elif e["kind"] in VERDICT_KINDS:  # one row per seat or finding, so the verdicts are not cut off
            texts = [ln.strip()[:200] for ln in str(e["message"]).splitlines() if ln.strip()][:VERDICT_LINES]
        else:
            texts = [_first_line(e["message"])]
        rows.extend({"ts": e["ts"], "kind": e["kind"], "stage": stage, "text": t} for t in texts)
    rows.sort(key=lambda r: float(r["ts"] or 0))
    return rows[-AUDIT_ROWS:]


def _here_audit(repo: Path) -> list[dict[str, Any]]:
    state = here.load(repo) or {}
    stage = HERE_STAGE.get(str(state.get("status")), "")
    if state.get("log"):  # written as each step happens, from the task's first moment
        return [{"ts": r.get("ts"), "kind": r.get("kind", ""), "stage": stage, "text": r.get("text", "")} for r in state["log"]]
    rows: list[dict[str, Any]] = []  # a contract kept by a version that had no log
    if state.get("proposed_at"):
        rows.append({"ts": state["proposed_at"], "kind": "contract", "stage": "approval", "text": "contract proposed"})
    if state.get("decided_at"):
        verdict = "rejected" if state.get("status") == "rejected" else "approved"
        rows.append({"ts": state["decided_at"], "kind": "gate", "stage": "approval", "text": f"contract {verdict} by you"})
    checks = state.get("checks") or {}
    if state.get("last_check_at"):
        text = (
            f"Stop hook ran the checks (try {state.get('attempts', 0)}): {checks.get('passed', 0)}/{checks.get('total', 0)} pass"
        )
        rows.append({"ts": state["last_check_at"], "kind": "check", "stage": "work", "text": text})
    return rows


def audit(status: dict[str, Any] | None, path: str | Path, db: str | None = None) -> dict[str, Any]:
    """The activity behind `status`, for the mod's side panel: rows in time order and what is left to spend.

    It reads the run store (or the assisted contract's state); it starts nothing and costs nothing.
    """
    out: dict[str, Any] = {"rows": [], "left_usd": None}
    if not status:
        return out
    if status["source"] == "here":
        out["rows"] = _here_audit(here.repo_root(path))
        return out
    run_id = status["id"]
    waiting = None
    if status["source"] != "run":  # a job waiting for approval: its run already derived the contract
        waiting = {"ts": status.get("updated_at"), "kind": "gate", "stage": "approval", "text": "waiting for your approval"}
        run_id, db = status.get("run_id") or "", status.get("db") or db
    if db is None:
        from .config import default_db

        db = default_db()
    if run_id and Path(db).exists():
        store = Store(db)
        try:
            out["rows"] = _run_audit(store, run_id)
        finally:
            store.close()
    if waiting:
        out["rows"].append(waiting)
    spent, budget = status.get("spent_usd"), status.get("budget_usd")
    if spent is not None and budget:
        out["left_usd"] = round(float(budget) - float(spent), 4)
    return out


def to_json(status: dict[str, Any] | None, since: float | None = None, audit_of: dict[str, Any] | None = None) -> str:
    """The status, plus `line` for a status bar, `notices` since `since` and `now` for the next `since`.

    `audit_of` (from `audit`) adds the activity rows the side panel shows.
    """
    body = dict(status or {})
    body.update(line=line(status), notices=notices(status, since), now=time.time())
    if audit_of is not None:
        body["audit"] = audit_of
    return json.dumps(body)
