"""Assisted mode: Sarathi's checks inside a person's own Claude Code session (issue #42, /sarathi:here).

In `sarathi run` the harness owns every model call: it caps spend per call, gives reviewers no write tools
and decides when the work is done. In a person's own Claude Code session the model drives, so Sarathi can
only add what hooks allow. This module is that part:

- ``propose``: the session's agent hands in a goal contract. It is checked like any other (schema, lint,
  protected functions snapshotted) and kept outside the repo, under $SARATHI_HOME/here/.
- ``approve``: the person approves it, from their own prompt (``! sarathi here approve``). The plugin's
  PreToolUse hook refuses the agent's own attempts to approve, stop, or edit the kept contract.
- ``gate``: the plugin's Stop hook. While an approved contract is open for the repo, the session can't end
  its turn until the contract's deterministic checks pass, up to ``MAX_BLOCKS`` times in a row.
- ``guard``: the same PreToolUse hook refuses edits to the contract's protected files.

What assisted mode does not have, and says so: no per-call cost cap (the session spends what Claude Code
spends), no separate reviewer calls the agent can't see, and no worker isolation beyond these hooks.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from . import checklint
from .config import home
from .contract import ContractError, GoalContract
from .hooks import is_protected
from .verifier import Verifier

MAX_BLOCKS = 5  # Stop-hook blocks in a row before the gate lets the session stop and marks the contract stuck
OUTPUT_LIMIT = 4000
LABEL = "assisted mode"


class HereError(RuntimeError):
    pass


def repo_root(path: str | Path) -> Path:
    """The git repo that holds ``path`` (or ``path`` itself when it is not in one)."""
    p = Path(path).resolve()
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return p


def state_dir() -> Path:
    return home() / "here"


def state_path(repo: Path) -> Path:
    key = hashlib.sha256(str(repo.resolve()).encode()).hexdigest()[:16]
    return state_dir() / f"{key}.json"


def load(repo: Path) -> dict[str, Any] | None:
    try:
        return json.loads(state_path(repo).read_text())
    except (OSError, ValueError):
        return None


def save(repo: Path, state: dict[str, Any]) -> None:
    path = state_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, path)


OPEN = ("proposed", "approved")  # a contract the person has yet to decide on, or one the gate is holding
LOG_LIMIT = 300
NOTE_LIMIT = 300


def _log(state: dict[str, Any], kind: str, text: str) -> None:
    """Add one row to the task's activity log, which the audit panel shows. Rows are never edited."""
    rows = state.setdefault("log", [])
    rows.append({"ts": time.time(), "kind": kind, "text": " ".join(str(text).split())[:NOTE_LIMIT]})
    del rows[:-LOG_LIMIT]


def begin(repo: Path, prompt: str = "") -> dict[str, Any]:
    """Start a task in assisted mode, so its activity is on record before any contract exists."""
    repo = repo_root(repo)
    old = load(repo)
    if old is not None and old.get("status") == "approved":
        raise HereError("an approved contract is still open in this repo; the person can end it with `sarathi here stop`")
    state: dict[str, Any] = {"repo": str(repo), "mode": LABEL, "status": "started", "prompt": prompt, "started_at": time.time()}
    _log(state, "task", "task began: " + (prompt or "(no request text)"))
    save(repo, state)
    return state


def note(repo: Path, step: str, text: str) -> dict[str, Any]:
    """Record one step the session took (research, design, contract, work, review). It decides nothing."""
    repo = repo_root(repo)
    state = load(repo)
    if state is None or state.get("status") in ("stopped", "rejected"):
        state = {"repo": str(repo), "mode": LABEL, "status": "started", "prompt": "", "started_at": time.time()}
    _log(state, "note", f"{step}: {text}")  # kind=note marks it as the session's own words, not Sarathi's
    save(repo, state)
    return state


