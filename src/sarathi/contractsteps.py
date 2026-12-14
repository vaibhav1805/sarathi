"""The goal contract: derive it, send it back once for unchecked callers, add the automatic checks.

Split out of commander.py (issue #42); Commander mixes it in.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from . import checklint, impact, protect
from .contract import ContractError, Criterion, GoalContract

if TYPE_CHECKING:
    pass


class ProtectedMissing(ContractError):
    """A protected entry names a function that is not there: it would guard nothing, so the run stops."""


class ContractSteps:
    """The goal contract: derive it, send it back once for unchecked callers, add the automatic checks.

    A mixin of Commander: it uses the commander's store, config, backend and echo."""

    # -- contract checks ----------------------------------------------------
    def _derive(
        self, run_id, n_con, prompt, ctx, graph, repo: Path, feedback: str = ""
    ) -> tuple[GoalContract, list[impact.Caller]]:
        """Ask the model for a contract; send it back once if it leaves callers unchecked.

        ``feedback`` goes with the first ask (the review council uses it to send objections)."""
        known = set(graph.services()) if graph is not None else None
        for round_ in (1, 2):
            raw, cost = self.backend.derive_contract(prompt, ctx, feedback)
            self.store.add_cost(run_id, n_con, cost)
            try:
                contract = GoalContract.from_dict(raw, prompt=prompt, known_services=known)
                bad = checklint.lint(contract)
                if bad:
                    raise ContractError("these checks can never pass: " + "; ".join(bad))
                if ctx.gaps and not contract.assumptions:
                    raise ContractError(
                        "the request leaves these open and the contract states no assumptions about them: " + "; ".join(ctx.gaps)
                    )
            except ContractError as exc:
                # a malformed answer gets one more try with the reason, like a coverage gap
                feedback = f"the contract was rejected. Fix every point and answer again.\n{exc}"
                self.store.log(run_id, "contract", f"contract sent back (round {round_}): {exc}", n_con)
                self.echo(f"contract sent back: {exc}")
                continue
            if graph is None:
                return contract, []
            feedback, callers = self._impact_feedback(graph, repo, contract)
            if not feedback:
                return contract, callers
            self.store.log(run_id, "contract", f"contract sent back (round {round_}): {feedback}", n_con)
            self.echo(f"contract sent back: {feedback}")
        if feedback.startswith("the contract was rejected"):
            raise ContractError(feedback)
        raise ContractError("contract still leaves callers unchecked: " + feedback)

    def _impact_feedback(self, graph, repo: Path, contract: GoalContract) -> tuple[str, list[impact.Caller]]:
        known = set(graph.services())
        unknown = [s for s in contract.services if s not in known]
        if unknown:
            return (
                f"services {', '.join(unknown)} are not in the dependency graph; use these names: {', '.join(sorted(known))}",
                [],
            )
        callers = impact.callers_of(graph, repo, contract.services, self.cfg.impact_depth)
        gaps = impact.coverage_gaps(contract, callers)
        if not gaps:
            return "", callers
        detail = impact.render([c for c in callers if c.edge in gaps])
        return (
            "these callers of the changed services have no blocking check with protects set and no waiver: "
            + ", ".join(gaps)
            + "\n"
            + detail
        ), callers

    @staticmethod
    def _add_auto_checks(contract: GoalContract, repo: Path, have_graph: bool) -> list[str]:
        """Checks Sarathi adds itself: protected functions stay unchanged; changes stay in scope.

        A protected function that cannot be found before work raises ProtectedMissing: left as a warning,
        it went unguarded (the Dec 14 Mac run logged GateSteps._security as not found and carried on)."""
        warnings: list[str] = []
        missing: list[str] = []
        ids = {c.id for c in contract.criteria}

        def uid(base: str) -> str:
            base = re.sub(r"[^A-Za-z0-9_.-]+", "-", base).strip("-")[:60] or "check"
            n, out = 2, base
            while out in ids:
                out, n = f"{base}-{n}", n + 1
            ids.add(out)
            return out

        for entry in contract.protected_paths:
            parts = protect.split(entry)
            if parts is None:
                continue
            fp = protect.snapshot(repo, entry)
            if fp is None:
                missing.append(entry)
                continue
            path, names = parts
            contract.criteria.append(
                Criterion(
                    id=uid("keep-" + names[-1]),
                    description=f"Protected {entry} is unchanged",
                    kind="function_unchanged",
                    path=path,
                    pattern="::".join(names),
                    expect=fp,
                )
            )
        if missing:
            raise ProtectedMissing(
                "protected "
                + ", ".join(missing)
                + " not found before work, so "
                + ("it would be" if len(missing) == 1 else "they would be")
                + " unguarded; fix the name or remove the entry, then run again"
            )
        if have_graph:
            contract.criteria.append(
                Criterion(
                    id=uid("impact-scope"),
                    description="Every service the change touches that has callers is covered by this contract",
                    kind="impact_scope",
                )
            )
        return warnings
