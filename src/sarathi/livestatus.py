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


AUDIT_ROWS = 600
OPEN_NODE = ("pending", "running")
VERDICT_LINES = 8
MAX_FOUND = 6  # findings listed per stage before "... and N more"
# Each row carries a tone, which the panel turns into a colour:
# head (a stage or task starting), ok, bad, warn, money, note (the session's own words), gate, info, dim.
HERE_GROUP = {
    "task": "task", "lessons": "task", "contract": "contract", "gate": "gate", "check": "verify", "file": "work",
    "review": "review", "retro": "retro",
}  # fmt: skip


def _first_line(text: str, limit: int = 200) -> str:
    return (str(text).strip().splitlines() or [""])[0][:limit]


def _short(text: Any, limit: int = 220) -> str:
    return " ".join(str(text or "").split())[:limit]


def _some(items: list[Any], label: str, limit: int = MAX_FOUND) -> list[str]:
    """`label: item` for the first few items, then how many were left out."""
    rows = [f"{label}: {_short(i)}" for i in items[:limit] if _short(i)]
    if len(items) > limit:
        rows.append(f"... and {len(items) - limit} more {label}(s)")
    return rows


def _seat_rows(detail: dict[str, Any]) -> list[tuple[str, str]]:
    """A council or security node: each seat's verdict and reason, its findings and the checks it added."""
    rows: list[tuple[str, str]] = []
    for seat in detail.get("seats") or []:
        if not isinstance(seat, dict):
            continue
        verdict = str(seat.get("verdict", ""))
        tone = "ok" if verdict == "approve" else "bad" if verdict in ("object", "error") else "info"
        rows.append((tone, f"{seat.get('lens')} reviewer: {verdict}. {_short(seat.get('reason'), 260)}"))
        for f in (seat.get("findings") or [])[:3]:
            if isinstance(f, dict):
                level = str(f.get("severity") or f.get("level") or "note")
                rows.append(
                    (
                        "warn" if level in ("critical", "high", "medium") else "info",
                        f"finding ({level}): {_short(f.get('issue'))}",
                    )
                )
        for c in seat.get("added") or []:
            cid = c.get("id") if isinstance(c, dict) else c
            rows.append(("info", f"added check: {cid}"))
    return rows


