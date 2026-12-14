"""The run scorecard: how a run went, measured by the run itself.

Every run writes `scorecard.json` into the run store, outside the repo it changed:
`<the state file's folder>/runs/<run id>/scorecard.json`, and the same JSON on the run's row.

The card is built only from the store (plan-graph nodes and the event log), so `sarathi show`
can print one for any run, also one that was stopped or crashed.

A scorecard has no baseline. It says what one run did; it cannot say Sarathi did better than
Claude Code alone.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import config, retro
from .store import Node, Store

VERSION = 2  # 2: the learning section
FILE = "scorecard.json"

NUM = (int, float)
# The schema, hand-written to keep dependencies small: key -> type, or a nested dict of the same.
SCHEMA: dict[str, Any] = {
    "version": int,
    "run_id": str,
    "status": str,
    "stop_reason": (str, type(None)),  # set when money stopped the run, or the worker said it needs a person
    "checks": {
        "blocking_passed": int,
        "blocking_total": int,
        "baseline_failed": int,  # blocking checks that failed before any work
        "attempts": int,
        "sent_back": {"stop_hook": int, "verifier": int},  # who sent the work back, and how often
    },
    "findings": {
        "council": {"raised": int, "fixed": int, "dismissed": int, "open": int},
        "security": {"raised": int, "fixed": int, "dismissed": int, "open": int},
    },
    "stages": list,  # one STAGE entry per stage of the loop
    "cost": {
        "total_usd": NUM,
        "by_stage": dict,  # plan-graph node kind -> USD
        "unattributed_usd": NUM,  # total minus what sits on a node
        "cap_usd": (*NUM, type(None)),
        "buffer_usd": NUM,
        "buffer_used_usd": NUM,
        "reserve_usd": NUM,
    },
    "questions": {"gates_asked": int, "approvals": int, "contract_edits": int},
    "time": {"total_seconds": NUM, "by_stage": dict},  # node kind -> seconds
    # learning mode (retro.py): what the retro found in this run's record; zeros when no retro ran
    "learning": {"retro_ran": bool, "incidents": int, "by_detector": dict, "new": int, "repeats": int, "model_cost_usd": NUM},
}
STAGE: dict[str, Any] = {
    "stage": str,
    "ran": bool,
    "cost_usd": NUM,
    "changed_outcome": (bool, type(None)),  # None: could not tell
    "how": str,
    "failed": bool,
}


# --------------------------------------------------------------------------- build


def build(store: Store, run_id: str) -> dict[str, Any]:
    """The scorecard of one run, from the store alone."""
    run = store.run(run_id)
    nodes = store.nodes(run_id)
    events = store.events(run_id)
    return {
        "version": VERSION,
        "run_id": run_id,
        "status": run["status"],
        "stop_reason": run.get("stop_reason") or None,
        "checks": _checks(nodes, events),
        "findings": {
            "council": _findings([n for n in nodes if n.kind == "council"]),
            "security": _findings([n for n in nodes if n.kind == "security"]),
        },
        "stages": _stages(nodes),
        "cost": _cost(run, nodes),
        "questions": _questions(nodes, events),
        "time": _time(run, nodes),
        "learning": retro.learning_section(store, run_id),
    }


def _blocking(node: Node) -> list[dict[str, Any]]:
    return [r for r in node.detail.get("results") or [] if r.get("blocking", True)]


def _checks(nodes: list[Node], events: list[dict[str, Any]]) -> dict[str, Any]:
    verifies = [n for n in nodes if n.kind == "verify" and "results" in n.detail]
    baseline = [n for n in verifies if n.title.startswith("Baseline")]
    later = [n for n in verifies if not n.title.startswith("Baseline")]
    last = _blocking(later[-1]) if later else []
    return {
        "blocking_passed": sum(1 for r in last if r.get("passed")),
        "blocking_total": len(last),
        "baseline_failed": sum(1 for r in _blocking(baseline[0]) if not r.get("passed")) if baseline else 0,
        "attempts": max((n.attempt for n in nodes if n.kind == "implement"), default=0),
        "sent_back": {
            # the Stop hook blocks the worker mid-attempt; a failed verification ends the attempt
            "stop_hook": sum(1 for e in events if e["kind"] == "stop-check" and e["message"].startswith("worker sent back")),
            "verifier": sum(1 for n in later if n.status == "failed"),
        },
    }


def _findings(nodes: list[Node]) -> dict[str, int]:
    """Reviewer findings over every review round of these nodes.

    raised: distinct findings. fixed: blocking findings the same seat no longer raised when it
    looked again at the same gate. open: blocking findings still standing at that seat's last
    look. dismissed: findings that did not block; they are kept as notes and nothing was sent back."""
    rounds: dict[tuple[str, str], list[dict[tuple[str, str], bool]]] = {}
    for n in nodes:
        gate = "plan" if "plan" in n.title else "change"
        for seat in n.detail.get("seats") or []:
            found = {}
            for f in seat.get("findings") or []:
                found[(str(f.get("issue", "")), str(f.get("evidence", "")))] = f.get("severity") == "blocker"
            if seat.get("verdict") == "object" and not any(found.values()):
                found[(str(seat.get("reason", "")), "")] = True  # an objection with no finding marked as blocking
            rounds.setdefault((gate, str(seat.get("lens", ""))), []).append(found)
    out = {"raised": 0, "fixed": 0, "dismissed": 0, "open": 0}
    for looks in rounds.values():
        seen: dict[tuple[str, str], bool] = {}
        for found in looks:
            for key, blocks in found.items():
                seen[key] = seen.get(key, False) or blocks
        for key, blocks in seen.items():
            out["raised"] += 1
            if not blocks:
                out["dismissed"] += 1
            elif key in looks[-1]:
                out["open"] += 1
            else:
                out["fixed"] += 1
    return out


def _stages(nodes: list[Node]) -> list[dict[str, Any]]:
    """Which stages ran, their cost and which changed the outcome: the run's effect record."""
    effects: list[dict[str, Any]] = []
    for n in nodes:
        if n.kind == "loop" and "effects" in n.detail:
            effects = n.detail["effects"]
    return [
        {
            "stage": str(e.get("stage", "")),
            "ran": bool(e.get("ran")),
            "cost_usd": round(float(e.get("cost_usd") or 0.0), 6),
            "changed_outcome": e.get("changed_outcome"),
            "how": str(e.get("how", "")),
            "failed": bool(e.get("failed")),
        }
        for e in effects
    ]


