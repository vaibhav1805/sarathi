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
from typing import Any

from . import backends, checklint, discover, impact, lessons, refine, retro, scorecard, stages
from . import council as council_mod
from .backends import Backend, Hooks

# The budget's constants live in budget.py; they stay importable from here.
from .budget import DEFAULT_BUDGET_USD, EPS, MIN_CALL_USD, RESERVE_SHARE, STALL_ROUNDS, BudgetSteps  # noqa: F401
from .config import lag_text, workspace_lag
from .context import gather
from .contract import AUTO_KINDS, ContractError, Criterion, GoalContract
from .contractsteps import ContractSteps
from .delivery import Delivery, deliver
from .gatesteps import GateSteps
from .gathersteps import GatherSteps
from .hooks import make_guard_hook, make_stop_hook
from .loopsteps import LoopSteps
from .runtext import RunText
from .store import Store
from .ticket import Ticket
from .verifier import Report, Verifier

_PERSON = re.compile(
    r"needs?[ -](?:a )?(?:person|human|maintainer)|needs-human"
    r"|\bprotected\b[^.\n]{0,120}\b(?:can(?:no|')t|cannot|not allowed|may not|refused)\b"
    r"|\b(?:can(?:no|')t|cannot|not allowed to|may not)\b[^.\n]{0,80}\bprotected\b",
    re.I,
)


def person_ask(summary: str) -> str:
    """The worker's sentences that say the work needs a person (protected code it may not change, say), or ''."""
    text = " ".join(str(summary or "").split())
    said = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if _PERSON.search(s)]
    out = " ".join(said)
    return out if len(out) <= 300 else out[:299] + "…"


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
    # How far one call's last turn can go past its cap; kept back from the pool. None = what the backend says.
    call_overshoot_usd: float | None = None
    scanners: bool = True  # run bandit, gitleaks, semgrep on the change when already installed
    # Learning mode, pass 1: after the run, free rule-based detectors read its record and queue what went
    # wrong in $SARATHI_HOME/learning (retro.py). No model call; it never changes the outcome of the run.
    retro: bool = True
    lessons: bool = True  # learning mode: accepted lessons from earlier runs in this repo reach the contract and worker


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


