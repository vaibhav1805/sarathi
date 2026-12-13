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


def contract_of(state: dict[str, Any]) -> GoalContract:
    return GoalContract.from_dict(state["contract"])


def propose(repo: Path, raw: dict[str, Any], prompt: str = "") -> dict[str, Any]:
    """Check a contract the session's agent wrote and keep it, waiting for the person's yes."""
    from .contractsteps import ContractSteps

    repo = repo_root(repo)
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
    save(repo, state)
    return state


def approve(repo: Path, yes: bool = True) -> dict[str, Any]:
    repo = repo_root(repo)
    state = load(repo)
    if state is None or state.get("status") != "proposed":
        raise HereError("no contract is waiting for approval in this repo")
    state["status"] = "approved" if yes else "rejected"
    state["decided_at"] = time.time()
    save(repo, state)
    return state


def stop(repo: Path) -> dict[str, Any] | None:
    repo = repo_root(repo)
    state = load(repo)
    if state is None:
        return None
    state["status"] = "stopped"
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
    if passed:
        state["status"] = "passed"
        state["blocks"] = 0
        save(repo, state)
        return {"systemMessage": f"Sarathi ({LABEL}): all {total} blocking checks pass."}
    state["blocks"] = int(state.get("blocks", 0)) + 1
    if state["blocks"] > MAX_BLOCKS:
        state["status"] = "stuck"
        save(repo, state)
        return {
            "systemMessage": f"Sarathi ({LABEL}): {ok}/{total} checks pass after {MAX_BLOCKS} tries; "
            "letting the session stop. Run `sarathi here status` to see what fails."
        }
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
