"""Text a run writes: the worker's brief, why it stopped, the pull request's title and body.

Split out of commander.py (issue #42); Commander mixes it in.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import stages
from .contract import GoalContract
from .verifier import Report

if TYPE_CHECKING:
    pass


class RunText:
    """Text a run writes: the worker's brief, why it stopped, the pull request's title and body.

    A mixin of Commander: it uses the commander's store, config, backend and echo."""

    # -- text ---------------------------------------------------------------
    @staticmethod
    def _stop_msg(report: Report, blocked: bool) -> str:
        if report.passed:
            return "checks pass, worker may stop"
        failing = ", ".join(f.id for f in report.failures)
        return f"worker sent back: {failing}" if blocked else f"worker stopped with failing checks: {failing}"

    @staticmethod
    def _brief(contract: GoalContract, report: Report | None, last_summary: str = "", design: str = "") -> str:
        parts = [f"Request: {contract.prompt}", "", contract.render()]
        if design:
            parts += ["", design, "(The contract decides done; the design is how this repo should get there.)"]
        if report is not None:
            parts += [
                "",
                "A previous attempt ended with these checks failing (run by the commander, not you):",
                "\n".join(r.line() for r in report.failures),
            ]
            if last_summary:
                parts += ["", "The previous attempt said:", last_summary[-1500:]]
            parts += ["", "Find the root cause before changing code. Try a different approach if the last one failed."]
        return "\n".join(parts)

    @staticmethod
    def _title(contract: GoalContract) -> str:
        t = contract.goal.strip().rstrip(".")
        return (t[:69] + "…") if len(t) > 70 else t

    @staticmethod
    def _pr_body(
        contract: GoalContract,
        report: Report,
        run_id: str,
        loop: stages.LoopPlan | None = None,
        notes: list[dict[str, str]] | None = None,
    ) -> str:
        parts = [contract.render(), f"Verification (run by Sarathi, not the worker):\n{report.summary()}"]
        if notes:
            lines = []
            for f in notes:
                level = f.get("level") or "note"
                ev = f" ({f['evidence']})" if f.get("evidence") else ""
                lines.append(f"- [{level}] {f.get('issue', '').strip()}{ev}")
            parts.append("Security notes (medium and low; nothing blocking):\n" + "\n".join(lines))
        if loop is not None:
            parts.append(loop.render())
        parts.append(f"Run: {run_id}")
        return "\n\n".join(parts)
