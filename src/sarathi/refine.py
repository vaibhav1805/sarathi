"""Contract refinement: what happens when a check, not the work, looks wrong.

The contract is locked once work starts, so the worker can never weaken a
check to pass. That leaves one failure mode: a check that is wrong in a way
lint cannot see, such as a repo-wide search that also matches the new test
file. Without refinement such a run can only end as "stuck".

When the same checks fail on two attempts in a row, a separate reviewer (a
fresh, read-only model session, never the worker) compares each failing check
with the change and answers one of:

- the work is wrong: nothing changes, the run stops as before;
- the check is wrong and should not look at some paths: Sarathi builds the
  narrower check itself (same command, run on a copy of the repo without those
  paths). It is applied on its own only when every hidden path is a file this
  run added and none is protected, because then nothing the request was about
  is hidden from the check;
- the check is wrong and needs a different check: that loosens the goal, so it
  is never applied without the person's yes.

Every proposal, applied or not, is recorded in the store and the plan graph.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import checklint
from .contract import ContractError, Criterion, GoalContract

# Checks Sarathi adds itself to guard the request; a reviewer never narrows them.
NOT_REFINABLE = ("impact_scope", "function_unchanged")

DIFF_LIMIT = 12000

REFINE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "reason"],
    "properties": {
        "verdict": {"type": "string", "enum": ["check_wrong", "work_wrong", "unsure"]},
        "reason": {"type": "string"},
        "ignore": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Repo-relative paths the check should not look at. Only for kind=command checks.",
        },
        "replacement": {
            "type": "object",
            "description": "Only when hiding paths is not enough: a whole new check with the same id.",
        },
    },
}


@dataclass
class Decision:
    """What Sarathi does with one reviewer answer."""

    check_id: str
    verdict: str
    reason: str
    proposed: Criterion | None = None
    auto: bool = False  # strictly narrower: only hides files this run added
    applied: bool = False
    note: str = ""
    ignore: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check_id,
            "verdict": self.verdict,
            "reason": self.reason,
            "ignore": self.ignore,
            "proposed": self.proposed.to_dict() if self.proposed else None,
            "auto": self.auto,
            "applied": self.applied,
            "note": self.note,
        }


def _git(repo: Path, *args: str) -> str:
    try:
        res = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return res.stdout if res.returncode == 0 else ""


def untracked(repo: Path) -> set[str]:
    """Untracked files now (ignored files excluded), so a later call can tell what the run added."""
    return {f for f in _git(repo, "ls-files", "--others", "--exclude-standard").splitlines() if f}


def run_added(repo: Path, before: set[str]) -> set[str]:
    """Files this run created: new untracked files, plus files added to the index since HEAD."""
    added = untracked(repo) - before
    added |= {f for f in _git(repo, "diff", "--name-only", "--diff-filter=A", "HEAD").splitlines() if f}
    return added


def change_text(repo: Path, added: set[str]) -> str:
    """The change as the reviewer sees it: the diff of tracked files and the list of new files."""
    diff = _git(repo, "diff", "HEAD")
    text = diff[:DIFF_LIMIT] + ("\n[diff cut]" if len(diff) > DIFF_LIMIT else "")
    if added:
        text += "\n\nFiles this run added:\n" + "\n".join(f"- {f}" for f in sorted(added))
    return text


def _norm(rel: str) -> str:
    """A repo-relative path in one spelling: no leading ./, no trailing /; "" for the repo root."""
    text = str(PurePosixPath(rel.strip()))
    while text.startswith("./"):
        text = text[2:]
    return "" if text in (".", "") else text


def _protected(rel: str, protected: list[str]) -> bool:
    for p in protected:
        base = _norm(p.split("::", 1)[0])
        if base and (rel == base or rel.startswith(base.rstrip("/") + "/") or base.startswith(rel.rstrip("/") + "/")):
            return True
    return False


def judge(old: Criterion, answer: dict[str, Any], added: set[str], contract: GoalContract) -> Decision:
    """Turn a reviewer answer into a proposal, and decide if it may be applied without asking."""
    verdict = str(answer.get("verdict", "unsure"))
    reason = str(answer.get("reason", "")).strip()
    d = Decision(old.id, verdict, reason)
    if old.kind in NOT_REFINABLE:
        d.note = f"{old.kind} checks guard the request and are never refined"
        return d
    if verdict != "check_wrong":
        d.note = "the reviewer did not find the check wrong"
        return d

    replacement = answer.get("replacement")
    ignore = sorted({_norm(p) for p in answer.get("ignore") or [] if isinstance(p, str)} - {""})
    if replacement:
        data = {**replacement, "id": old.id, "blocking": old.blocking, "protects": old.protects, "evidence": old.evidence}
        try:
            new = Criterion.model_validate(data)
        except ValueError as exc:
            d.note = f"the proposed check is not valid: {exc}"
            return d
        if not new.deterministic and old.deterministic:
            d.note = "a proposed check may not swap a command for a model's opinion"
            return d
        d.proposed = new
        d.note = "a different check changes what done means, so it needs a yes"
    elif ignore:
        if old.kind != "command":
            d.note = f"only command checks can ignore paths; {old.id} is kind={old.kind}"
            return d
        d.ignore = ignore
        try:
            d.proposed = old.model_copy(update={"ignore": sorted(set(old.ignore or []) | set(ignore))})
            Criterion.model_validate(d.proposed.model_dump())
        except ValueError as exc:
            d.proposed, d.note = None, f"the proposed paths are not valid: {exc}"
            return d
        foreign = [p for p in ignore if p not in added]
        guarded = [p for p in ignore if _protected(p, contract.protected_paths)]
        if foreign or guarded:
            why = []
            if foreign:
                why.append("hides files this run did not add: " + ", ".join(foreign))
            if guarded:
                why.append("hides protected files: " + ", ".join(guarded))
            d.note = "; ".join(why) + ", so it needs a yes"
        else:
            d.auto = True
            d.note = "only hides files this run added"
    else:
        d.note = "the reviewer found the check wrong but proposed no change"
        return d

    bad = checklint.lint(GoalContract.model_construct(goal=contract.goal, criteria=[d.proposed]))
    if bad:
        d.proposed, d.auto, d.note = None, False, "the proposed check can never pass: " + "; ".join(bad)
    return d


def apply(contract: GoalContract, decisions: list[Decision]) -> GoalContract:
    """The contract with every applied proposal swapped in, validated again."""
    swap = {d.check_id: d.proposed for d in decisions if d.applied and d.proposed is not None}
    if not swap:
        return contract
    criteria = [swap.get(c.id, c) for c in contract.criteria]
    try:
        return GoalContract.model_validate(
            {**contract.model_dump(exclude_none=True), "criteria": [c.model_dump(exclude_none=True) for c in criteria]}
        )
    except ValueError as exc:
        raise ContractError(f"the refined contract is not valid: {exc}") from exc
