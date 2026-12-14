"""The review gates: the change council, the security review (the floor) and contract refinement.

Split out of commander.py (issue #42); Commander mixes it in.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from . import backends, refine, scan
from . import council as council_mod
from .budget import EPS
from .contract import ContractError, Criterion, GoalContract
from .verifier import Report, Verifier

if TYPE_CHECKING:
    from .commander import Outcome


class GateSteps:
    """The review gates: the change council, the security review (the floor) and contract refinement.

    A mixin of Commander: it uses the commander's store, config, backend and echo."""

    # -- review gates once every check passes ------------------------------------
    def _gates(self, out, run_id, repo, verifier, contract, report, n_ver, attempt, before):
        """The change council (when the plan has one), then the security stage (the floor)."""
        changed = council_mod.changed_files(repo, refine.run_added(repo, before))
        lenses = self._seats(run_id, n_ver, council_mod.CHANGE, contract, changed)
        if self.council is not None and self.council.size != "off" and self._requirements and "product" not in lenses:
            # research said what a finished version must do, so the product is reviewed against that too
            lenses = [*lenses, "product"]
            why = f"research listed {len(self._requirements)} requirement(s); the finished change is reviewed against them"
            self.store.log(run_id, "loop", f"added the product seat at the change gate: {why}", n_ver)
        if lenses:
            contract, report, n_ver, stop = self._council_change(
                out, run_id, repo, verifier, contract, report, n_ver, attempt, before, lenses
            )
            if stop or not report.passed:
                return contract, report, n_ver, stop
        if self._plan is not None and self._plan.has("security"):
            return self._security(out, run_id, repo, verifier, contract, report, n_ver, attempt, before)
        return contract, report, n_ver, None

    def _security(self, out, run_id, repo: Path, verifier, contract, report, after: str, attempt: int, before):
        """The security stage: one reviewer on the finished change, with local scanners' output when installed.

        Critical and high findings send the work back (at most `security_rounds` times); medium and
        low findings go into the pull request description."""
        reviewer = self.council.backend if self.council is not None else self.backend
        if not hasattr(reviewer, "council_review"):
            msg = "no reviewer could run the security review on this backend; the change was not reviewed for security"
            out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, after)
            self._fx["security"] = {"changed": None, "how": "could not run"}
            return contract, report, after, None
        left = self._owed(run_id)
        if self._too_little(left):  # the review is owed, so it may use the reserve and buffer; even those are gone
            msg = (
                "the budget ran out before the security review; nothing was delivered "
                f"(${self._spent(run_id):.2f} spent, cap ${self._cap:.2f}, buffer ${self._buffer():.2f}). "
                "The change passed its checks and is still in the working tree; "
                "raise --budget or give --budget-buffer to have it reviewed and delivered."
            )
            return contract, report, after, self._money_stop(out, run_id, msg, after)
        added = refine.run_added(repo, before)
        files = self._changed_list(repo, added)
        n = self.store.add_node(run_id, "security", "Security review of the change", after=after, attempt=attempt)
        self.store.set_node(n, "running")
        found = scan.scan(repo, files) if self.cfg.scanners else scan.ScanResult([], [], [])
        budget, cap_info = self._stage_cap(run_id, "security")
        need = max(min(self._security_round_cap(), self._cap), self._min_call()) if self._cap is not None else 0.0
        if budget is not None and budget + EPS < need:  # cut off for money, it gives no answer and the change ships unreviewed
            self.store.set_node(n, "skipped", {"reason": "not enough budget", "budget": cap_info, "needs_usd": round(need, 6)})
            msg = (
                f"the change passed its checks, but only ${budget:.2f} is left for the security review, which needs "
                f"${need:.2f} (one round's cap, the reserve); nothing was delivered "
                f"(${self._spent(run_id):.2f} spent, cap ${self._cap:.2f}, buffer ${self._buffer():.2f}). "
                "The change is still in the working tree; raise --budget or give --budget-buffer to have it reviewed "
                "and delivered."
            )
            self._fx["security"] = {"changed": None, "how": "did not run: not enough budget", "ran": False}
            return contract, report, n, self._money_stop(out, run_id, msg, n)
        facts = "\n\n".join(
            p
            for p in (
                found.render(),
                "Scanner output can be wrong; judge each finding against the code." if found.findings else "",
            )
            if p
        )
        v = council_mod.Council(reviewer, size="auto").review(
            council_mod.CHANGE,
            contract,
            repo,
            facts=facts,
            change=refine.change_text(repo, added),
            report=report,
            changed_files=len(files),
            lenses=["security"],
            budget_usd=budget,
        )
        self.store.add_cost(run_id, n, v.cost_usd)
        notes = council_mod.security_notes(v)
        seen = {(x.get("issue"), x.get("evidence")) for x in out.security_notes}
        out.security_notes += [x for x in notes if (x.get("issue"), x.get("evidence")) not in seen]
        detail = {**v.to_dict(), "scan": found.to_dict(), "budget": self._budget_used(cap_info, v.cost_usd)}
        self.store.set_node(n, "failed" if v.objections else "done", detail)
        self.store.log(run_id, "security", v.summary(), n, v.to_dict())
        self.echo(v.summary().replace("council (change gate", "security review (change gate", 1))
        for s in v.seats:
            if s.verdict == "error":
                out.warnings.append(f"the security reviewer gave no answer: {s.reason}")
        if v.objections:
            self._security_blocks += 1
            self._fx["security"] = {
                "changed": True,
                "how": f"sent the work back {self._security_blocks} time(s) over high or critical findings",
            }
            if self._security_blocks > self.cfg.security_rounds:
                msg = (
                    f"stopped: the security review still finds high or critical problems after "
                    f"{self.cfg.security_rounds} round(s) of fixes:\n" + v.feedback()
                )
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg, n)
                self.echo(msg)
                return contract, Report(results=[*report.results, *v.failures()]), n, "stuck"
        elif "security" not in self._fx:
            self._fx["security"] = {
                "changed": bool(notes),
                "how": f"{len(notes)} note(s) for the pull request" if notes else "found nothing to fix",
            }
        if v.added:
            contract = council_mod.merge(contract, v.added)
            out.contract = contract
            self.store.set_run(run_id, contract_json=contract.to_json())
        if not v.added and not v.objections:
            return contract, report, n, None
        n_ver = self.store.add_node(run_id, "verify", "Check again with the security findings", after=n, attempt=attempt)
        if v.added:
            report = self._verify(verifier, contract, n_ver, floor=True)
        report = Report(results=[*report.results, *v.failures()])
        self.store.set_node(n_ver, "done" if report.passed else "failed", report.to_dict())
        self.echo(f"after the security review:\n{report.summary()}")
        return contract, report, n_ver, None

    @staticmethod
    def _changed_list(repo: Path, added: set[str]) -> list[str]:
        import subprocess

        try:
            res = subprocess.run(["git", "diff", "--name-only", "HEAD"], cwd=repo, capture_output=True, text=True, timeout=60)
            tracked = {f for f in res.stdout.splitlines() if f} if res.returncode == 0 else set()
        except (OSError, subprocess.TimeoutExpired):
            tracked = set()
        return sorted(tracked | set(added))

    # -- contract refinement ------------------------------------------------
    def _refine(
        self,
        out: Outcome,
        run_id: str,
        repo: Path,
        verifier: Verifier,
        contract: GoalContract,
        report: Report,
        after: str,
        attempt: int,
        added: set[str],
    ) -> tuple[GoalContract, Report, str]:
        """Ask a separate reviewer about each check that failed twice; apply only what is safe or approved."""
        change = refine.change_text(repo, added)
        by_id = {c.id: c for c in contract.criteria}
        decisions: list[refine.Decision] = []
        prev = after
        for f in report.failures:
            old = by_id.get(f.id)
            if old is None or old.kind in refine.NOT_REFINABLE:
                continue
            n = self.store.add_node(run_id, "refine", f"Separate reviewer looks at check {old.id}", after=prev, attempt=attempt)
            cap = self._review_cap(run_id)
            if self._too_little(cap):  # a call that can't answer costs money and decides nothing
                answer, cost = {"verdict": "unsure", "reason": f"{backends.NOT_PAID} ${cap:.2f} was left for it"}, 0.0
            else:
                answer, cost = self.backend.refine_check(old, f.detail, change, repo, contract, budget_usd=cap)
            self.store.add_cost(run_id, n, cost)
            d = refine.judge(old, answer, added, contract)
            if d.proposed is not None and not d.auto:
                if self.approve_refinement is not None:
                    d.applied = bool(self.approve_refinement(old, d.proposed, d.reason))
                    self._asked(run_id, "refinement", d.applied, n)
                if not d.applied:
                    msg = (
                        f"proposed change to check {old.id} was not applied ({d.note}): {d.reason} "
                        f"Proposed check: {d.proposed.to_json()}"
                    )
                    out.warnings.append(msg)
                    self.store.log(run_id, "warning", msg, n)
            elif d.proposed is not None:
                d.applied = True
            decisions.append(d)
            self.store.set_node(n, "done" if d.applied else "skipped", d.to_dict())
            what = "applied" if d.applied else "not applied"
            self.store.log(run_id, "refine", f"{old.id}: {d.verdict}, {what} ({d.note}). {d.reason}", n, d.to_dict())
            self.echo(f"refine {old.id}: {d.verdict}, {what} ({d.note})")
            prev = n
        if not any(d.applied for d in decisions):
            return contract, report, prev
        try:
            contract = refine.apply(contract, decisions)
        except ContractError as exc:
            out.warnings.append(str(exc))
            self.store.log(run_id, "warning", str(exc), prev)
            return contract, report, prev
        out.contract = contract
        self.store.set_run(run_id, contract_json=contract.to_json())
        n_ver = self.store.add_node(run_id, "verify", "Check again with the refined contract", after=prev, attempt=attempt)
        report = self._verify(verifier, contract, n_ver)
        self.store.set_node(n_ver, "done" if report.passed else "failed", report.to_dict())
        self.echo(f"after refinement:\n{report.summary()}")
        return contract, report, n_ver

    # -- review council (council.py) -----------------------------------------
    def _council_plan(self, out, run_id, prompt, ctx, graph, repo: Path, contract, callers, given, after: str, lenses=None):
        """Plan gate. Returns (contract, callers, last node, stop status or None).

        Added checks are kept. Objections send a derived contract back once; if the same seats still
        object, or the contract was given (nothing to derive again), the run stops before any code changes."""
        assert self.council is not None
        if given is not None and council_mod.reviewed_by_council(given):
            self.store.log(run_id, "council", "given contract already carries council checks; plan gate skipped", after)
            return contract, callers, after, None
        known = set(graph.services()) if graph is not None else None
        kept: list[Criterion] = []
        for round_ in (1, 2):
            if self._over_budget(run_id):
                msg = "the budget ran out before the council could review the plan; no code was changed"
                return contract, callers, after, self._money_stop(out, run_id, msg, after)
            title = "Council reviews the plan" + (" again" if round_ == 2 else "")
            n = self.store.add_node(run_id, "council", title, after=after)
            self.store.set_node(n, "running")
            v = self.council.review(
                council_mod.PLAN,
                contract,
                repo,
                facts=self._council_facts(ctx),
                lenses=lenses,
                budget_usd=self._spendable(run_id),
                known_services=known,
            )
            self.store.add_cost(run_id, n, v.cost_usd)
            contract = council_mod.merge(contract, v.added)
            kept += v.added
            if v.added or v.objections:
                self._fx["plan_council"] = {
                    "changed": True,
                    "how": f"added {len(kept)} check(s)" + (", sent the contract back" if v.objections else ""),
                }
            else:
                self._fx.setdefault("plan_council", {"changed": False, "how": "approved the contract as written"})
            self.store.set_node(n, "failed" if v.objections else "done", v.to_dict())
            self.store.log(run_id, "council", v.summary(), n, v.to_dict())
            self.echo(v.summary())
            for s in v.seats:
                if s.verdict == "error":
                    out.warnings.append(f"council seat {s.lens} gave no answer at the plan gate: {s.reason}")
            after = n
            if not v.objections:
                return contract, callers, after, None
            if given is not None or round_ == 2:
                msg = "the review council blocked the plan before any code changed:\n" + v.feedback()
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg, n)
                return contract, callers, after, "council_blocked"
            lenses = [s.lens for s in v.objections]  # only the seats that objected look again
            n2 = self.store.add_node(run_id, "contract", "Derive the contract again with the council's objections", after=n)
            self.store.set_node(n2, "running")
            try:
                contract, callers = self._derive(
                    run_id, n2, prompt, ctx, graph, repo, feedback="the review council objected:\n" + v.feedback()
                )
                out.warnings += self._add_auto_checks(contract, repo, graph is not None)
            except (ContractError, RuntimeError) as exc:
                self.store.set_node(n2, "failed", {"error": str(exc)})
                out.warnings.append(str(exc))
                return contract, callers, n2, "failed"
            contract = council_mod.merge(contract, kept)
            self.store.set_node(n2, "done", contract.to_dict())
            after = n2
        return contract, callers, after, None  # not reached

    def _council_facts(self, ctx) -> str:
        parts = [ctx.impact or ""]
        if self._plan is not None:
            parts.append(self._plan.render())
        if getattr(ctx, "research", ""):
            parts.append(ctx.research)
        if getattr(ctx, "design", ""):
            parts.append(ctx.design)
        if getattr(ctx, "gaps", None):
            parts.append(
                "The request leaves these open (the contract should state its assumptions):\n"
                + "\n".join(f"- {g}" for g in ctx.gaps)
            )
        return "\n\n".join(p for p in parts if p)

    def _council_change(self, out, run_id, repo: Path, verifier, contract, report, after: str, attempt: int, before, lenses=None):
        """Change gate, once every check passes. Returns (contract, report, last node, stop status or None).

        Checks a seat adds join the contract and run now. Objections become failing lines in the
        report, so the loop re-plans on them like on any failing check."""
        assert self.council is not None
        if self._over_budget(run_id):
            # the change passed its checks, so the optional council steps aside and the floor goes on:
            # the security review on its reserve (and the buffer), then delivery
            msg = (
                "skipped the council's review of the change: too little is left in the shared pool for it "
                f"({self._money_left(run_id)}). The change goes on to the security review and delivery; "
                "raise --budget to have the council review it."
            )
            out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, after)
            self.echo("warning: " + msg)
            self._fx["change_council"] = {"changed": None, "how": "skipped: the budget for optional work was spent", "ran": False}
            return contract, report, after, None
        added = refine.run_added(repo, before)
        n = self.store.add_node(run_id, "council", "Council reviews the change", after=after, attempt=attempt)
        self.store.set_node(n, "running")
        v = self.council.review(
            council_mod.CHANGE,
            contract,
            repo,
            facts=self._research_text if lenses and "product" in lenses else "",
            change=refine.change_text(repo, added),
            report=report,
            changed_files=council_mod.changed_files(repo, added),
            lenses=lenses,
            budget_usd=self._spendable(run_id),
        )
        self.store.add_cost(run_id, n, v.cost_usd)
        if v.added or v.objections:
            self._fx["change_council"] = {
                "changed": True,
                "how": "objected to the change" if v.objections else f"added {len(v.added)} check(s)",
            }
        else:
            self._fx.setdefault("change_council", {"changed": False, "how": "approved the change"})
        self.store.set_node(n, "failed" if v.objections else "done", v.to_dict())
        self.store.log(run_id, "council", v.summary(), n, v.to_dict())
        self.echo(v.summary())
        for s in v.seats:
            if s.verdict == "error":
                out.warnings.append(f"council seat {s.lens} gave no answer at the change gate: {s.reason}")
        if v.added:
            contract = council_mod.merge(contract, v.added)
            out.contract = contract
            self.store.set_run(run_id, contract_json=contract.to_json())
        if not v.added and not v.objections:
            return contract, report, n, None
        n_ver = self.store.add_node(run_id, "verify", "Check again with the council's findings", after=n, attempt=attempt)
        if v.added:
            # the change has not moved since every check passed, so only the council's new checks run;
            # running the passed ones again would pay twice for the same answer (#40)
            new_ids = {c.id for c in v.added}
            fresh = self._verify(verifier, contract, n_ver, only=new_ids)
            report = Report(results=[*(r for r in report.results if r.id not in new_ids), *fresh.results])
        report = Report(results=[*report.results, *v.failures()])
        self.store.set_node(n_ver, "done" if report.passed else "failed", report.to_dict())
        self.echo(f"after the council:\n{report.summary()}")
        return contract, report, n_ver, None