class Commander(BudgetSteps, LoopSteps, GateSteps, GatherSteps, ContractSteps, RunText):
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
        self._requirements: list[str] = []  # what research said a finished version must do
        self._research_text = ""
        self._security_blocks = 0
        self._plan_shown = ""
        self._design_attempt = 0
        self._explore_error = ""  # why the last explore stage failed, if it did
        self._out: Outcome | None = None  # the run in progress, for helpers that add warnings
        self._cost_node: str | None = None  # the node that pays for review checks (baseline, implement or verify)
        self._stop_reason = ""  # why the run stopped, when it was money
        self._person_ask = ""  # the worker's own words when it said the work needs a person
        self._floor_checks = False  # review checks run for the security review, so they may use the reserve and buffer

    def _log_changed_files(self, run_id: str, node: str, repo: Path, seen: set[str]) -> set[str]:
        """Put each file the worker changed in this attempt on the run's log, once, for the audit."""
        from .delivery import changed_files

        try:
            now = set(changed_files(repo))
        except OSError:
            return seen
        for path in sorted(now - seen):
            self.store.log(run_id, "file", f"file changed: {path}", node)
        return seen | now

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
        over = out.cost_usd - self._cap - self._buffer() if self._cap is not None else 0.0
        if over > EPS:
            msg = (
                f"spent ${out.cost_usd:.2f}, ${over:.2f} over the ${self._cap:.2f} cap"
                + (f" and its ${self._buffer():.2f} buffer" if self._buffer() else "")
                + ": a model call's last turn went past what was left"
            )
            out.warnings.append(msg)
            self.store.log(out.run_id, "warning", msg, data={"over_cap_usd": round(over, 6)})
            self.echo("warning: " + msg)
        reason = ""
        if status == "over_budget":
            reason = self._stop_reason or f"the run's cost cap of ${self._cap or 0.0:.2f} was reached"
        elif status not in ("done", "answered") and self._person_ask:
            # The worker said why it could not finish; that beats the generic "the same checks failed" text.
            reason = f"the worker says this needs a person: {self._person_ask}"
            out.warnings.append(reason)
        self.store.set_run(
            out.run_id,
            status=status,
            budget_usd=self._cap,
            buffer_usd=self._buffer(),
            reserve_usd=self._reserve(),
            stop_reason=reason or None,
        )
        self.store.log(out.run_id, "run", f"finished: {status}" + (f": {reason}" if reason else ""))
        self._retro(out.run_id)
        try:
            out.scorecard, out.scorecard_path = scorecard.write(self.store, out.run_id)
        except OSError as exc:  # the scorecard is still on the run in the store
            self.echo(f"warning: scorecard.json was not written: {exc}")
        self.echo(f"run {out.run_id}: {status} (cost ${out.cost_usd:.4f})" + (f": {reason}" if reason else ""))
        return out

    def _retro(self, run_id: str) -> None:
        """Learning mode, pass 1 (retro.py): what the record of this run shows went wrong. Never fails the run."""
        if not self.cfg.retro:
            return
        try:
            result = retro.run_retro(self.store, run_id)
        except Exception as exc:  # noqa: BLE001 - the retro is a reading of the run, not part of it
            self.echo(f"warning: the retro did not run: {type(exc).__name__}: {str(exc)[:200]}")
            return
        found = len(result["findings"])
        if found:
            kinds = ", ".join(sorted(result["by_detector"]))
            self.echo(f"retro: {found} incident(s) in the record of this run ({kinds}); see `sarathi retro {run_id}`")

    def _lessons(self, run_id: str, repo: Path, ctx) -> None:
        """Learning mode, the project loop: the lessons the person accepted for this repo go into the
        context as quoted notes. Proposed ones are only mentioned. Never fails the run."""
        if not self.cfg.lessons:
            return
        try:
            use, wait = lessons.used(repo), lessons.waiting(repo)
        except (OSError, ValueError) as exc:
            self.echo(f"warning: the lessons file could not be read: {exc}")
            return
        if use:
            ctx.lessons = lessons.render_for_prompt(use)
            self.store.log(run_id, "lessons", f"{len(use)} accepted lesson(s) from earlier runs in this repo used", None,
                           {"ids": [i["id"] for i in use]})  # fmt: skip
            self.echo(f"using {len(use)} accepted lesson(s) for this repo (`sarathi lessons`)")
        if wait:
            self.echo(f"{len(wait)} proposed lesson(s) for this repo wait for you: `sarathi lessons` (not used until accepted)")

    def _state_inside(self, repo: Path) -> bool:
        if self.store.path == ":memory:":
            return False
        return Path(self.store.path).resolve().is_relative_to(repo)

    # -- main ---------------------------------------------------------------
    def _flags(self, given: dict | None) -> dict[str, Any]:
        """The settings that change what a run does, as it starts: the retro checks each one had its effect."""
        c = self.cfg
        return {
            "research_web": bool(c.research_web),
            "research": c.research,
            "design": c.design,
            "security": c.security,
            "loop": c.loop,
            "explore": bool(c.explore),
            "deliver": bool(c.deliver),
            "open_pr": bool(c.open_pr),
            "lessons": bool(c.lessons),
            "contract_given": given is not None,
            "budget_usd": c.budget_usd,
        }

    def run(
        self,
        prompt: str,
        repo: str | Path,
        contract: dict | None = None,
        ticket: Ticket | None = None,
        resumes: str | None = None,
    ) -> Outcome:
        """Run one request (see `_run`). A run that is interrupted (Ctrl-C, SIGTERM, a crash) is not left
        showing "running": it is marked stopped or failed, with what is known of the spend in progress.

        `resumes` names the run this one continues (its contract is the one that run saved when a usage limit
        stopped it): the new run records it, so `sarathi show` adds up the whole build."""
        self.run_id = None
        try:
            return self._run(prompt, repo, contract, ticket, resumes)
        except backends.UsageLimitError as exc:
            if self.run_id is None or self.store.run(self.run_id)["status"] != "running":
                raise
            return self._limit_stop(self.run_id, exc)
        except BaseException as exc:
            if self.run_id is not None and self.store.run(self.run_id)["status"] == "running":
                self._interrupted(self.run_id, exc)
                if not isinstance(exc, (KeyboardInterrupt, SystemExit)):  # a person stopping a run is no defect
                    self._retro(self.run_id)  # a crash is what the retro most needs to see
            raise

    def _limit_stop(self, run_id: str, exc: backends.UsageLimitError) -> Outcome:
        """A usage or rate limit: stop the run cleanly, not as a crash. The spend so far is kept, the stage
        that was running is marked stopped, and the approved contract is saved where a rerun can use it."""
        backends.clear_inflight()
        running = [n for n in self.store.nodes(run_id) if n.status == "running"]
        if exc.cost_usd:
            self.store.add_cost(run_id, running[-1].id if running else None, exc.cost_usd)
        reason = f"a usage or rate limit was reached ({str(exc)[:160]})"
        contract_json = self.store.run(run_id)["contract_json"]
        if contract_json:
            try:
                d = scorecard.run_dir(self.store, run_id)
                d.mkdir(parents=True, exist_ok=True)
                (d / "contract.json").write_text(contract_json)
                reason += (
                    f". Work so far is left in the repo, uncommitted. Once the limit resets, run again with the"
                    f" approved contract: --contract {d / 'contract.json'} (the new run is recorded as continuing"
                    " this one)"
                )
            except OSError:
                reason += ". Once the limit resets, run again"
        else:
            reason += ". Once the limit resets, run again"
        self.store.stop_run(run_id, "stopped", reason)
        self.store.set_run(run_id, stop_reason=reason, budget_usd=self._cap)
        out = Outcome(run_id=run_id, status="stopped", cost_usd=self._spent(run_id), warnings=[reason])
        try:
            out.scorecard, out.scorecard_path = scorecard.write(self.store, run_id)
        except OSError as e:
            self.echo(f"warning: scorecard.json was not written: {e}")
        self.echo(f"run {run_id}: stopped: {reason}")
        return out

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

    def _run(
        self,
        prompt: str,
        repo: str | Path,
        contract: dict | None = None,
        ticket: Ticket | None = None,
        resumes: str | None = None,
    ) -> Outcome:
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
        self._person_ask = ""
        self._floor_checks = False
        self.store.set_run(run_id, buffer_usd=self._buffer())
        self._fx = {}
        self._requirements, self._research_text = [], ""
        self._security_blocks = 0
        self._plan_shown = ""
        self.store.log(run_id, "run", "started", data={"prompt": prompt, "flags": self._flags(given)})
        if resumes:
            try:
                self.store.run(resumes)
            except KeyError:
                msg = f"run {resumes} is not in this state file, so this run is not linked to it"
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg)
                self.echo("warning: " + msg)
            else:
                self.store.set_run(run_id, resumed_from=resumes)
                self.store.log(run_id, "run", f"resumes run {resumes}", data={"resumed_from": resumes})
                self.echo(f"run {run_id} continues run {resumes}")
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
        self._lessons(run_id, repo, ctx)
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
            out.warnings += self._add_auto_checks(contract, repo, graph is not None)
        except (ContractError, RuntimeError) as exc:
            self.store.set_node(n_con, "failed", {"error": str(exc)})
            out.warnings.append(str(exc))
            return self._finish(out, "failed")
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
        seen_files: set[str] = set()  # files already on the audit log as changed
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
            # the worker's cap leaves the reserve and one turn's overshoot alone (budget._margin), so a run ends inside its cap
            self._cost_node = n_imp
            res = self.backend.work(brief, repo, Hooks(stop=stop, guard=guard), self._spendable(run_id))
            self.store.add_cost(run_id, n_imp, res.cost_usd)
            self._person_ask = person_ask(res.summary) or self._person_ask
            seen_files = self._log_changed_files(run_id, n_imp, Path(repo), seen_files)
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
