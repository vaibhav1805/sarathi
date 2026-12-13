"""The commander loop.

    prompt -> context -> goal contract -> [approve] -> baseline check
           -> implement (Stop hook verifies) -> independent verify
           -> pass: deliver | fail: re-plan with the failures -> implement ...

Each step is a node in the run's plan graph (SQLite). Re-planning adds nodes,
so the graph grows to show what actually happened.

The loop shapes itself (stages.py): before any paid stage, a planner picks the
fewest stages this request needs (discovery, research, design, reviewers), on
top of a floor every code change keeps (contract, worker, Sarathi's own checks,
a security review, a cost cap). Evidence found during the run adds stages, and
the run records which stages changed its outcome.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import backends, checklint, discover, explore, impact, protect, refine, relevance, scan, scorecard, stages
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

# The budget (issue #38): one pool every stage spends from, and a reserve only the security review and
# delivery may use. With no budget flag a run gets DEFAULT_BUDGET_USD; `--no-budget` (budget_usd=None) has no cap.
DEFAULT_BUDGET_USD = 200.0
RESERVE_SHARE = 0.05  # the reserve, unless --security-budget sets one round's cap: $10 of the default $200
STALL_ROUNDS = 2  # attempts in a row that fail no fewer checks than the best one so far before the run stops
MIN_CALL_USD = 0.10  # no model call starts with a cap below this; a review cut off mid-answer is worth nothing (#40)
EPS = 1e-9


@dataclass
class RunConfig:
    budget_usd: float | None = DEFAULT_BUDGET_USD  # None = no cap at all (`--no-budget`)
    # May be spent past the cap, only to finish work already started: an attempt in flight, the security
    # review, delivery. No new attempt and no optional stage starts on it.
    budget_buffer_usd: float = 0.0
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
    # The stage caps: None = the stage spends from the shared pool; a figure is a hard cap for that stage.
    explore_budget_usd: float | None = None
    explore_turns: int = 30
    explore_items: int = 12
    relevance: bool = True  # reviewers drop discovered items the request does not need
    relevance_threshold: float = 4.0  # dropped only when every reviewer scores an item below this (0-10)
    # The self-shaping loop (stages.py).
    loop: str = "auto"  # auto: model planner, rules when it fails | rules | full (every stage)
    research: str = "auto"  # auto | off | always
    design: str = "auto"
    security: str = "auto"  # part of the floor for code changes; off only by a person's choice
    research_budget_usd: float | None = None
    design_budget_usd: float | None = None
    security_budget_usd: float | None = None  # per review round; one round's cap is kept in reserve
    security_rounds: int = 2  # high or critical findings send the work back at most this many times
    research_web: bool = False  # let the research stage search the web
    min_call_usd: float = MIN_CALL_USD  # the least a model call may start with; less left is "not enough budget"
    scanners: bool = True  # run bandit, gitleaks, semgrep on the change when already installed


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
    loop: stages.LoopPlan | None = None  # the stages this run chose, and why
    answer: str = ""  # for a question (an analysis run): the answer
    effects: list[stages.Effect] = field(default_factory=list)  # which stages changed the outcome
    security_notes: list[dict[str, str]] = field(default_factory=list)  # medium and low findings, for the PR
    scorecard: dict | None = None  # how the run went (scorecard.py); also kept in the run store
    scorecard_path: str = ""  # where scorecard.json was written, outside the repo


class _BackendReviewer:
    """Answers kind=review checks with the backend's reviewer. Each call is capped by what the run may
    still spend on it (`budget`); with less than `min_usd` left the check is not run, and so does not pass."""

    def __init__(
        self,
        backend: Backend,
        on_cost: Callable[[float], None],
        budget: Callable[[], float | None] = lambda: None,
        min_usd: float = MIN_CALL_USD,
    ) -> None:
        self.backend, self.on_cost, self.budget, self.min_usd = backend, on_cost, budget, min_usd

    def review(self, question, repo, contract):
        cap = self.budget()
        if cap is not None and cap < self.min_usd - EPS:
            return False, (f"{backends.NOT_PAID} ${cap:.2f} was left for it, under the ${self.min_usd:.2f} a review call needs")
        ok, why, cost = self.backend.review(question, repo, contract, budget_usd=cap)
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
        stop_at_contract: bool = False,  # `sarathi contract`: end at the contract with status "contract"
    ) -> None:
        self.stop_at_contract = stop_at_contract
        self.backend = backend
        self.council = council
        self.approve_refinement = approve_refinement
        self.store = store
        self.cfg = config or RunConfig()
        self.approve = approve
        self.echo = echo or (lambda s: None)
        self.graph = graph
        self.run_id: str | None = None  # the current run, for callers that report on it while it runs
        self._cap: float | None = self.cfg.budget_usd  # the run's cost cap; None = `--no-budget`
        self._plan: stages.LoopPlan | None = None
        self._fx: dict[str, dict] = {}  # stage -> {"changed": bool | None, "how": str}
        self._security_blocks = 0
        self._plan_shown = ""
        self._design_attempt = 0
        self._explore_error = ""  # why the last explore stage failed, if it did
        self._out: Outcome | None = None  # the run in progress, for helpers that add warnings
        self._cost_node: str | None = None  # the node that pays for review checks (baseline, implement or verify)
        self._stop_reason = ""  # why the run stopped, when it was money
        self._floor_checks = False  # review checks run for the security review, so they may use the reserve and buffer

    # -- helpers ------------------------------------------------------------
    # The budget is one pool with two limits. Any stage, attempt, council or refinement may spend what is
    # left of the cap after the reserve. Floor work already owed (the security review of a change that
    # passed, delivery) may also spend the reserve and the buffer. With no cap, nothing is limited, and the
    # stall guard and the attempt limit are what stop a run that is going nowhere.
    def _spent(self, run_id: str) -> float:
        return self.store.run(run_id)["cost_usd"]

    def _buffer(self) -> float:
        return max(0.0, self.cfg.budget_buffer_usd or 0.0)

    def _reserve(self) -> float:
        """Kept back for the floor: one security round's cap when security is on the plan. Delivery is git only."""
        plan = self._plan
        if self._cap is None or plan is None or plan.kind != "change" or not plan.has("security"):
            return 0.0
        return max(0.0, min(self._cap, self._security_round_cap()))

    def _spendable(self, run_id: str) -> float | None:
        """What new or optional work may spend: the cap, less the reserve, less what is spent."""
        if self._cap is None:
            return None
        return max(0.0, self._cap - self._reserve() - self._spent(run_id))

    def _owed(self, run_id: str) -> float | None:
        """What floor work already owed may spend: the cap plus the buffer, less what is spent."""
        if self._cap is None:
            return None
        return max(0.0, self._cap + self._buffer() - self._spent(run_id))

    def _over_budget(self, run_id: str) -> bool:
        """True when what is left for new work cannot pay for even one model call."""
        left = self._spendable(run_id)
        return left is not None and left < self._min_call() - EPS

    def _min_call(self) -> float:
        return max(0.0, self.cfg.min_call_usd)

    def _security_round_cap(self) -> float:
        """One security round's cap: the flag when set, else RESERVE_SHARE of the run's cap, and never less than
        one model call's minimum. Also the reserve. With no cap (`--no-budget`) there is no round cap and no reserve."""
        cap = self.cfg.security_budget_usd
        if cap is not None:
            return cap
        return max(RESERVE_SHARE * self._cap, self._min_call()) if self._cap is not None else 0.0

    def _review_cap(self, run_id: str) -> float | None:
        """What one review check may spend: what new work may spend, or, for the checks the security review
        runs again, what floor work may spend (the reserve and the buffer)."""
        return self._owed(run_id) if self._floor_checks else self._spendable(run_id)

    def _stage_cap(self, run_id: str, stage: str) -> tuple[float | None, dict]:
        """The cap one stage call gets, and what to record about it on the stage's node.

        A stage flag (`--design-budget` and the like) is a hard cap for that stage. Without one the stage
        spends from the shared pool: what is left after the reserve, or for the security review, what is
        left with the reserve and the buffer. None means no cap at all (`--no-budget`, no stage flag)."""
        explicit = getattr(self.cfg, f"{stage}_budget_usd")
        left = self._owed(run_id) if stage == "security" else self._spendable(run_id)
        if explicit is not None:
            cap = explicit if left is None else min(explicit, left)
            return cap, {"cap": round(cap, 6), "set_by": "flag"}
        return left, {"cap": None if left is None else round(left, 6), "set_by": "pool"}

    def _too_little(self, cap: float | None) -> bool:
        """A cap that cannot pay for one model call: the call would be cut off before it answers."""
        return cap is not None and cap < self._min_call() - EPS

    @staticmethod
    def _budget_used(info: dict, cost: float) -> dict:
        """The stage's budget record once its cost is known."""
        return {**info, "spent": round(cost, 6)}

    @staticmethod
    def _unpaid(report: Report) -> list[str]:
        """The failing checks that failed only because the budget could not pay for them, when that is all
        that failed. Another attempt cannot fix those; only more budget can."""
        fails = report.failures
        if not fails or not all(f.detail.startswith(backends.NOT_PAID) for f in fails):
            return []
        return [f.id for f in fails]

    def _money_stop(self, out: Outcome, run_id: str, msg: str, node: str | None = None) -> str:
        """Record why money stops the run: a warning, the log, the terminal, and (in `_finish`) the run itself."""
        self._stop_reason = msg
        out.warnings.append(msg)
        self.store.log(run_id, "warning", msg, node)
        self.echo("warning: " + msg)
        return "over_budget"

    def _skip_for_money(self, out: Outcome | None, run_id: str, node: str, stage: str, cap: float | None, info: dict) -> None:
        """An optional stage that cannot be paid for is skipped with a warning; the run goes on."""
        msg = f"skipped the {stage} stage: ${cap or 0.0:.2f} is left for it, under the ${self._min_call():.2f} a model call needs"
        self.store.set_node(node, "skipped", {"reason": "not enough budget", "budget": info})
        if out is not None:
            out.warnings.append(msg)
        self.store.log(run_id, "warning", msg, node)
        self.echo("warning: " + msg)
        self._fx[stage] = {"changed": None, "how": "did not run: not enough budget", "ran": False}

    def _money_left(self, run_id: str) -> str:
        """Where the money stands, for a stop message."""
        if self._cap is None:
            return f"${self._spent(run_id):.2f} spent, no cap"
        return (
            f"${self._spent(run_id):.2f} spent of the ${self._cap:.2f} cap, ${self._reserve():.2f} kept for the security review"
        )

    def _attempt_gate(self, run_id: str, attempt: int, last_cost: float | None) -> str:
        """Why this attempt cannot start, or "". The first attempt has no cost to go by, so it only needs
        enough for one model call; later ones need at least what the last attempt cost, with the reserve kept back."""
        left = self._spendable(run_id)
        enough = left is not None and left >= self._min_call() - EPS
        if left is None or (enough and (last_cost is None or left >= last_cost - EPS)):
            return ""
        assert self._cap is not None
        reserve = self._reserve()
        msg = f"stopped before attempt {attempt}: ${left:.2f} is left of the ${self._cap:.2f} cap"
        if reserve:
            msg += f" once ${reserve:.2f} is kept for the security review"
        if last_cost is not None and enough:
            msg += f", and attempt {attempt - 1} cost ${last_cost:.2f}"
        elif not enough:
            msg += f", under the ${self._min_call():.2f} a model call needs"
        return msg + ". Nothing was delivered; raise --budget to go on."

    def _finish(self, out: Outcome, status: str) -> Outcome:
        out.status = status
        self._record_effects(out)
        out.cost_usd = self._spent(out.run_id)
        used = min(self._buffer(), out.cost_usd - self._cap) if self._cap is not None else 0.0
        if used > EPS:
            msg = (
                f"used ${used:.2f} of the ${self._buffer():.2f} budget buffer to finish work already started "
                f"(spent ${out.cost_usd:.2f} against a cap of ${self._cap:.2f})"
            )
            out.warnings.append(msg)
            self.store.log(out.run_id, "warning", msg, data={"buffer_used_usd": round(used, 6)})
            self.echo("warning: " + msg)
        reason = ""
        if status == "over_budget":
            reason = self._stop_reason or f"the run's cost cap of ${self._cap or 0.0:.2f} was reached"
        self.store.set_run(
            out.run_id,
            status=status,
            budget_usd=self._cap,
            buffer_usd=self._buffer(),
            reserve_usd=self._reserve(),
            stop_reason=reason or None,
        )
        self.store.log(out.run_id, "run", f"finished: {status}" + (f": {reason}" if reason else ""))
        try:
            out.scorecard, out.scorecard_path = scorecard.write(self.store, out.run_id)
        except OSError as exc:  # the scorecard is still on the run in the store
            self.echo(f"warning: scorecard.json was not written: {exc}")
        self.echo(f"run {out.run_id}: {status} (cost ${out.cost_usd:.4f})" + (f": {reason}" if reason else ""))
        return out

    def _state_inside(self, repo: Path) -> bool:
        if self.store.path == ":memory:":
            return False
        return Path(self.store.path).resolve().is_relative_to(repo)

    # -- main ---------------------------------------------------------------
    def run(self, prompt: str, repo: str | Path, contract: dict | None = None, ticket: Ticket | None = None) -> Outcome:
        """Run one request (see `_run`). A run that is interrupted (Ctrl-C, SIGTERM, a crash) is not left
        showing "running": it is marked stopped or failed, with what is known of the spend in progress."""
        self.run_id = None
        try:
            return self._run(prompt, repo, contract, ticket)
        except BaseException as exc:
            if self.run_id is not None and self.store.run(self.run_id)["status"] == "running":
                self._interrupted(self.run_id, exc)
            raise

    def _interrupted(self, run_id: str, exc: BaseException) -> None:
        killed = isinstance(exc, (KeyboardInterrupt, SystemExit))
        why = "stopped mid-run" if killed else f"crashed: {type(exc).__name__}: {str(exc)[:200]}"
        usage = backends.inflight_usage() if killed else None
        backends.clear_inflight()
        data = None
        if usage and any(usage.get(k) for k in backends.TOKEN_KEYS):
            data = {"unfinished_call": usage}
            why += (
                f"; the model call in progress had used {usage['input_tokens']} input, {usage['output_tokens']} output"
                f" and {usage['cache_read_input_tokens']} cache-read tokens. The SDK reports dollars only when a call"
                " finishes, so that call's spend is not in the run's cost"
            )
        self.store.stop_run(run_id, "stopped" if killed else "failed", why, data=data)
        self.echo(f"run {run_id}: {'stopped' if killed else 'failed'} ({why})")

    def _run(self, prompt: str, repo: str | Path, contract: dict | None = None, ticket: Ticket | None = None) -> Outcome:
        """Run one request. `contract` skips derivation and uses a contract written earlier
        (for example by `sarathi contract`, so a person can read it before any code changes).
        It is still checked against the callers, and Sarathi's own checks are added again.
        With `ticket`, the ticket is the request (`prompt` adds extra instructions) and Sarathi
        discovers the context it needs before deriving the contract.

        A question that asks for no change (an analysis) ends with status "answered" and
        `Outcome.answer`; nothing in the repo changes."""
        repo = Path(repo).resolve()
        if ticket is not None:
            prompt = ticket.as_prompt(prompt)
        given = contract
        run_id = self.run_id = self.store.create_run(prompt, str(repo), self.cfg.budget_usd)
        out = Outcome(run_id=run_id, status="running")
        self._out = out
        self._explore_error = ""
        self._cap = self.cfg.budget_usd
        self._plan = None
        self._cost_node = None
        self._stop_reason = ""
        self._floor_checks = False
        self.store.set_run(run_id, buffer_usd=self._buffer())
        self._fx = {}
        self._security_blocks = 0
        self._plan_shown = ""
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
        if ticket is not None:  # reading the ticket and the repo costs nothing, so it comes before the planner
            n_ctx, out.discovery = self._ticket(run_id, n_ctx, repo, ticket, graph)
            found = [i.ref for i in out.discovery.of("service")]
            ctx.gaps = list(out.discovery.gaps)

        # 0. Plan the loop: the fewest stages this request needs (stages.py) --
        named = impact.services_named(prompt, graph.services(), repo.name) or found if graph is not None else []
        pre = impact.callers_of(graph, repo, named, self.cfg.impact_depth) if graph is not None and named else []
        sig = stages.Signals(
            prompt=prompt,
            ticket=ticket is not None,
            gaps=len(ctx.gaps),
            services=list(named),
            callers=len(pre),
            given_contract=given is not None,
            explore_available=self.cfg.explore,
            web=self.cfg.research_web,
        )
        n_ctx = self._plan_loop(out, run_id, n_ctx, sig)
        plan = self._plan
        assert plan is not None

        if ticket is not None:
            n_ctx = self._ticket_context(run_id, n_ctx, repo, ticket, out.discovery, ctx, plan.has("explore"))
        elif plan.has("explore"):
            n_ctx, out.discovery = self._explore_prompt(run_id, n_ctx, repo, prompt, ctx)
            if out.discovery is None:
                self._fx["explore"] = {"changed": False, "how": "nothing set up beyond the repo to explore", "ran": False}
            elif self._explore_error:
                self._fx["explore"] = {"changed": False, "how": f"failed: {self._explore_error}", "failed": True}
            else:
                self._fx["explore"] = {
                    "changed": bool(out.discovery.items),
                    "how": f"{len(out.discovery.items)} item(s) kept for "
                    + ("the answer" if plan.kind == "analysis" else "the contract"),
                }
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
            if pre and not sig.callers and plan.kind == "change":
                n_ctx = self._escalate_seat(
                    run_id, n_ctx, "impact", f"discovery found {len(pre)} caller(s) of the services this touches", "discovery"
                )

        if plan.has("research"):
            n_ctx = self._stage(out, run_id, n_ctx, "research", prompt, ctx)
        if plan.kind == "analysis":
            return self._answered(out, run_id, n_ctx)
        if plan.has("design"):
            n_ctx = self._stage(out, run_id, n_ctx, "design", prompt, ctx)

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
        # --- review council, plan gate (council.py); the seats come from the loop plan ---
        n_plan = n_con
        lenses = self._seats(run_id, n_con, council_mod.PLAN, contract)
        if lenses:
            contract, callers, n_plan, stop = self._council_plan(
                out, run_id, prompt, ctx, graph, repo, contract, callers, given, n_con, lenses
            )
            if stop:
                out.contract = contract
                self.store.set_node(n_con, "done", {**contract.to_dict(), "callers": [c.edge for c in callers]})
                return self._finish(out, stop)
        out.contract = contract
        self.store.set_run(run_id, contract_json=contract.to_json())
        self.store.set_node(n_con, "done", {**contract.to_dict(), "callers": [c.edge for c in callers]})
        if plan.render() != self._plan_shown:  # show the loop again at the gate only when it grew
            self.echo("The loop changed since it was planned:\n" + plan.render())
        self.echo(contract.render())

        if self.stop_at_contract:  # asked only for the contract; nothing was turned down
            return self._finish(out, "contract")
        if self.approve is not None:
            ok = bool(self.approve(contract))
            self._asked(run_id, "contract", ok, n_plan)
            if not ok:
                return self._finish(out, "cancelled")

        if self._cap is None:  # `--no-budget`: a person's choice, said once; spend is still recorded
            msg = (
                "no budget cap (--no-budget): every stage may spend what it needs; the spend is recorded, "
                f"and the run still stops after {self.cfg.max_attempts} attempts or when it stalls"
            )
            self.store.log(run_id, "run", msg, n_plan)
            self.echo(msg)

        verifier = Verifier(
            repo,
            graph=graph,
            timeout=self.cfg.check_timeout,
            # a review check is paid by the node it runs under: the baseline, the attempt or the verification
            reviewer=_BackendReviewer(
                self.backend,
                lambda c: self.store.add_cost(run_id, self._cost_node, c),
                lambda: self._review_cap(run_id),
                self._min_call(),
            ),
        )
        self.store.set_run(run_id, reserve_usd=self._reserve())

        # 2. Baseline: a contract whose blocking checks all pass before any
        #    work does not capture the request. Flag it loudly.
        n_base = self.store.add_node(run_id, "verify", "Baseline check before work", after=n_plan)
        self._cost_node = n_base
        base = verifier.verify(contract, include_reviews=False)
        out.baseline = base
        self.store.set_node(n_base, "done", base.to_dict())
        if base.passed:
            msg = "every blocking check already passes before any change; the contract may not test the request"
            out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, n_base)

        # 3. Implement / verify / re-plan ------------------------------------
        guard = make_guard_hook(repo, contract.protected_paths)
        brief = self._brief(contract, None, design=ctx.design)
        prev = n_base
        report: Report | None = None
        last_failing: list[str] | None = None
        before = refine.untracked(repo)  # so refinement can tell which files this run added
        refined = False
        last_cost: float | None = None  # what the last attempt cost, to judge whether another one fits
        best: int | None = None  # the fewest blocking checks failing after any attempt (the stall guard)
        stalled = 0  # attempts in a row with no fewer failing checks than `best`
        for attempt in range(1, self.cfg.max_attempts + 1):
            why = self._attempt_gate(run_id, attempt, last_cost)
            if why:
                out.report = report
                return self._finish(out, self._money_stop(out, run_id, why, prev))
            out.attempts = attempt
            spent_before = self._spent(run_id)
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
            # the worker's cap leaves the reserve alone, so a turn that overshoots lands in the reserve or the buffer
            self._cost_node = n_imp
            res = self.backend.work(brief, repo, Hooks(stop=stop, guard=guard), self._spendable(run_id))
            self.store.add_cost(run_id, n_imp, res.cost_usd)
            self.store.set_node(
                n_imp,
                "failed" if res.error else "done",
                {"summary": res.summary, "error": res.error, "session": res.session_id, "stop_blocks": stop.state["blocks"]},
            )

            n_ver = self.store.add_node(run_id, "verify", "Independent verification", after=n_imp, attempt=attempt)
            report = self._verify(verifier, contract, n_ver)
            self.store.set_node(n_ver, "done" if report.passed else "failed", report.to_dict())
            last_cost = self._spent(run_id) - spent_before
            self.echo(f"attempt {attempt}:\n{report.summary()}")
            if not report.passed:
                self._fx["verify"] = {"changed": True, "how": "sent the work back at least once"}
            if report.passed:
                contract, report, n_ver, stop_status = self._gates(
                    out, run_id, repo, verifier, contract, report, n_ver, attempt, before
                )
                if stop_status:
                    out.report = report
                    return self._finish(out, stop_status)
            if report.passed:
                return self._done(out, run_id, repo, contract, report, n_ver)
            unpaid = self._unpaid(report)
            if unpaid:  # another attempt cannot fix a check nobody could pay to run
                out.report = report
                why = (
                    f"stopped after attempt {attempt}: the budget left could not pay for {len(unpaid)} review "
                    f"check(s) ({', '.join(unpaid)}), and every other check passed ({self._money_left(run_id)}). "
                    "Nothing was delivered; the change is still in the working tree. Raise --budget to go on."
                )
                return self._finish(out, self._money_stop(out, run_id, why, n_ver))
            if res.error and "budget" in res.error:
                out.report = report
                why = (
                    f"the worker ran out of budget during attempt {attempt}, with its checks still failing "
                    f"({self._money_left(run_id)}). Nothing was delivered; raise --budget to go on."
                )
                return self._finish(out, self._money_stop(out, run_id, why, n_ver))
            failing = sorted(f.id for f in report.failures)
            security_round = self._security_round_left(report)
            if (
                failing == last_failing
                and not security_round
                and self.cfg.refine
                and not refined
                and not self._over_budget(run_id)
            ):
                refined = True
                contract, report, n_ver = self._refine(
                    out, run_id, repo, verifier, contract, report, n_ver, attempt, refine.run_added(repo, before)
                )
                if report.passed:
                    contract, report, n_ver, stop_status = self._gates(
                        out, run_id, repo, verifier, contract, report, n_ver, attempt, before
                    )
                    if stop_status:
                        out.report = report
                        return self._finish(out, stop_status)
                if report.passed:
                    return self._done(out, run_id, repo, contract, report, n_ver)
                failing = sorted(f.id for f in report.failures)
            if self.cfg.stop_on_repeat and attempt < self.cfg.max_attempts and failing == last_failing and not security_round:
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
            if not security_round:  # the stall guard holds in every budget mode, `--no-budget` included
                if best is None or len(failing) < best:
                    best, stalled = len(failing), 0
                else:
                    stalled += 1
                if stalled >= STALL_ROUNDS and attempt < self.cfg.max_attempts:
                    msg = (
                        f"stopped early: {stalled} attempts in a row made no progress ({len(failing)} checks still "
                        f"failing: {', '.join(failing)}; the best attempt had {best}). Look at the checks before "
                        "paying for more attempts."
                    )
                    out.warnings.append(msg)
                    self.store.log(run_id, "warning", msg, n_ver)
                    self.echo(msg)
                    out.report = report
                    return self._finish(out, "stuck")
            last_failing = failing
            if attempt < self.cfg.max_attempts:
                # a failed attempt is evidence the change needed more thought: add the design stage once
                if not plan.has("design") and not self._over_budget(run_id) and not self._only_reviewer_failures(report):
                    n_ver = self._design_after_failure(out, run_id, n_ver, prompt, ctx, report, attempt)
                n_rep = self.store.add_node(run_id, "replan", "Re-plan from the failing checks", after=n_ver, attempt=attempt)
                brief = self._brief(contract, report, res.summary, design=ctx.design)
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

    def _verify(
        self, verifier: Verifier, contract: GoalContract, node: str, floor: bool = False, only: set[str] | None = None
    ) -> Report:
        """Run every check (or the `only` ones); what its review checks cost goes on `node`. `floor`: the
        security review asked for this run, so its review checks may spend the reserve and the buffer."""
        self._cost_node = node
        self._floor_checks = floor
        try:
            return verifier.verify(contract, only=only)
        finally:
            self._floor_checks = False

    def _asked(self, run_id: str, gate: str, approved: bool, node: str | None = None) -> None:
        """A gate asked the person; the scorecard counts these."""
        self.store.log(
            run_id, "ask", f"{gate}: {'approved' if approved else 'turned down'}", node, {"gate": gate, "approved": approved}
        )

    # -- the self-shaping loop (stages.py) -------------------------------------
    def _plan_loop(self, out: Outcome, run_id: str, after: str, sig: stages.Signals) -> str:
        """Pick the stages; record each choice and its reason on the plan graph."""
        n = self.store.add_node(run_id, "loop", "Pick the stages this request needs", after=after)
        mode = self.cfg.loop
        plan: stages.LoopPlan | None = None
        note = ""
        if mode == "full":
            plan = stages.full_plan(sig)
        elif mode == "auto" and hasattr(self.backend, "plan_loop"):
            try:
                answer, cost = self.backend.plan_loop(sig.render())
                self.store.add_cost(run_id, n, cost)
                plan = stages.from_model(answer, sig)
                if plan is not None:
                    plan.planner_cost = cost
                else:
                    note = "the model planner's answer was not usable; the rules planned this run"
            except Exception as exc:  # no model planner, or it failed: the rules plan
                note = f"model planner unavailable ({str(exc)[:120]}); the rules planned this run" if mode == "auto" else ""
        if plan is None:
            plan = stages.rules_plan(sig)
            if note and "fake planner" not in note:
                plan.planner_note = note
        size = self.council.size if self.council is not None else "off"
        plan, warns = stages.finish(
            plan,
            sig,
            {"explore": "auto", "research": self.cfg.research, "design": self.cfg.design, "security": self.cfg.security},
            size,
        )
        self._plan = out.loop = plan
        for w in warns:
            out.warnings.append(w)
            self.store.log(run_id, "warning", w, n)
            self.echo("warning: " + w)
        self.store.set_node(n, "done", plan.to_dict())
        self.store.log(run_id, "loop", plan.render(), n, plan.to_dict())
        self._plan_shown = plan.render()
        self.echo(self._plan_shown)
        return n

    def _escalate(self, run_id: str, after: str, what: str, reason: str, at: str) -> str:
        n = self.store.add_node(run_id, "loop", f"Add {what}: {reason}", after=after)
        self.store.set_node(n, "done", {"added": what, "reason": reason, "at": at})
        self.store.log(run_id, "loop", f"added {what} at {at}: {reason}", n)
        self.echo(f"loop: added {what} ({reason})")
        return n

    def _escalate_seat(self, run_id: str, after: str, lens: str, reason: str, at: str) -> str:
        """Evidence found mid-run adds a reviewer seat (and its gate) unless the council is off."""
        plan = self._plan
        if plan is None or self.council is None or self.council.size != "auto":
            return after
        added = []
        for gate, stage in (("plan", "plan_council"), ("change", "change_council")):
            if lens == "security" and gate == "change":
                continue  # the security stage already reviews every change
            if plan.add_seat(gate, lens):
                added.append(f"{lens} seat at the {gate} gate")
            plan.add(stage, f"added: {reason}", "escalation", at)
        return self._escalate(run_id, after, ", ".join(added), reason, at) if added else after

    def _seats(self, run_id: str, after: str, gate: str, contract: GoalContract, changed: int = 0) -> list[str]:
        """The council seats for a gate: what the planner chose, plus what the contract's risk shows."""
        plan = self._plan
        if self.council is None or plan is None or plan.kind != "change":
            return []
        stage = "plan_council" if gate == council_mod.PLAN else "change_council"
        if any(c.stage == stage and c.reason == stages.GIVEN_WHY for c in plan.skipped):
            return []  # a given contract is not reviewed again before work (stages.finish)
        if self.council.size != "auto":  # --council N: the risk-sized default picks N seats
            return council_mod.seats_for(self.council.size, contract, changed) if plan.has(stage) else []
        planned = list(plan.plan_seats if gate == council_mod.PLAN else plan.change_seats) if plan.has(stage) else []
        risk = council_mod.seats_for("auto", contract, changed)
        risk = risk if len(risk) > 1 else []  # one seat is the default for any change, not a risk signal
        extra = [r for r in risk if r not in planned]
        if extra:
            why = self._risk_reason(contract, changed)
            for r in extra:
                plan.add_seat("plan" if gate == council_mod.PLAN else "change", r)
            plan.add(stage, f"added: {why}", "escalation", f"the {gate} gate")
            self._escalate(run_id, after, f"{', '.join(extra)} seat(s) at the {gate} gate", why, f"the {gate} gate")
        return planned + extra

    @staticmethod
    def _risk_reason(contract: GoalContract, changed: int) -> str:
        if contract.services or contract.waivers or any(c.protects for c in contract.criteria):
            return "the contract changes services that others call"
        if changed > 5:
            return f"the change touches {changed} files"
        if contract.protected_paths:
            return "the contract protects existing code"
        return f"the contract has {len(contract.criteria)} checks"

    def _stage(self, out: Outcome, run_id: str, after: str, stage: str, prompt: str, ctx, extra: str = "", at: str = "") -> str:
        """Run the research or design stage (read-only) and hand its result to the contract and the worker."""
        budget, cap_info = self._stage_cap(run_id, stage)
        title = stages.STAGES[stage] + (f" ({at})" if at else "")
        n = self.store.add_node(run_id, stage, title, after=after)
        self.store.set_node(n, "running")
        if not hasattr(self.backend, "stage_agent"):
            self.store.set_node(n, "skipped", {"reason": "this backend has no stage agent"})
            return n
        if self._too_little(budget):  # a stage cut off before it answers spends money for nothing
            self._skip_for_money(out, run_id, n, stage, budget, cap_info)
            return n
        # with web search on, research on a change always looks for prior art, however the request is worded
        prior_art = stage == "research" and self.cfg.research_web and not (self._plan and self._plan.kind == "analysis")
        ask = "\n\n".join(
            p
            for p in (
                f"Request: {prompt}",
                ctx.research if stage == "design" else "",
                stages.PRIOR_ART_ASK if prior_art else "",
                extra,
                "Repo facts:\n" + ctx.render(),
            )
            if p
        )
        try:
            answer, cost, error = self.backend.stage_agent(
                stage, ask, ctx, budget, web=self.cfg.research_web and stage == "research"
            )
        except Exception as exc:  # a stage that cannot answer must not stop the run; the floor still holds
            answer, cost, error = {}, 0.0, str(exc)[:300]
        self.store.add_cost(run_id, n, cost)
        if error or not answer:
            msg = f"the {stage} stage gave no answer: {error or 'empty answer'}"
            out.warnings.append(msg)
            self.store.set_node(n, "failed", {"error": error or "empty answer", "budget": self._budget_used(cap_info, cost)})
            self.store.log(run_id, "warning", msg, n)
            self.echo("warning: " + msg)
            self._fx[stage] = {"changed": None, "how": f"failed: {error or 'empty answer'}", "failed": True}
            return n
        if stage == "research":
            open_q = [str(q) for q in answer.get("open_questions") or [] if str(q).strip()]
            reqs = [str(r) for r in answer.get("requirements") or [] if str(r).strip()]
            ctx.research = stages.render_research(answer)
            ctx.gaps = [*ctx.gaps, *open_q]
            out.answer = str(answer.get("answer", "")).strip()
            changed = bool(out.answer or reqs or open_q)
            how = (
                "answered the question"
                if out.answer
                else f"{len(reqs)} requirement(s) and {len(open_q)} open point(s) went into the contract"
            )
            art = [a for a in answer.get("prior_art") or [] if isinstance(a, dict) and a.get("name")]
            note = str(answer.get("prior_art_note", "")).strip()
            if art:
                changed = True
                how += f"; {len(art)} existing tool(s) found"
            elif prior_art and note:
                how += "; no existing tools found"
            elif prior_art:
                msg = (
                    "the research stage was asked to search the web for prior art (--research-web) but recorded "
                    "neither what it found nor why it found nothing"
                )
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg, n)
                self.echo("warning: " + msg)
                how += "; no prior-art search recorded"
        else:
            ctx.design = stages.render_design(answer)
            d = answer.get("decision")
            if isinstance(d, dict) and d.get("question"):
                ctx.gaps = [*ctx.gaps, f"{d['question']} (the design stage chose: {d.get('chosen')}; {d.get('why')})"]
                msg = f"design decision to check at the plan gate: {d['question']} Chosen: {d.get('chosen')}."
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg, n)
                self.echo(msg)
            changed = None  # what the contract and worker would have done without it is not measured yet
            how = "fed the contract and the worker" + (f" ({at})" if at else "")
        self._fx[stage] = {"changed": changed, "how": how}
        self.store.set_node(n, "done", {**answer, "budget": self._budget_used(cap_info, cost)})
        if not (stage == "research" and out.answer):  # an answer is shown once, when the run ends
            self.echo((ctx.research if stage == "research" else ctx.design) or f"{stage}: done")
        return n

    def _design_after_failure(self, out, run_id: str, after: str, prompt: str, ctx, report: Report, attempt: int) -> str:
        """Escalation: an attempt failed and the plan had no design stage; work one out before trying again."""
        plan = self._plan
        if (
            plan is None
            or self.cfg.design == "off"
            or not plan.add("design", f"attempt {attempt} failed", "escalation", f"attempt {attempt}")
        ):
            return after
        n = self._escalate(run_id, after, "the design stage", f"attempt {attempt} failed its checks", f"attempt {attempt}")
        failures = "Attempt {} failed these checks:\n{}".format(attempt, "\n".join(r.line() for r in report.failures))
        n = self._stage(out, run_id, n, "design", prompt, ctx, extra=failures, at=f"after attempt {attempt}")
        if ctx.design:
            self._design_attempt = attempt
        return n

    def _security_round_left(self, report: Report) -> bool:
        """Only the security review objects and it has rounds left: send the work back again.

        The same security finding twice in a row is not a broken check, so the stuck stop and
        check refinement leave it to `security_rounds`."""
        return (
            bool(report.failures)
            and all(f.id == "council-security" for f in report.failures)
            and self._security_blocks <= self.cfg.security_rounds
        )

    @staticmethod
    def _only_reviewer_failures(report: Report) -> bool:
        """Failures that only reviewers raised are fixed by the worker, not by a new design."""
        return bool(report.failures) and all(f.id.startswith("council-") for f in report.failures)

    def _answered(self, out: Outcome, run_id: str, after: str) -> Outcome:
        """An analysis run ends after research: an answer, no change."""
        if not out.answer:
            msg = "this request asks a question, and no answer came back" + (
                " (the research stage is off)" if self.cfg.research == "off" else ""
            )
            out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, after)
            return self._finish(out, "failed")
        n = self.store.add_node(run_id, "answer", "Answer the question", after=after)
        self.store.set_node(n, "done", {"answer": out.answer})
        self.echo(f"answer:\n{out.answer}")
        return self._finish(out, "answered")

    def _record_effects(self, out: Outcome) -> None:
        """Which stages changed this run's outcome. Recorded only; nothing learns from it yet."""
        plan = self._plan
        if plan is None or self.run_id is None:
            return
        effects = []
        costs: dict[str, float] = {}
        for node in self.store.nodes(out.run_id):
            key = None if node.kind in ("council", "relevance") else node.kind
            if node.kind == "council":
                key = "plan_council" if "plan" in node.title else "change_council"
            if key:
                costs[key] = costs.get(key, 0.0) + (node.cost_usd or 0.0)
        for stage in stages.ORDER:
            if stage in ("contract", "work"):
                continue
            ran = stage in costs or stage in self._fx
            if not plan.has(stage) and not ran:
                continue
            fx = self._fx.get(stage)
            if fx is None:
                fx = {"changed": None, "how": "did not run" if not ran else "no effect recorded"}
                if stage == "verify" and ran:
                    fx = self._verify_effect(out.run_id)
            ran = fx.get("ran", ran)
            effects.append(
                stages.Effect(stage, ran, round(costs.get(stage, 0.0), 6), fx["changed"], fx["how"], bool(fx.get("failed")))
            )
        out.effects = effects
        n = self.store.add_node(out.run_id, "loop", "Record which stages changed the outcome")
        self.store.set_node(n, "done", {"effects": [e.__dict__ for e in effects], "status": out.status})
        if effects:
            self.echo("stage effects:\n" + "\n".join("  " + e.line() for e in effects))

    def _verify_effect(self, run_id: str) -> dict:
        """Verification changed the outcome when it sent the worker back, mid-attempt or between attempts."""
        sent_back = sum(1 for e in self.store.events(run_id) if e["kind"] == "stop-check" and "sent back" in e["message"])
        failed = sum(
            1
            for n in self.store.nodes(run_id)
            if n.kind == "verify" and n.status == "failed" and n.title == "Independent verification"
        )
        if sent_back or failed:
            return {"changed": True, "how": f"sent the worker back {sent_back + failed} time(s) on failing checks"}
        return {"changed": False, "how": "every check passed the first time"}

    # -- review gates once every check passes ------------------------------------
    def _gates(self, out, run_id, repo, verifier, contract, report, n_ver, attempt, before):
        """The change council (when the plan has one), then the security stage (the floor)."""
        changed = council_mod.changed_files(repo, refine.run_added(repo, before))
        lenses = self._seats(run_id, n_ver, council_mod.CHANGE, contract, changed)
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

    def _ticket(self, run_id: str, after: str, repo: Path, ticket: Ticket, graph) -> tuple[str, discover.Discovery]:
        """Record the ticket and what discovery found in the repo (no model, no cost)."""
        n_t = self.store.add_node(run_id, "ticket", f"Read ticket {ticket.key}", after=after)
        self.store.set_node(n_t, "done", ticket.to_dict())
        n_d = self.store.add_node(run_id, "discover", "Find the code, docs and history the ticket touches", after=n_t)
        found = discover.discover(repo, ticket, graph)
        self.store.set_node(n_d, "done", found.to_dict())
        self.echo(f"discovery: {len(found.items)} items for {', '.join(found.terms) or 'no terms'}")
        return n_d, found

    def _ticket_context(self, run_id: str, after: str, repo: Path, ticket: Ticket, found, ctx, explore_on: bool) -> str:
        """The discovery agent when the plan has it, then relevance; hand both to derivation."""
        request = ticket.as_prompt("")
        n_d = after
        if explore_on:
            before = len(found.items)
            n_d = self._explore(run_id, n_d, repo, request, found)
            if self._explore_error:
                self._fx["explore"] = {"changed": False, "how": f"failed: {self._explore_error}", "failed": True}
            else:
                self._fx["explore"] = {
                    "changed": len(found.items) > before,
                    "how": f"{len(found.items) - before} item(s) added to what the repo search found",
                }
        if self.cfg.relevance and found.items:
            n_d = self._relevance(run_id, n_d, request, found)
        ctx.discovery = found.render()
        ctx.gaps = list(dict.fromkeys([*found.gaps, *ctx.gaps]))
        return n_d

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
        self._explore_error = ""
        if not sources.outside_repo():
            return after  # nothing beyond the repo itself, which the worker reads anyway
        n = self.store.add_node(run_id, "explore", "Explore connected tools, local tools and workspace repos", after=after)
        self.store.set_node(n, "running")
        res = explore.ExploreResult(sources=sources)
        budget, cap_info = self._stage_cap(run_id, "explore")
        if self._too_little(budget):
            self._skip_for_money(self._out, run_id, n, "explore", budget, cap_info)
            return n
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
        failed = bool(res.error) and not res.items
        self.store.set_node(
            n, "failed" if failed else "done", {**res.to_dict(), "budget": self._budget_used(cap_info, res.cost_usd)}
        )
        self._explore_error = res.error if failed else ""
        if failed:  # optional, so the run goes on; but say so, or "0 items" reads like "nothing to find"
            msg = f"the explore stage failed, so the run goes on without it: {res.error}"
            if self._out is not None:
                self._out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, n)
            self.echo("warning: " + msg)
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
        if self._design_attempt:
            self._fx["design"] = {
                "changed": True,
                "how": f"added after attempt {self._design_attempt} failed; a later attempt passed",
            }
        if self.cfg.deliver:
            n_del = self.store.add_node(
                run_id,
                "deliver",
                "Commit on a branch" + (" and open a draft PR" if self.cfg.open_pr else ""),
                after=after,
            )
            body = self._pr_body(contract, report, run_id, loop=self._plan, notes=out.security_notes)
            d = deliver(repo, run_id, self._title(contract), body, open_pr=self.cfg.open_pr)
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
            except (ContractError, RuntimeError) as exc:
                self.store.set_node(n2, "failed", {"error": str(exc)})
                out.warnings.append(str(exc))
                return contract, callers, n2, "failed"
            out.warnings += self._add_auto_checks(contract, repo, graph is not None)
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