def _cost(run: dict[str, Any], nodes: list[Node]) -> dict[str, Any]:
    by_stage: dict[str, float] = {}
    for n in nodes:
        if n.cost_usd:
            by_stage[n.kind] = by_stage.get(n.kind, 0.0) + n.cost_usd
    by_stage = {k: round(v, 6) for k, v in by_stage.items()}
    total = round(run["cost_usd"], 6)
    cap = run.get("budget_usd")
    buffer = run.get("buffer_usd") or 0.0
    return {
        "total_usd": total,
        "by_stage": by_stage,
        "unattributed_usd": round(total - sum(by_stage.values()), 6),
        "cap_usd": cap,
        "buffer_usd": buffer,
        "buffer_used_usd": round(max(0.0, min(buffer, total - cap)), 6) if cap is not None else 0.0,
        "reserve_usd": round(run.get("reserve_usd") or 0.0, 6),
    }


def _questions(nodes: list[Node], events: list[dict[str, Any]]) -> dict[str, int]:
    asks = [json.loads(e["data_json"]) if e.get("data_json") else {} for e in events if e["kind"] == "ask"]
    refined = sum(1 for n in nodes if n.kind == "refine" and n.detail.get("applied"))
    added = sum(len(n.detail.get("added") or []) for n in nodes if n.kind in ("council", "security"))
    return {
        "gates_asked": len(asks),  # the contract approval, and each check a reviewer wanted replaced
        "approvals": sum(1 for a in asks if a.get("approved")),
        "contract_edits": refined + added,  # checks refined, and checks reviewers added
    }


def _time(run: dict[str, Any], nodes: list[Node]) -> dict[str, Any]:
    by_stage: dict[str, float] = {}
    for n in nodes:
        by_stage[n.kind] = by_stage.get(n.kind, 0.0) + max(0.0, n.updated_at - n.created_at)
    return {
        "total_seconds": round(max(0.0, run["updated_at"] - run["created_at"]), 3),
        "by_stage": {k: round(v, 3) for k, v in by_stage.items()},
    }


# --------------------------------------------------------------------------- validate


def validate(card: Any) -> list[str]:
    """What is wrong with a scorecard; an empty list when it is valid."""
    if not isinstance(card, dict):
        return ["the scorecard is not an object"]
    bad = _fits(card, SCHEMA, "")
    for i, s in enumerate(card.get("stages") if isinstance(card.get("stages"), list) else []):
        bad += _fits(s, STAGE, f"stages[{i}].") if isinstance(s, dict) else [f"stages[{i}] is not an object"]
    for field in ("cost.by_stage", "time.by_stage"):
        top, key = field.split(".")
        table = card.get(top, {}).get(key) if isinstance(card.get(top), dict) else None
        for k, v in table.items() if isinstance(table, dict) else []:
            if not isinstance(k, str) or not _is(v, NUM):
                bad.append(f"{field}.{k} is not a number")
    return bad