def schema_text() -> str:
    """The contract's JSON format and an example, so a session never needs Sarathi's source to write one."""
    from .contract import CONTRACT_SCHEMA

    return (
        "A goal contract is one JSON object. Its JSON schema:\n\n"
        + json.dumps(CONTRACT_SCHEMA, indent=2)
        + "\n\nAn example:\n\n"
        + json.dumps(EXAMPLE, indent=2)
        + '\n\nSave it to a file outside the repo and run: sarathi here propose <file> --prompt "<the request>"\n'
    )


EXAMPLE: dict[str, Any] = {
    "goal": "slugify strips accents",
    "services": [],
    "criteria": [
        {
            "id": "accents",
            "description": "slugify('Crème Brûlée') returns 'creme-brulee' (fails today)",
            "kind": "command",
            "blocking": True,
            "run": "python -c \"from textkit import slugify; assert slugify('Crème Brûlée') == 'creme-brulee'\"",
        },
        {
            "id": "suite",
            "description": "the test suite passes",
            "kind": "command",
            "blocking": True,
            "run": "python -m pytest -q",
        },
        {
            "id": "readable",
            "description": "the change reads like the code around it",
            "kind": "review",
            "blocking": False,
            "question": "Does the change follow the style of the functions next to it?",
        },
    ],
    "waivers": [],
    "assumptions": ["only slugify changes"],
    "out_of_scope": ["other text helpers"],
    "protected_paths": ["tests/test_slugify.py::test_spaces"],
}


RESEARCH_MIN = 80  # characters: a research note has to say what was found, not just that it was done
EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
AGENT_TOOLS = ("Task", "Agent")
REVIEWERS = ("council-scope", "council-tests", "council-impact", "security-reviewer", "check-reviewer", "product-reviewer")
EXPERT = "research-expert"
MIN_EXPERTS = 2  # the research council: at least this many experts, one angle each
PRODUCT = "product-reviewer"
ACTIVE = ("started", "proposed", "approved", "passed", "stuck")  # a task whose activity is still worth recording


def researched(state: dict[str, Any] | None) -> bool:
    """True when the task's log holds a research note long enough to carry findings."""
    for row in (state or {}).get("log") or []:
        text = str(row.get("text", ""))
        if row.get("kind") == "note" and text.startswith("research:") and len(text) - len("research:") >= RESEARCH_MIN:
            return True
    return False


def research_gap(state: dict[str, Any] | None) -> str:
    """What the task's research still lacks before a contract may be proposed ('' when nothing)."""
    rows = (state or {}).get("log") or []
    lacks = []
    if not any(r.get("kind") == "note" and str(r.get("text", "")).startswith("angles:") for r in rows):
        lacks.append('the angles you chose to research from (`sarathi here note angles "<angle: why>; ..."`)')
    experts = sum(1 for r in rows if r.get("kind") == "research")
    if experts < MIN_EXPERTS:
        lacks.append(
            f"a council of at least {MIN_EXPERTS} `{EXPERT}` subagents, one per angle ({experts} on record; Sarathi "
            "records each one itself when it finishes)"
        )
    if not researched(state):
        lacks.append(
            f'the merged findings (`sarathi here note research "<findings>"`, at least {RESEARCH_MIN} characters: who '
            "it is for, what exists already, what a finished version must do)"
        )
    return "; ".join(lacks)


def product_gap(state: dict[str, Any]) -> str:
    """Why the finished work still needs the product reviewer ('' when its last verdict approves the current files)."""
    rows = state.get("log") or []
    last_file = max((i for i, r in enumerate(rows) if r.get("kind") == "file"), default=-1)
    verdicts = [(i, str(r.get("text", ""))) for i, r in enumerate(rows) if r.get("kind") == "review"]
    verdicts = [(i, t) for i, t in verdicts if t.startswith(PRODUCT + ":")]
    if not verdicts or verdicts[-1][0] < last_file:
        return (
            f"the checks pass, but the product has not been reviewed against the research requirements since the last "
            f"change. Run the `{PRODUCT}` subagent: give it the request, the research findings and requirements, and "
            "ask whether the finished product meets each one. Fix what it finds missing, then finish again."
        )
    if "VERDICT: approve" not in verdicts[-1][1]:
        return f"the `{PRODUCT}` did not approve: {verdicts[-1][1][:300]}. Fix what it found missing, run it again, then finish."
    return ""


