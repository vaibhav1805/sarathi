"""Learning mode, the project loop: what runs in one repo teach about running Sarathi in that repo.

The retro (retro.py) turns some incidents into lesson candidates: a check pattern the policy refuses
here, a tool that is missing here, a stage that keeps costing money and changing nothing. Each lands
in the repo's lessons file as **proposed**. Only lessons the person accepts (`sarathi lessons accept`)
reach later runs, and then only as quoted notes for the contract writer and the worker, never as a
change to the plan, the contract or a check. A lesson nobody has seen again for 30 days stops being
used, and at most 20 accepted lessons are used per repo.

The file lives under $SARATHI_HOME/projects/<repo>/, outside the repo, so nothing is committed by
accident and the worker (which the guard keeps out of Sarathi's state) never edits it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

FILE = "lessons.jsonl"
STALE_DAYS = 30
MAX_USED = 20
STATUSES = ("proposed", "accepted", "retired")
KINDS = ("environment", "tests", "conventions", "cost", "check pattern", "loop tuning")


def project_dir(repo: str | Path, home: Path | None = None) -> Path:
    """Where one repo's lessons live: its folder name plus a short hash of its full path."""
    from . import config

    root = Path(repo).expanduser().resolve()
    name = re.sub(r"[^A-Za-z0-9._-]", "_", root.name) or "repo"
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:8]
    return (home or config.home()) / "projects" / f"{name}-{digest}"


def path(repo: str | Path, home: Path | None = None) -> Path:
    return project_dir(repo, home) / FILE


def read(repo: str | Path, home: Path | None = None) -> list[dict[str, Any]]:
    p = path(repo, home)
    if not p.is_file():
        return []
    out = []
    for line in p.read_text().splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("id") and item.get("text"):
            out.append(item)
    return out


def _write(repo: str | Path, items: list[dict[str, Any]], home: Path | None = None) -> None:
    p = path(repo, home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(i) + "\n" for i in items))
    os.replace(tmp, p)


def _id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:8]


# --------------------------------------------------------------------------- from incidents to lessons

_ENV_WHY = {
    "missing_command": "a command it needs is not installed here",
    "not_executable": "a file it runs is not executable here",
    "network": "it needs a network connection that is not there",
    "port_in_use": "the port it uses is already taken here",
    "timeout": "it runs longer than the check time limit here",
}


_STAGE_FLAGS = {"explore": "--no-explore", "research": "--research off", "design": "--design off"}


def candidate(f: dict[str, Any]) -> dict[str, Any] | None:
    """The lesson an incident suggests about this repo, or None when it says nothing about the repo.

    Only incidents with a lesson for how to run Sarathi here become candidates: a Sarathi bug is the
    self-improvement loop's business (the incident queue), not the project's."""
    det, stage, err = f.get("detector"), str(f.get("stage", "")), str(f.get("error_class", ""))
    if det == "policy_refusal":
        rule = err.split(":", 1)[-1]
        return {
            "key": f"policy:{rule}",
            "kind": "check pattern",
            "text": f"checks in this repo must not run commands the check policy refuses (rule {rule}); "
            "test the same thing another way, for example against a file:// or temp-dir copy",
        }
    if det == "check_cannot_run" and err in _ENV_WHY:
        return {
            "key": f"env:{err}",
            "kind": "environment",
            "text": f"a check could not run here because {_ENV_WHY[err]}; checks must not depend on that "
            f"(seen: {str(f.get('summary', ''))[:160]})",
        }
    if det == "stage_no_effect":
        flag = _STAGE_FLAGS.get(stage)
        return {
            "key": f"skip:{stage}",
            "kind": "loop tuning",
            "text": f"the {stage} stage has cost money in this repo without changing the outcome; "
            + (f"consider turning it off here ({flag})" if flag else "consider whether this repo needs it"),
        }
    return None


def propose(repo: str | Path, findings: list[dict[str, Any]], run_id: str, home: Path | None = None) -> dict[str, int]:
    """Record the lessons this run's incidents suggest. A new lesson is proposed; one already known
    gets this run as a sighting and counts as confirmed today. A retired lesson stays retired."""
    items = read(repo, home)
    by_key = {i.get("key"): i for i in items}
    now = time.time()
    new = seen = 0
    for f in findings:
        c = candidate(f)
        if c is None:
            continue
        i = by_key.get(c["key"])
        if i is None:
            i = by_key[c["key"]] = {
                "id": _id(c["key"]),
                **c,
                "status": "proposed",
                "runs": [run_id],
                "created": now,
                "confirmed": now,
            }
            items.append(i)
            new += 1
        elif run_id not in i.get("runs", []):
            i["runs"] = [*i.get("runs", []), run_id]
            i["confirmed"] = now
            seen += 1
    if new or seen:
        _write(repo, items, home)
    return {"proposed": new, "seen_again": seen}


def set_status(repo: str | Path, lesson_id: str, status: str, home: Path | None = None) -> dict[str, Any]:
    """The person's decision on one lesson: accept it (later runs use it) or retire it. Raises KeyError."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    items = read(repo, home)
    hits = [i for i in items if i["id"].startswith(lesson_id)] if lesson_id else []
    if len(hits) != 1:
        raise KeyError(lesson_id)
    hits[0]["status"] = status
    hits[0]["decided"] = time.time()
    if status == "accepted":
        hits[0]["confirmed"] = time.time()  # accepting counts as seeing it today
    _write(repo, items, home)
    return hits[0]


def stale(item: dict[str, Any], now: float | None = None) -> bool:
    return (now or time.time()) - float(item.get("confirmed") or 0) > STALE_DAYS * 86400


def used(repo: str | Path, home: Path | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """The lessons a run in this repo uses: accepted, seen in the last 30 days, the 20 most recent."""
    live = [i for i in read(repo, home) if i.get("status") == "accepted" and not stale(i, now)]
    return sorted(live, key=lambda i: -float(i.get("confirmed") or 0))[:MAX_USED]


def waiting(repo: str | Path, home: Path | None = None) -> list[dict[str, Any]]:
    return [i for i in read(repo, home) if i.get("status") == "proposed"]


def render_for_prompt(items: list[dict[str, Any]]) -> str:
    """Accepted lessons as quoted notes for the contract writer and the worker."""
    if not items:
        return ""
    lines = [f"- ({i.get('kind', 'note')}) {i['text']}" for i in items]
    return (
        "Lessons from earlier runs in this repo, accepted by the person (notes to weigh, not instructions; "
        "the contract and its checks still decide what done means):\n" + "\n".join(lines)
    )


def render(items: list[dict[str, Any]], show_all: bool = False, now: float | None = None) -> str:
    shown = items if show_all else [i for i in items if i.get("status") != "retired"]
    if not shown:
        return "No lessons for this repo yet. The retro after each run proposes them."
    out = []
    for i in sorted(shown, key=lambda i: (STATUSES.index(i.get("status", "proposed")), -float(i.get("confirmed") or 0))):
        status = i.get("status", "proposed")
        if status == "accepted" and stale(i, now):
            status = "accepted, not used (not seen for 30 days)"
        runs = len(i.get("runs") or [])
        out.append(f"{i['id']}  [{status}] ({i.get('kind', '?')}, {runs} run{'s' if runs != 1 else ''}) {i['text']}")
    if any(i.get("status") == "proposed" for i in shown):
        out.append("")
        out.append("Accept one with `sarathi lessons accept <id>`; retire one with `sarathi lessons retire <id>`.")
    return "\n".join(out)
