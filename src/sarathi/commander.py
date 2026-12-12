"""The commander loop.

    prompt -> context -> goal contract -> [approve] -> baseline check
           -> implement (Stop hook verifies) -> independent verify
           -> pass: deliver | fail: re-plan with the failures -> implement ...

Each step is a node in the run's plan graph (SQLite). Re-planning adds nodes,
so the graph grows to show what actually happened.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .backends import Backend, Hooks
from .context import gather
from .contract import ContractError, GoalContract
from .delivery import Delivery, deliver
from .hooks import make_guard_hook, make_stop_hook
from .store import Store
from .verifier import Report, Verifier


@dataclass
class RunConfig:
    budget_usd: float | None = 5.0
    max_attempts: int = 3
    stop_blocks: int = 3
    open_pr: bool = False
    deliver: bool = True
    crossdep_db: str | None = None
    check_timeout: float = 600


@dataclass
class Outcome:
    run_id: str
    status: str
    contract: GoalContract | None = None
    report: Report | None = None
    baseline: Report | None = None
    attempts: int = 0
    cost_usd: float = 0.0
    delivery: Delivery | None = None
    warnings: list[str] = field(default_factory=list)


class _BackendReviewer:
    def __init__(self, backend: Backend, on_cost: Callable[[float], None]) -> None:
        self.backend, self.on_cost = backend, on_cost

    def review(self, question, repo, contract):
        ok, why, cost = self.backend.review(question, repo, contract)
        self.on_cost(cost)
        return ok, why


class Commander:
    def __init__(
        self,
        backend: Backend,
        store: Store,
        config: RunConfig | None = None,
        approve: Callable[[GoalContract], bool] | None = None,
        echo: Callable[[str], None] | None = None,
    ) -> None:
        self.backend = backend
        self.store = store
        self.cfg = config or RunConfig()
        self.approve = approve
        self.echo = echo or (lambda s: None)

    # -- helpers ------------------------------------------------------------
    def _remaining(self, run_id: str) -> float | None:
        if self.cfg.budget_usd is None:
            return None
        return max(0.0, self.cfg.budget_usd - self.store.run(run_id)["cost_usd"])

    def _over_budget(self, run_id: str) -> bool:
        rem = self._remaining(run_id)
        return rem is not None and rem <= 1e-9

    def _finish(self, out: Outcome, status: str) -> Outcome:
        out.status = status
        out.cost_usd = self.store.run(out.run_id)["cost_usd"]
        self.store.set_run(out.run_id, status=status)
        self.store.log(out.run_id, "run", f"finished: {status}")
        self.echo(f"run {out.run_id}: {status} (cost ${out.cost_usd:.4f})")
        return out

    # -- main ---------------------------------------------------------------
    def run(self, prompt: str, repo: str | Path) -> Outcome:
        repo = Path(repo).resolve()
        run_id = self.store.create_run(prompt, str(repo), self.cfg.budget_usd)
        out = Outcome(run_id=run_id, status="running")
        self.store.log(run_id, "run", "started", data={"prompt": prompt})

        n_ctx = self.store.add_node(run_id, "context", "Gather repo context")
        ctx = gather(repo, crossdep_db=self.cfg.crossdep_db)
        self.store.set_node(
            n_ctx,
            "done",
            {"files": len(ctx.files), "tests": ctx.test_commands, "crossdep": ctx.crossdep_db, "graphify": ctx.graphify_graph},
        )

        # 1. Goal contract ---------------------------------------------------
        n_con = self.store.add_node(run_id, "contract", "Derive the goal contract", after=n_ctx)
        self.store.set_node(n_con, "running")
        try:
            raw, cost = self.backend.derive_contract(prompt, ctx)
            self.store.add_cost(run_id, n_con, cost)
            contract = GoalContract.from_dict(raw, prompt=prompt)
        except (ContractError, RuntimeError) as exc:
            self.store.set_node(n_con, "failed", {"error": str(exc)})
            out.warnings.append(str(exc))
            return self._finish(out, "failed")
        out.contract = contract
        self.store.set_run(run_id, contract_json=contract.to_json())
        self.store.set_node(n_con, "done", contract.to_dict())
        self.echo(contract.render())

        if self.approve is not None and not self.approve(contract):
            return self._finish(out, "cancelled")

        verifier = Verifier(
            repo,
            timeout=self.cfg.check_timeout,
            reviewer=_BackendReviewer(self.backend, lambda c: self.store.add_cost(run_id, None, c)),
        )

        # 2. Baseline: a contract whose blocking checks all pass before any
        #    work does not capture the request. Flag it loudly.
        n_base = self.store.add_node(run_id, "verify", "Baseline check before work", after=n_con)
        base = verifier.verify(contract, include_reviews=False)
        out.baseline = base
        self.store.set_node(n_base, "done", base.to_dict())
        if base.passed:
            msg = "every blocking check already passes before any change; the contract may not test the request"
            out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, n_base)

        # 3. Implement / verify / re-plan ------------------------------------
        guard = make_guard_hook(repo, contract.protected_paths)
        brief = self._brief(contract, None)
        prev = n_base
        report: Report | None = None
        for attempt in range(1, self.cfg.max_attempts + 1):
            if self._over_budget(run_id):
                out.report = report
                return self._finish(out, "over_budget")
            out.attempts = attempt
            n_imp = self.store.add_node(
                run_id, "implement", "Worker implements against the contract", after=prev, attempt=attempt
            )
            self.store.set_node(n_imp, "running")
            stop = make_stop_hook(
                verifier,
                contract,
                max_blocks=self.cfg.stop_blocks,
                on_report=lambda r, blocked, n=n_imp: self.store.log(
                    run_id, "stop-check", self._stop_msg(r, blocked), n, r.to_dict()
                ),
            )
            res = self.backend.work(brief, repo, Hooks(stop=stop, guard=guard), self._remaining(run_id))
            self.store.add_cost(run_id, n_imp, res.cost_usd)
            self.store.set_node(
                n_imp,
                "failed" if res.error else "done",
                {"summary": res.summary, "error": res.error, "session": res.session_id, "stop_blocks": stop.state["blocks"]},
            )

            n_ver = self.store.add_node(run_id, "verify", "Independent verification", after=n_imp, attempt=attempt)
            report = verifier.verify(contract)
            self.store.set_node(n_ver, "done" if report.passed else "failed", report.to_dict())
            self.echo(f"attempt {attempt}:\n{report.summary()}")
            if report.passed:
                out.report = report
                if self.cfg.deliver:
                    n_del = self.store.add_node(
                        run_id,
                        "deliver",
                        "Commit on a branch" + (" and open a draft PR" if self.cfg.open_pr else ""),
                        after=n_ver,
                    )
                    d = deliver(
                        repo, run_id, self._title(contract), self._pr_body(contract, report, run_id), open_pr=self.cfg.open_pr
                    )
                    out.delivery = d
                    self.store.set_node(n_del, "done", d.__dict__)
                return self._finish(out, "done")
            if res.error and "budget" in res.error:
                out.report = report
                return self._finish(out, "over_budget")
            if attempt < self.cfg.max_attempts:
                n_rep = self.store.add_node(run_id, "replan", "Re-plan from the failing checks", after=n_ver, attempt=attempt)
                brief = self._brief(contract, report, res.summary)
                self.store.set_node(n_rep, "done", {"failures": [f.id for f in report.failures]})
                self.store.log(
                    run_id,
                    "replan",
                    "new attempt with fresh context; failing: " + ", ".join(f.id for f in report.failures),
                    n_rep,
                )
                prev = n_rep
        out.report = report
        return self._finish(out, "failed")

    # -- text ---------------------------------------------------------------
    @staticmethod
    def _stop_msg(report: Report, blocked: bool) -> str:
        if report.passed:
            return "checks pass, worker may stop"
        failing = ", ".join(f.id for f in report.failures)
        return f"worker sent back: {failing}" if blocked else f"worker stopped with failing checks: {failing}"

    @staticmethod
    def _brief(contract: GoalContract, report: Report | None, last_summary: str = "") -> str:
        parts = [f"Request: {contract.prompt}", "", contract.render()]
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
    def _pr_body(contract: GoalContract, report: Report, run_id: str) -> str:
        return f"{contract.render()}\n\nVerification (run by Sarathi, not the worker):\n{report.summary()}\n\nRun: {run_id}"