def _words(value: Any) -> str:
    """The text inside a tool's answer, whatever shape Claude Code gave it."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_words(v) for v in value)
    if isinstance(value, dict):
        for key in ("text", "content", "result", "output"):
            if key in value:
                return _words(value[key])
    return ""


def record(event: dict[str, Any]) -> None:
    """PostToolUse hook: put each file the session changes, and each reviewer's verdict, on the task's log."""
    tool = event.get("tool_name", "")
    if tool not in EDIT_TOOLS and tool not in AGENT_TOOLS:
        return
    repo = repo_root(event.get("cwd") or os.getcwd())
    state = load(repo)
    if state is None or state.get("status") not in ACTIVE:
        return
    inp = event.get("tool_input") or {}
    if tool in EDIT_TOOLS:
        target = Path(str(inp.get("file_path") or inp.get("notebook_path") or ""))
        target = (repo / target).resolve() if not target.is_absolute() else target.resolve()
        try:
            rel = target.relative_to(repo.resolve())
        except ValueError:
            return  # outside the repo (the contract's temporary file, say)
        _log(state, "file", f"file changed: {rel} ({tool})")
    else:
        who = str(inp.get("subagent_type") or "").split(":")[-1]
        said = " ".join(_words(event.get("tool_response")).split())
        if who == EXPERT:
            _log(state, "research", f"expert: {said[:260] or 'finished, with no text'}")
        elif who in REVIEWERS:
            _log(state, "review", f"{who}: {said[:260] or 'finished, with no text'}")
        else:
            return
    save(repo, state)


def contract_of(state: dict[str, Any]) -> GoalContract:
    return GoalContract.from_dict(state["contract"])


def propose(repo: Path, raw: dict[str, Any], prompt: str = "") -> dict[str, Any]:
    """Check a contract the session's agent wrote and keep it, waiting for the person's yes."""
    from .contractsteps import ContractSteps

    repo = repo_root(repo)
    before = load(repo) or {}
    gap = "no task is on record" if before.get("status") not in ("started", "proposed") else research_gap(before)
    if gap:
        raise HereError(
            "research comes first. Still missing for this task: " + gap + ". Start with `sarathi here begin --prompt "
            '"<the request>"`, follow the research step of the `here` skill, then propose again.'
        )
    try:
        contract = GoalContract.from_dict(raw, prompt=prompt)
    except ContractError as exc:
        raise HereError(str(exc)) from None
    bad = checklint.lint(contract)
    if bad:
        raise HereError("these checks can never pass: " + "; ".join(bad))
    warnings = ContractSteps._add_auto_checks(contract, repo, have_graph=False)
    state = {
        "repo": str(repo),
        "mode": LABEL,
        "status": "proposed",
        "contract": json.loads(contract.model_dump_json()),
        "warnings": warnings,
        "blocks": 0,
        "attempts": 0,
        "proposed_at": time.time(),
        "checks": {"passed": 0, "total": _blocking_total(contract)},
    }
    state["log"] = list(before.get("log") or [])  # the same task: keep what it logged so far
    state["started_at"] = before.get("started_at")
    _log(state, "contract", f"contract proposed: {len(contract.criteria)} check(s), {state['checks']['total']} blocking")
    for w in warnings:
        _log(state, "warning", w)
    save(repo, state)
    return state


def approve(repo: Path, yes: bool = True) -> dict[str, Any]:
    repo = repo_root(repo)
    state = load(repo)
    if state is None or state.get("status") != "proposed":
        raise HereError("no contract is waiting for approval in this repo")
    state["status"] = "approved" if yes else "rejected"
    state["decided_at"] = time.time()
    _log(state, "gate", f"contract {state['status']} by you")
    save(repo, state)
    return state


def stop(repo: Path) -> dict[str, Any] | None:
    repo = repo_root(repo)
    state = load(repo)
    if state is None:
        return None
    state["status"] = "stopped"
    _log(state, "gate", "assisted mode ended by you")
    save(repo, state)
    return state


def _blocking_total(contract: GoalContract) -> int:
    return sum(1 for c in contract.criteria if c.blocking and c.kind != "review")


def check(repo: Path, state: dict[str, Any]) -> tuple[bool, str, int, int]:
    """Run the contract's deterministic checks: (passed, summary, blocking checks passing, blocking total)."""
    contract = contract_of(state)
    report = Verifier(repo).verify(contract, include_reviews=False)
    total = _blocking_total(contract)
    failing = {f.id for f in report.failures}
    ok_count = sum(1 for c in contract.criteria if c.blocking and c.kind != "review" and c.id not in failing)
    return report.passed, report.summary(), ok_count, total


