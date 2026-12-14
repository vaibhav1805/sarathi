"""The run's budget (issue #38), split out of commander.py (issue #42).

One pool every stage spends from, a reserve kept for one security review round (delivery is git only and needs none),
and the gates that stop a run before a call it cannot pay for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import backends
from .verifier import Report

# With no budget flag a run gets DEFAULT_BUDGET_USD; `--no-budget` (budget_usd=None) has no cap.
DEFAULT_BUDGET_USD = 200.0
RESERVE_SHARE = 0.05  # the reserve, unless --security-budget sets one round's cap: $10 of the default $200
STALL_ROUNDS = 2  # attempts in a row that fail no fewer checks than the best one so far before the run stops
MIN_CALL_USD = 0.10  # no model call starts with a cap below this; a review cut off mid-answer is worth nothing (#40)
# A model call checks its cap after each turn, so its last turn can end past it (the Mac's Dec 14 gitsplit run
# spent $20.168 against a $20 cap with no buffer). The pool keeps back one turn's worth, the backend's
# `overshoot_usd`, at most this share of the cap, so a call given all that is left still ends inside the cap.
OVERSHOOT_SHARE = 0.05
EPS = 1e-9

if TYPE_CHECKING:
    from .commander import Outcome


class BudgetSteps:
    """The run's budget: one pool, a reserve for floor work, and the gates that stop a run that can't pay.

    A mixin of Commander: it uses the commander's store, config, backend and echo."""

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

    def _margin(self) -> float:
        """Kept back from every call's cap for the turn that can end past it (see OVERSHOOT_SHARE)."""
        if self._cap is None:
            return 0.0
        per_call = self.cfg.call_overshoot_usd
        if per_call is None:
            per_call = float(getattr(self.backend, "overshoot_usd", 0.0) or 0.0)
        return max(0.0, min(per_call, OVERSHOOT_SHARE * self._cap))

    def _spendable(self, run_id: str) -> float | None:
        """What new or optional work may spend: the cap, less the reserve and the overshoot margin, less what is spent."""
        if self._cap is None:
            return None
        return max(0.0, self._cap - self._reserve() - self._margin() - self._spent(run_id))

    def _owed(self, run_id: str) -> float | None:
        """What floor work already owed may spend: the cap plus the buffer, less the overshoot margin and what is spent."""
        if self._cap is None:
            return None
        return max(0.0, self._cap + self._buffer() - self._margin() - self._spent(run_id))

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