def _is(value: Any, kind: Any) -> bool:
    if isinstance(value, bool):  # bool is an int in Python; a count or a cost must not be one
        return kind is bool or (isinstance(kind, tuple) and bool in kind)
    return isinstance(value, kind)


def _fits(obj: dict[str, Any], schema: dict[str, Any], at: str) -> list[str]:
    bad = []
    for key, kind in schema.items():
        if key not in obj:
            bad.append(f"{at}{key} is missing")
        elif isinstance(kind, dict):
            bad += _fits(obj[key], kind, f"{at}{key}.") if isinstance(obj[key], dict) else [f"{at}{key} is not an object"]
        elif not _is(obj[key], kind):
            bad.append(f"{at}{key} has the wrong type ({type(obj[key]).__name__})")
    return bad


# --------------------------------------------------------------------------- render


def render_spend(card: dict[str, Any]) -> str:
    """Spend by stage, then the cap, the buffer used and the floor reserve."""
    k = card["cost"]
    out = ["spend by stage:"]
    out += [f"  {kind:<10} ${usd:.4f}" for kind, usd in k["by_stage"].items()] or ["  (nothing spent)"]
    if abs(k["unattributed_usd"]) >= 1e-6:
        out.append(f"  {'(no stage)':<10} ${k['unattributed_usd']:.4f}")
    cap = "none" if k["cap_usd"] is None else f"${k['cap_usd']:.2f}"
    out.append(
        f"  total ${k['total_usd']:.4f} | cap {cap} | buffer used ${k['buffer_used_usd']:.2f} of ${k['buffer_usd']:.2f}"
        f" | floor reserve ${k['reserve_usd']:.2f}"
    )
    return "\n".join(out)


def render(card: dict[str, Any]) -> str:
    """The scorecard as text, for `sarathi show`."""
    c, q, t = card["checks"], card["questions"], card["time"]
    back = c["sent_back"]
    out = [
        f"scorecard ({card['status']}):",
        f"  checks: {c['blocking_passed']} of {c['blocking_total']} blocking checks pass; {c['baseline_failed']} failed "
        f"before any work; {c['attempts']} attempt(s); work sent back {back['stop_hook']}x by the Stop hook, "
        f"{back['verifier']}x by the verifier",
    ]
    for who in ("council", "security"):
        f = card["findings"][who]
        out.append(
            f"  {who} findings: {f['raised']} raised, {f['fixed']} fixed, {f['dismissed']} dismissed"
            + (f", {f['open']} still open" if f["open"] else "")
        )
    out.append("  stages:" + ("" if card["stages"] else " none recorded"))
    marks = {True: "changed the outcome", False: "changed nothing", None: "effect unknown"}
    for s in card["stages"]:
        state = "did not run" if not s["ran"] else ("FAILED" if s["failed"] else marks[s["changed_outcome"]])
        out.append(f"    {s['stage']}: {state}; {s['how']} (${s['cost_usd']:.4f})")
    out += ["  " + line for line in render_spend(card).splitlines()]
    out.append(f"  questions to you: {q['gates_asked']} asked, {q['approvals']} approved; {q['contract_edits']} contract edit(s)")
    times = ", ".join(f"{kind} {sec:.1f}s" for kind, sec in t["by_stage"].items() if sec >= 0.05)
    out.append(f"  time: {t['total_seconds']:.1f}s in all" + (f" ({times})" if times else ""))
    return "\n".join(out)


# --------------------------------------------------------------------------- write


def run_dir(store: Store, run_id: str) -> Path:
    """Where a run's records are kept: beside the state file, never inside the repo the run changed."""
    repo = Path(store.run(run_id)["repo"]).resolve()
    base = None if store.path == ":memory:" else Path(store.path).resolve().parent
    if base is None or base == repo or repo in base.parents:
        base = config.home()
    return base / "runs" / run_id


def write(store: Store, run_id: str, extra_dir: str | Path | None = None) -> tuple[dict[str, Any], str]:
    """Build the run's scorecard and keep it: on the run's row and as `scorecard.json` in the run store.

    `extra_dir` gets a copy too (the demos' `--out` folder). Returns the card and the file's path."""
    card = build(store, run_id)
    text = json.dumps(card, indent=2) + "\n"
    store.set_run(run_id, scorecard_json=text)
    dirs = [run_dir(store, run_id)] + ([Path(extra_dir)] if extra_dir else [])
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
        (d / FILE).write_text(text)
    return card, str(dirs[0] / FILE)
