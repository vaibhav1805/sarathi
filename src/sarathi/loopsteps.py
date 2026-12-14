"""The self-shaping loop: pick the stages, run research and design, record which stages changed the outcome.

Split out of commander.py (issue #42); Commander mixes it in.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import council as council_mod
from . import stages
from .contract import GoalContract
from .verifier import Report

if TYPE_CHECKING:
    from .commander import Outcome


class LoopSteps:
    """The self-shaping loop: pick the stages, run research and design, record which stages changed the outcome.

    A mixin of Commander: it uses the commander's store, config, backend and echo."""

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
        # the flags whose effect the retro checks afterwards (the flag_ignored detector in retro.py)
        self.store.set_node(n, "done", {**plan.to_dict(), "flags": {"research_web": bool(self.cfg.research_web)}})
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
            cost += self._experts(out, run_id, n, prompt, ctx, answer, cap_info, cost)
            open_q = [str(q) for q in answer.get("open_questions") or [] if str(q).strip()]
            reqs = [str(r) for r in answer.get("requirements") or [] if str(r).strip()]
            ctx.research = stages.render_research(answer)
            self._requirements = reqs  # the product reviewer judges the finished change against these
            self._research_text = ctx.research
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

    def _experts(self, out, run_id: str, node: str, prompt: str, ctx, answer: dict, cap_info: dict, spent: float) -> float:
        """The research council: one expert per angle the research stage named. Their requirements and open
        points are merged into `answer`. Returns what the experts cost, which stays inside the stage's cap."""
        if self._plan is not None and self._plan.kind == "analysis":
            return 0.0
        angles = [a for a in answer.get("angles") or [] if isinstance(a, dict) and str(a.get("angle", "")).strip()]
        angles = angles[: stages.MAX_ANGLES]
        if not angles:
            return 0.0
        names = ", ".join(str(a["angle"]).strip() for a in angles)
        self.store.log(run_id, "research", f"research angles: {names}", node)
        self.echo(f"research angles: {names}")
        cap = cap_info.get("cap") if isinstance(cap_info, dict) else None
        total, experts, found_all = 0.0, [], []
        for i, a in enumerate(angles):
            angle, expert = str(a["angle"]).strip(), str(a.get("expert") or "an expert").strip()
            left = None if cap is None else min(float(cap) - spent - total, self._spendable(run_id))
            share = None if left is None else left / (len(angles) - i)
            if self._too_little(share):
                msg = f"research expert on {angle} was not asked: too little of the research budget is left"
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg, node)
                continue
            ask = stages.EXPERT_ASK.format(angle=angle, expert=expert, question=str(a.get("question") or "").strip())
            ask += f"\n\nRequest: {prompt}\n\nRepo facts:\n" + ctx.render()
            try:
                found, cost, error = self.backend.stage_agent("research", ask, ctx, share, web=self.cfg.research_web)
            except Exception as exc:  # one expert that cannot answer must not stop the others
                found, cost, error = {}, 0.0, str(exc)[:300]
            total += cost
            self.store.add_cost(run_id, node, cost)
            if error or not found:
                msg = f"research expert on {angle} gave no answer: {error or 'empty answer'}"
                out.warnings.append(msg)
                self.store.log(run_id, "warning", msg, node)
                continue
            summary = " ".join(str(found.get("summary", "")).split())[:300]
            experts.append({"angle": angle, "expert": expert, "summary": summary})
            found_all.append(found)
            self.store.log(run_id, "research", f"expert on {angle} ({expert}): {summary}", node, found)
        answer["experts"] = experts
        self._merge_experts(out, run_id, node, answer, found_all)
        return 0.0  # each expert's cost is already on the node

    def _merge_experts(self, out, run_id: str, node: str, answer: dict, found_all: list[dict]) -> None:
        """Fold the experts' points into the lead answer: repeats dropped, each list capped with every expert
        keeping a share. What is left out stays on the research node, not in the contract or the plan gate."""
        caps = {
            "requirements": stages.MAX_REQUIREMENTS,
            "open_questions": stages.MAX_OPEN_POINTS,
            "evidence": stages.MAX_EVIDENCE,
        }
        left = {}
        for key, cap in caps.items():
            sources = [list(answer.get(key) or []), *[list(f.get(key) or []) for f in found_all]]
            answer[key], left[key] = stages.merge_points(sources, cap)
            if left[key]:
                answer["more_" + key] = left[key]
        if left["requirements"] or left["open_questions"]:
            msg = (
                f"the research council named {len(answer['requirements']) + len(left['requirements'])} requirement(s) and "
                f"{len(answer['open_questions']) + len(left['open_questions'])} open point(s); "
                f"{len(left['requirements'])} and {len(left['open_questions'])} were left out of the contract "
                "(kept in the research record)"
            )
            out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, node)
            self.echo("warning: " + msg)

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
