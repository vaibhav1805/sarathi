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


def _waiting_job(repo: Path) -> dict[str, Any] | None:
    from . import jobs

    try:
        every = jobs.all_jobs()
    except OSError:
        return None
    for j in every:
        if j.status == jobs.WAITING and Path(j.repo).resolve() == repo:
            return {"source": "job", "id": j.id, "status": j.status, "stage": "approval", "attempt": 0,
                    "spent_usd": round(j.cost_usd, 4), "budget_usd": None, "checks": None, "alerts": [],
                    "updated_at": time.time()}  # fmt: skip
    return None


def for_repo(path: str | Path, db: str | None = None) -> dict[str, Any] | None:
    repo = here.repo_root(path)
    state = here.load(repo)
    if state is not None and state.get("status") in ("proposed", "approved", "stuck", "passed"):
        return {
            "source": "here",
            "id": here.state_path(repo).stem,
            "status": state["status"],
            "stage": {"proposed": "approval", "approved": "work", "stuck": "stuck", "passed": "done"}[state["status"]],
            "attempt": state.get("attempts", 0),
            "spent_usd": None,
            "budget_usd": None,
            "checks": state.get("checks"),
            "alerts": [],
            "mode": here.LABEL,
            "updated_at": state.get("last_check_at") or state.get("proposed_at"),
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


def to_json(status: dict[str, Any] | None, since: float | None = None) -> str:
    """The status, plus `line` for a status bar, `notices` since `since` and `now` for the next `since`."""
    body = dict(status or {})
    body.update(line=line(status), notices=notices(status, since), now=time.time())
    return json.dumps(body)