def gate(event: dict[str, Any]) -> dict[str, Any]:
    """The Stop hook. Returns the hook's JSON answer ({} lets the session stop)."""
    repo = repo_root(event.get("cwd") or os.getcwd())
    state = load(repo)
    if state is None or state.get("status") != "approved":
        return {}
    passed, summary, ok, total = check(repo, state)
    state["attempts"] = int(state.get("attempts", 0)) + 1
    state["checks"] = {"passed": ok, "total": total}
    state["last_check_at"] = time.time()
    _log(state, "check", f"Stop hook ran the checks (try {state['attempts']}): {ok}/{total} pass")
    for line in summary.splitlines():
        if line.startswith(("[PASS]", "[FAIL]")):
            _log(state, "check", line.split(":", 1)[0].replace("[", "").replace("]", ""))
    unreviewed = product_gap(state) if passed else ""
    if passed and not unreviewed:
        state["status"] = "passed"
        state["blocks"] = 0
        _log(state, "gate", f"done: all {total} blocking checks pass and the product reviewer approves")
        save(repo, state)
        return {"systemMessage": f"Sarathi ({LABEL}): all {total} blocking checks pass and the product review approves."}
    state["blocks"] = int(state.get("blocks", 0)) + 1
    if state["blocks"] > MAX_BLOCKS:
        state["status"] = "stuck"
        what = "the product review is still open" if passed else f"{ok}/{total} checks pass"
        _log(state, "gate", f"stuck: {what} after {MAX_BLOCKS} tries; the session may stop")
        save(repo, state)
        return {
            "systemMessage": f"Sarathi ({LABEL}): {what} after {MAX_BLOCKS} tries; "
            "letting the session stop. Run `sarathi here status` to see where it stands."
        }
    if passed:
        _log(state, "gate", "checks pass; sent back for the product review")
        save(repo, state)
        return {"decision": "block", "reason": f"Sarathi ({LABEL}): {unreviewed}"}
    save(repo, state)
    reason = (
        f"Sarathi ({LABEL}): the goal contract is not met yet ({ok}/{total} blocking checks pass). "
        "Keep working until these pass; do not edit the checks or protected files.\n\n" + summary[-OUTPUT_LIMIT:]
    )
    return {"decision": "block", "reason": reason}


def guard(event: dict[str, Any]) -> str | None:
    """PreToolUse: the agent may not edit an approved contract's protected files. None lets the call through."""
    tool = event.get("tool_name", "")
    if tool not in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        return None
    repo = repo_root(event.get("cwd") or os.getcwd())
    state = load(repo)
    if state is None or state.get("status") != "approved":
        return None
    inp = event.get("tool_input") or {}
    target = Path(str(inp.get("file_path") or inp.get("notebook_path") or ""))
    target = (repo / target).resolve() if not target.is_absolute() else target.resolve()
    if target != repo and repo not in target.parents:
        return None
    rel = str(target.relative_to(repo))
    if is_protected(rel, list(state["contract"].get("protected_paths") or [])):
        return f"{rel} is protected by the approved Sarathi contract ({LABEL})."
    return None
