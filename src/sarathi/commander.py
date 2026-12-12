"""The commander loop.

    prompt -> context -> goal contract -> [approve] -> baseline check
           -> implement (Stop hook verifies) -> independent verify
           -> pass: deliver | fail: re-plan with the failures -> implement ...

Each step is a node in the run's plan graph (SQLite). Re-planning adds nodes,
so the graph grows to show what actually happened.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import checklint, discover, explore, impact, protect, refine, relevance
from . import council as council_mod
from .backends import Backend, Hooks
from .config import lag_text, workspace_lag
from .context import gather
from .contract import AUTO_KINDS, ContractError, Criterion, GoalContract
from .delivery import Delivery, deliver
from .hooks import make_guard_hook, make_stop_hook
from .store import Store
from .ticket import Ticket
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
    impact_depth: int = 2  # how many hops of callers the contract must cover
    stop_on_repeat: bool = True  # stop when the same checks fail on two attempts in a row
    refine: bool = True  # before stopping, ask a separate reviewer whether those checks are wrong
    # The discovery agent (explore.py): explores what is set up here, read-only, before the contract.
    explore: bool = True  # off = no agent at all
    mcp: bool = True  # let it ask the MCP servers already set up (read-only lookups only)
    local_tools: bool = True  # let it run read-only commands of local tools (kubectl, helm, gh, ...)
    workspace: bool = True  # let it read the other repos of the workspace `sarathi init` set up
    mcp_home: str | None = None  # where ~/.claude.json lives (default $HOME)
    mcp_configs: list[str] = field(default_factory=list)  # more MCP config files to read
    workspace_repos: list[str] | None = None  # default: the workspace from `sarathi init` that holds the repo
    explore_budget_usd: float = 0.5  # the agent's own cap, inside the run's budget
    explore_turns: int = 30
    explore_items: int = 12
    relevance: bool = True  # reviewers drop discovered items the request does not need
    relevance_threshold: float = 4.0  # dropped only when every reviewer scores an item below this (0-10)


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
    discovery: discover.Discovery | None = None  # what Sarathi found for a ticket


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
        graph: impact.DepGraph | None = None,
        approve_refinement: Callable[[Criterion, Criterion, str], bool] | None = None,
        council: council_mod.Council | None = None,  # review council (council.py); None = no council
    ) -> None:
        self.backend = backend
        self.council = council
        self.approve_refinement = approve_refinement
        self.store = store
        self.cfg = config or RunConfig()
        self.approve = approve
        self.echo = echo or (lambda s: None)
        self.graph = graph
        self.run_id: str | None = None  # the current run, for callers that report on it while it runs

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

    def _state_inside(self, repo: Path) -> bool:
        if self.store.path == ":memory:":
            return False
        return Path(self.store.path).resolve().is_relative_to(repo)

    # -- main ---------------------------------------------------------------
    def run(self, prompt: str, repo: str | Path, contract: dict | None = None, ticket: Ticket | None = None) -> Outcome:
        """Run one request. `contract` skips derivation and uses a contract written earlier
        (for example by `sarathi contract`, so a person can read it before any code changes).
        It is still checked against the callers, and Sarathi's own checks are added again.
        With `ticket`, the ticket is the request (`prompt` adds extra instructions) and Sarathi
        discovers the context it needs before deriving the contract."""
        repo = Path(repo).resolve()
        if ticket is not None:
            prompt = ticket.as_prompt(prompt)
        given = contract
        run_id = self.run_id = self.store.create_run(prompt, str(repo), self.cfg.budget_usd)
        out = Outcome(run_id=run_id, status="running")
        self.store.log(run_id, "run", "started", data={"prompt": prompt})
        if self._state_inside(repo):
            msg = (
                "Sarathi's state file is inside the repo, so repo-wide checks (grep -r and the like) also search it "
                "and can match the contract's own text. Keep it outside the repo (the CLI default is $SARATHI_HOME)."
            )
            out.warnings.append(msg)
            self.store.log(run_id, "warning", msg)
            self.echo("warning: " + msg)

        n_ctx = self.store.add_node(run_id, "context", "Gather repo context")
        ctx = gather(repo, crossdep_db=self.cfg.crossdep_db)
        lag, fetched_at = workspace_lag(repo)
        if lag:
            # The map and the worker see the local checkout; say so rather than pull for him.
            self.echo(f"warning: {lag_text(lag, fetched_at)}. This run works on your local code; pull first to include them")
        self.store.set_node(
            n_ctx,
            "done",
            {
                "files": len(ctx.files),
                "tests": ctx.test_commands,
                "crossdep": ctx.crossdep_db,
                "graphify": ctx.graphify_graph,
                **({"behind_upstream": lag} if lag else {}),
            },
        )

        graph = self.graph or impact.graph_for(repo, ctx.crossdep_db, ctx.crossdep_bin)
        found: list[str] = []
        if ticket is not None:
            n_ctx, out.discovery = self._discover(run_id, n_ctx, repo, ticket, graph, ctx)
            found = [i.ref for i in out.discovery.of("service")]
        elif self.cfg.explore and given is None:
            n_ctx, out.discovery = self._explore_prompt(run_id, n_ctx, repo, prompt, ctx)
        if graph is not None:
            n_imp0 = self.store.add_node(run_id, "impact", "Find callers of the services the request names", after=n_ctx)
            named = impact.services_named(prompt, graph.services(), repo.resolve().name) or found
            pre = impact.callers_of(graph, repo, named, self.cfg.impact_depth)
            aside = list(getattr(graph, "set_aside", []))
            ctx.impact = "\n\n".join(x for x in (impact.render(pre, aside), impact.collision_note(graph, named)) if x)
            self.store.set_node(
                n_imp0,
                "done",
                {"services": named, "callers": [c.edge for c in pre], "set_aside": [a.edge for a in aside]},
            )
            n_ctx = n_imp0

        # 1. Goal contract ---------------------------------------------------
        n_con = self.store.add_node(
            run_id, "contract", "Derive the goal contract" if given is None else "Check the given contract", after=n_ctx
        )
        self.store.set_node(n_con, "running")
        feedback = ""
        callers: list[impact.Caller] = []
        try:
            if given is not None:
                raw = {**given, "criteria": [c for c in given.get("criteria", []) if c.get("kind") not in AUTO_KINDS]}
                known = set(graph.services()) if graph is not None else None
                contract = GoalContract.from_dict(raw, prompt=prompt, known_services=known)
                bad = checklint.lint(contract)
                if bad:
                    raise ContractError("given contract has checks that can never pass: " + "; ".join(bad))
                if graph is not None:
                    feedback, callers = self._impact_feedback(graph, repo, contract)
                    if feedback:
                        raise ContractError("given contract leaves callers unchecked: " + feedback)
                self.store.log(run_id, "contract", "contract given, not derived", n_con)
            else:
                contract, callers = self._derive(run_id, n_con, prompt, ctx, graph, repo)
        except (ContractError, RuntimeError) as exc:
            self.store.set_node(n_con, "failed", {"error": str(exc)})
            out.warnings.append(str(exc))
            return self._finish(out, "failed")
        out.warnings += self._add_auto_checks(contract, repo, graph is not None)
        # --- review council, plan gate (council.py) ---
        n_plan = n_con
        if self.council is not None:
            contract, callers, n_plan, stop = self._council_plan(
                out, run_id, prompt, ctx, graph, repo, contract, callers, given, n_con
            )
            if stop:
                out.contract = contract
                self.store.set_node(n_con, "done", {**contract.to_dict(), "callers": [c.edge for c in callers]})
                return self._finish(out, stop)
        out.contract = contract
        self.store.set_run(run_id, contract_json=contract.to_json())
        self.store.set_node(n_con, "done", {**contract.to_dict(), "callers": [c.edge for c in callers]})
        self.echo(contract.render())

        if self.approve is not None and not self.approve(contract):
            return self._finish(out, "cancelled")

        verifier = Verifier(
            repo,
            graph=graph,
            timeout=self.cfg.check_timeout,
            reviewer=_BackendReviewer(self.backend, lambda c: self.store.add_cost(run_id, None, c)),
        )

        # 2. Baseline: a contract whose blocking checks all pass before any
        #    work does not capture the request. Flag it loudly.
        n_base = self.store.add_node(run_id, "verify", "Baseline check before work", after=n_plan)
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
        last_failing: list[str] | None = None
        before = refine.untracked(repo)  # so refinement can tell which files this run added
        refined = False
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
            if report.passed and self.council is not None:  # --- review council, change gate (council.py) ---
                contract, report, n_ver, stop = self._council_change(
                    out, run_id, repo, verifier, contract, report, n_ver, attempt, before
                )
                if stop:
                    out.report = report
                    return self._finish(out, stop)
            if report.passed:
                return self._done(out, run_id, repo, contract, report, n_ver)
            if res.error and "budget" in res.error:
                out.report = report
                return self._finish(out, "over_budget")
            failing = sorted(f.id for f in report.failures)
            if failing == last_failing and self.cfg.refine and not refined and not self._over_budget(run_id):
                refined = True
                contract, report, n_ver = self._refine(
                    out, run_id, repo, verifier, contract, report, n_ver, attempt, refine.run_added(repo, before)
                )
                if report.passed and self.council is not None:  # --- review council, change gate (council.py) ---
                    contract, report, n_ver, stop = self._council_change(
                        out, run_id, repo, verifier, contract, report, n_ver, attempt, before
                    )
                    if stop:
                        out.report = report
                        return self._finish(out, stop)
                if report.passed:
                    return self._done(out, run_id, repo, contract, report, n_ver)
                failing = sorted(f.id for f in report.failures)
            if self.cfg.stop_on_repeat and attempt < self.cfg.max_attempts and failing == last_failing:
                msg = (
                    "stopped early: the same checks failed on two attempts in a row ("
                    + ", ".join(failing)
                    + "). The check may be wrong, or the request may need more than the contract allows;"
                    " look at the check before paying for another attempt."
                )
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg, n_ver)
                self.echo(msg)
                out.report = report
                return self._finish(out, "stuck")
            last_failing = failing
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

    def _discover(self, run_id: str, after: str, repo: Path, ticket: Ticket, graph, ctx) -> tuple[str, discover.Discovery]:
        """Record the ticket and what discovery found on the plan graph; hand both to derivation."""
        n_t = self.store.add_node(run_id, "ticket", f"Read ticket {ticket.key}", after=after)
        self.store.set_node(n_t, "done", ticket.to_dict())
        n_d = self.store.add_node(run_id, "discover", "Find the code, docs and history the ticket touches", after=n_t)
        found = discover.discover(repo, ticket, graph)
        self.store.set_node(n_d, "done", found.to_dict())
        self.echo(f"discovery: {len(found.items)} items for {', '.join(found.terms) or 'no terms'}")
        request = ticket.as_prompt("")
        if self.cfg.explore:
            n_d = self._explore(run_id, n_d, repo, request, found)
        if self.cfg.relevance and found.items:
            n_d = self._relevance(run_id, n_d, request, found)
        ctx.discovery = found.render()
        ctx.gaps = found.gaps
        return n_d, found

    def _explore_prompt(self, run_id: str, after: str, repo: Path, prompt: str, ctx) -> tuple[str, discover.Discovery | None]:
        """A plain prompt: only the agent's findings (the worker reads the repo itself), pruned the same way."""
        found = discover.Discovery(about="request")
        n = self._explore(run_id, after, repo, prompt, found)
        if n == after:
            return after, None
        if self.cfg.relevance and found.items:
            n = self._relevance(run_id, n, prompt, found)
        if found.items:
            ctx.discovery = found.render()
        return n, found

    def _explore(self, run_id: str, after: str, repo: Path, request: str, found: discover.Discovery) -> str:
        """The discovery agent explores what is set up here, read-only; every call is recorded on the plan graph."""
        cfg = self.cfg
        sources = explore.survey(
            repo,
            mcp=cfg.mcp,
            local_tools=cfg.local_tools,
            files=cfg.workspace,
            mcp_home=cfg.mcp_home,
            mcp_configs=cfg.mcp_configs,
            workspace_repos=cfg.workspace_repos,
        )
        if not sources.outside_repo():
            return after  # nothing beyond the repo itself, which the worker reads anyway
        n = self.store.add_node(run_id, "explore", "Explore connected tools, local tools and workspace repos", after=after)
        self.store.set_node(n, "running")
        res = explore.ExploreResult(sources=sources)
        budget = cfg.explore_budget_usd
        rem = self._remaining(run_id)
        if rem is not None:
            budget = min(budget, rem)
        box = explore.Toolbox(sources, res.calls)
        try:
            raw, res.cost_usd, res.error = self.backend.explore(
                explore.ask_for(request, found.render() if found.items else ""),
                box,
                max_items=cfg.explore_items,
                max_turns=cfg.explore_turns,
                budget_usd=budget,
            )
            res.items = explore.clean_items(raw, sources, cfg.explore_items)
        except Exception as e:  # a broken server or tool must not stop the run
            res.error = str(e)[:300]
        self.store.add_cost(run_id, n, res.cost_usd)
        for it in res.items:
            found.items.append(
                discover.Item(
                    explore.kind_of(it["source"]),
                    f"{it['source']}: {it['ref']}",
                    f"{it['why']} (via {it['via']})",
                    0.0,
                    [it["summary"]],
                )
            )
        self.store.set_node(n, "failed" if res.error and not res.items else "done", res.to_dict())
        denied = sum(1 for c in res.calls if not c.get("allowed"))
        self.echo(
            f"explore: {len(res.items)} items from {len(res.calls)} calls"
            + (f" ({denied} refused)" if denied else "")
            + (f"; error: {res.error}" if res.error else "")
        )
        return n

    def _relevance(self, run_id: str, after: str, request: str, found: discover.Discovery) -> str:
        """Separate reviewers drop what the request does not need; the dropped items stay on the plan graph."""
        n = self.store.add_node(run_id, "relevance", "Drop context the request does not need", after=after)
        res = relevance.review(self.backend, request, found, self.cfg.relevance_threshold)
        self.store.add_cost(run_id, n, res.cost_usd)
        relevance.apply(found, res)
        self.store.set_node(n, "done", res.to_dict())
        self.echo(f"relevance: kept {len(res.kept)}, dropped {len(res.dropped)}")
        return n

    def _done(self, out: Outcome, run_id: str, repo: Path, contract: GoalContract, report: Report, after: str) -> Outcome:
        out.report = report
        if self.cfg.deliver:
            n_del = self.store.add_node(
                run_id,
                "deliver",
                "Commit on a branch" + (" and open a draft PR" if self.cfg.open_pr else ""),
                after=after,
            )
            d = deliver(repo, run_id, self._title(contract), self._pr_body(contract, report, run_id), open_pr=self.cfg.open_pr)
            out.delivery = d
            self.store.set_node(n_del, "done", d.__dict__)
        return self._finish(out, "done")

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
            answer, cost = self.backend.refine_check(old, f.detail, change, repo, contract)
            self.store.add_cost(run_id, n, cost)
            d = refine.judge(old, answer, added, contract)
            if d.proposed is not None and not d.auto:
                d.applied = bool(self.approve_refinement and self.approve_refinement(old, d.proposed, d.reason))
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
        report = verifier.verify(contract)
        self.store.set_node(n_ver, "done" if report.passed else "failed", report.to_dict())
        self.echo(f"after refinement:\n{report.summary()}")
        return contract, report, n_ver

    # -- review council (council.py) -----------------------------------------
    def _council_plan(self, out, run_id, prompt, ctx, graph, repo: Path, contract, callers, given, after: str):
        """Plan gate. Returns (contract, callers, last node, stop status or None).

        Added checks are kept. Objections send a derived contract back once; if the same seats still
        object, or the contract was given (nothing to derive again), the run stops before any code changes."""
        assert self.council is not None
        if given is not None and council_mod.reviewed_by_council(given):
            self.store.log(run_id, "council", "given contract already carries council checks; plan gate skipped", after)
            return contract, callers, after, None
        known = set(graph.services()) if graph is not None else None
        kept: list[Criterion] = []
        lenses = None
        for round_ in (1, 2):
            if self._over_budget(run_id):
                msg = "the budget ran out before the council could review the plan"
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg, after)
                return contract, callers, after, "over_budget"
            title = "Council reviews the plan" + (" again" if round_ == 2 else "")
            n = self.store.add_node(run_id, "council", title, after=after)
            self.store.set_node(n, "running")
            v = self.council.review(
                council_mod.PLAN,
                contract,
                repo,
                facts=self._council_facts(ctx),
                lenses=lenses,
                budget_usd=self._remaining(run_id),
                known_services=known,
            )
            self.store.add_cost(run_id, n, v.cost_usd)
            contract = council_mod.merge(contract, v.added)
            kept += v.added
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
            except (ContractError, RuntimeError) as exc:
                self.store.set_node(n2, "failed", {"error": str(exc)})
                out.warnings.append(str(exc))
                return contract, callers, n2, "failed"
            out.warnings += self._add_auto_checks(contract, repo, graph is not None)
            contract = council_mod.merge(contract, kept)
            self.store.set_node(n2, "done", contract.to_dict())
            after = n2
        return contract, callers, after, None  # not reached

    @staticmethod
    def _council_facts(ctx) -> str:
        parts = [ctx.impact or ""]
        if getattr(ctx, "gaps", None):
            parts.append(
                "The ticket leaves these open (the contract should state its assumptions):\n"
                + "\n".join(f"- {g}" for g in ctx.gaps)
            )
        return "\n\n".join(p for p in parts if p)

    def _council_change(self, out, run_id, repo: Path, verifier, contract, report, after: str, attempt: int, before):
        """Change gate, once every check passes. Returns (contract, report, last node, stop status or None).

        Checks a seat adds join the contract and run now. Objections become failing lines in the
        report, so the loop re-plans on them like on any failing check."""
        assert self.council is not None
        if self._over_budget(run_id):
            msg = "the budget ran out before the council could review the change; nothing was delivered"
            out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, after)
            return contract, report, after, "over_budget"
        added = refine.run_added(repo, before)
        n = self.store.add_node(run_id, "council", "Council reviews the change", after=after, attempt=attempt)
        self.store.set_node(n, "running")
        v = self.council.review(
            council_mod.CHANGE,
            contract,
            repo,
            change=refine.change_text(repo, added),
            report=report,
            changed_files=council_mod.changed_files(repo, added),
            budget_usd=self._remaining(run_id),
        )
        self.store.add_cost(run_id, n, v.cost_usd)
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
            report = verifier.verify(contract)
        report = Report(results=[*report.results, *v.failures()])
        self.store.set_node(n_ver, "done" if report.passed else "failed", report.to_dict())
        self.echo(f"after the council:\n{report.summary()}")
        return contract, report, n_ver, None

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
                        "the ticket leaves these open and the contract states no assumptions about them: " + "; ".join(ctx.gaps)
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
        """Checks Sarathi adds itself: protected functions stay unchanged; changes stay in scope."""
        warnings = []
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
                warnings.append(f"protected {entry} was not found before work; not checked")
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
        if have_graph:
            contract.criteria.append(
                Criterion(
                    id=uid("impact-scope"),
                    description="Every service the change touches that has callers is covered by this contract",
                    kind="impact_scope",
                )
            )
        return warnings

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