def _found(kind: str, d: dict[str, Any]) -> list[tuple[str, str]]:
    """What a stage discovered, explored, researched or reviewed, from the detail it stored. (tone, text) rows."""
    info = lambda texts: [("info", t) for t in texts]  # noqa: E731
    if not isinstance(d, dict) or not d:
        return []
    rows: list[tuple[str, str]] = []
    if kind == "context":
        tests = ", ".join(d.get("tests") or []) or "none found"
        rows += info([f"repo context: {d.get('files', 0)} file(s); test command: {tests}"])
    elif kind == "ticket":
        rows += info([f"ticket {d.get('key', '')}: {_short(d.get('title'))}", *_some(d.get("gaps") or [], "left open")])
    elif kind == "discover":
        items = [f"{i.get('ref')} ({_short(i.get('why'), 90)})" for i in d.get("items") or [] if isinstance(i, dict)]
        rows += info([f"searched for: {', '.join(d.get('terms') or [])[:200]}", *_some(items, "discovered")])
    elif kind == "impact":
        rows += info(
            [f"impact: {len(d.get('services') or [])} service(s) changed, {len(d.get('callers') or [])} caller(s) to protect"]
        )
        rows += info(_some([c.get("edge", c) if isinstance(c, dict) else c for c in d.get("callers") or []], "caller"))
    elif kind == "explore":
        tools = ", ".join(d.get("local_tools") or []) or "none"
        servers = ", ".join(m.get("name", "") for m in d.get("mcp_servers") or [] if isinstance(m, dict)) or "none"
        items = [f"{i.get('ref')}: {_short(i.get('why'), 120)}" for i in d.get("items") or [] if isinstance(i, dict)]
        rows += info([f"explored: MCP servers {servers}; local tools {tools}", *_some(items, "explored")])
    elif kind == "relevance":
        dropped = [f"{i.get('ref')}" for i in d.get("dropped") or [] if isinstance(i, dict)]
        rows += info([f"relevance: kept {d.get('kept', 0)}, dropped {len(dropped)}", *_some(dropped, "dropped", 3)])
    elif kind == "research":
        if d.get("answer"):
            rows += info([f"answer: {_short(d['answer'], 300)}"])
        rows += info([f"researched: {_short(d.get('summary'), 300)}"] if d.get("summary") else [])
        rows += info(_some(d.get("requirements") or [], "requirement", 10))
        rows += [("warn", t) for t in _some(d.get("open_questions") or [], "left open", 5)]
        art = [f"{a.get('name')}: {_short(a.get('fit'), 100)}" for a in d.get("prior_art") or [] if isinstance(a, dict)]
        rows += info(_some(art, "prior art", 5))
    elif kind == "design":
        rows += info([f"design: {_short(d.get('approach'), 320)}"] if d.get("approach") else [])
        if d.get("files"):
            rows += info(["files to touch: " + ", ".join(map(str, d["files"]))[:220]])
        rows += info(
            _some(
                [
                    f"{a.get('option')} ({_short(a.get('why_not'), 90)})"
                    for a in d.get("alternatives") or []
                    if isinstance(a, dict)
                ],
                "rejected",
                3,
            )
        )
        rows += [("warn", t) for t in _some(d.get("risks") or [], "risk", 4)]
        dec = d.get("decision")
        if isinstance(dec, dict) and dec.get("question"):
            rows.append(("warn", f"decision for you: {_short(dec['question'])} Chosen: {_short(dec.get('chosen'))}"))
    elif kind == "contract" and d.get("criteria"):
        crit = [c for c in d["criteria"] if isinstance(c, dict)]
        blocking = sum(1 for c in crit if c.get("blocking", True))
        rows += info([f"goal: {_short(d.get('goal'), 300)}", f"contract: {len(crit)} check(s), {blocking} blocking"])
        rows += info(_some([f"{c.get('id')} ({_short(c.get('description'), 110)})" for c in crit], "check", 12))
    elif kind in ("council", "security"):
        rows += _seat_rows(d)
    elif kind == "implement":
        if d.get("summary"):
            rows += info([f"worker says: {_short(d['summary'], 320)}"])
        if d.get("stop_blocks"):
            rows.append(("warn", f"the Stop hook sent the worker back {d['stop_blocks']} time(s)"))
    elif kind == "deliver":
        rows.append(("ok", f"delivered: {_short(d.get('note') or d.get('branch'))}"))
    elif kind == "loop":
        for c in d.get("stages") or []:
            if isinstance(c, dict):
                rows.append(("info", f"runs {c.get('stage')}: {_short(c.get('reason'), 180)} ({c.get('source')})"))
        for c in d.get("skipped") or []:
            if isinstance(c, dict):
                rows.append(("dim", f"skips {c.get('stage')}: {_short(c.get('reason'), 180)}"))
        if d.get("added"):
            rows.append(("info", f"added {d['added']}: {_short(d.get('reason'))}"))
        for e in d.get("effects") or []:
            if isinstance(e, dict) and e.get("ran"):
                tone = "ok" if e.get("changed_outcome") else "dim"
                rows.append((tone, f"effect of {e.get('stage')}: {_short(e.get('how'))} (${float(e.get('cost_usd') or 0):.2f})"))
    if d.get("error"):
        rows.append(("bad", f"error: {_short(d['error'], 300)}"))
    if d.get("reason") and kind not in ("loop",) and not rows:
        rows.append(("dim", f"{_short(d['reason'])}"))
    return rows


EVENT_TONE = {
    "warning": "warn",
    "stop": "bad",
    "budget": "warn",
    "file": "info",
    "research": "info",
    "ask": "gate",
    "run": "head",
}
SUMMED_UP = ("loop", "council", "security")  # events the stage's own rows already tell in full


def _run_audit(store: Store, run_id: str) -> list[dict[str, Any]]:
    """One run's activity in time order: what each stage found and decided, paid calls, checks, files, gates."""
    nodes = store.nodes(run_id)
    kind_of = {n.id: n.kind for n in nodes}
    told = {n.id for n in nodes if n.status not in OPEN_NODE and _found(n.kind, n.detail or {})}
    rows: list[dict[str, Any]] = []

    def add(ts: Any, kind: str, stage: str, text: str, tone: str) -> None:
        rows.append({"ts": ts, "kind": kind, "stage": stage, "text": text, "tone": tone})

    for n in nodes:
        try_ = f" (try {n.attempt})" if n.attempt else ""
        add(n.created_at, "stage", n.kind, f"{n.kind}{try_} started: {n.title}", "head")
        if n.status in OPEN_NODE:
            continue
        for tone, text in _found(n.kind, n.detail or {}):
            add(n.updated_at, "found", n.kind, text, tone)
        results = (n.detail or {}).get("results")
        if n.kind == "verify" and isinstance(results, list):
            for r in results:
                if not isinstance(r, dict):
                    continue
                ok = bool(r.get("passed"))
                advisory = "" if r.get("blocking") else " (advisory)"
                detail = _short(str(r.get("detail") or "").splitlines()[0], 160) if r.get("detail") else ""
                why = f": {detail}" if detail and not ok else ""
                add(
                    n.updated_at,
                    "check",
                    n.kind,
                    f"{'PASS' if ok else 'FAIL'} {r.get('id')}{advisory}{why}",
                    "ok" if ok else "bad",
                )
        cost = f" · ${n.cost_usd:.2f}" if n.cost_usd else ""
        tone = "bad" if n.status in ("failed", "stopped") else "dim" if n.status == "skipped" else "ok"
        add(n.updated_at, "stage", n.kind, f"{n.kind}{try_} {n.status}{cost}", tone)
    for e in store.events(run_id, costs=True):
        stage = kind_of.get(e["node_id"] or "", "")
        kind, message = e["kind"], str(e["message"])
        if kind == "cost":
            add(e["ts"], kind, stage, f"model call {message}", "money")
        elif kind in SUMMED_UP and e["node_id"] in told:
            continue  # the stage's own rows (its plan, each seat's verdict) already say this in full
        elif kind in SUMMED_UP:
            for text in [ln.strip()[:200] for ln in message.splitlines() if ln.strip()][:VERDICT_LINES]:
                add(e["ts"], kind, stage, text, "info")
        elif kind == "stop-check":
            add(e["ts"], kind, stage, _first_line(message), "ok" if "pass" in message else "warn")
        elif kind == "run":
            tone = (
                "ok"
                if "done" in message or message == "started"
                else "bad"
                if ("failed" in message or "stopped" in message)
                else "head"
            )
            add(e["ts"], kind, stage, _first_line(message), "head" if message == "started" else tone)
        else:
            add(e["ts"], kind, stage, _first_line(message), EVENT_TONE.get(kind, "info"))
    rows.sort(key=lambda r: float(r["ts"] or 0))
    return rows[-AUDIT_ROWS:]


def _here_tone(kind: str, text: str) -> str:
    if kind == "check":
        return "bad" if text.startswith("FAIL") else "ok" if text.startswith("PASS") else "info"
    if kind == "review":
        return "ok" if "VERDICT: approve" in text or "pprove" in text[:60] else "bad" if "bject" in text[:80] else "info"
    if kind == "gate":
        return (
            "bad"
            if text.startswith(("stuck", "contract rejected"))
            else "ok"
            if text.startswith(("done", "contract approved"))
            else "gate"
        )
    return {"task": "head", "contract": "head", "note": "note", "research": "info", "file": "info", "warning": "warn"}.get(
        kind, "info"
    )


def _here_row(row: dict[str, Any], stage: str) -> dict[str, Any]:
    kind, text = str(row.get("kind", "")), str(row.get("text", ""))
    group = HERE_GROUP.get(kind) or ("research" if kind == "research" else text.split(":", 1)[0] if kind == "note" else stage)
    return {"ts": row.get("ts"), "kind": kind, "stage": group, "text": text, "tone": _here_tone(kind, text)}


def _here_audit(repo: Path) -> list[dict[str, Any]]:
    state = here.load(repo) or {}
    stage = HERE_STAGE.get(str(state.get("status")), "")
    if state.get("log"):  # written as each step happens, from the task's first moment
        return [_here_row(r, stage) for r in state["log"]]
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
        waiting = {
            "ts": status.get("updated_at"),
            "kind": "gate",
            "stage": "approval",
            "text": "waiting for your approval",
            "tone": "gate",
        }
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
