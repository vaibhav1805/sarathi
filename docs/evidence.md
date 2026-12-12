# Evidence

What Sarathi has done on real repos so far, including what failed. All runs are
from December 2026, on v0.2 or the commits just before it.

**On this page:** [Summary](#summary) · [textkit with a real model](#textkit-with-a-real-model) · [robot-shop, scripted](#robot-shop-scripted) · [robot-shop with a real model](#robot-shop-with-a-real-model) · [CI](#ci) · [Not shown yet](#not-shown-yet)

## Summary

| Run | Model | Result | Cost |
| --- | --- | --- | --- |
| textkit accent bug | Real, through a gateway | Passed on the first attempt | $0.27 |
| robot-shop route rename | Scripted | Narrow contract sent back; worker sent back until all callers changed | none |
| robot-shop route rename | Real | Contract covered all 3 callers; run failed on a broken check | $1.03 |

Costs are Sarathi's own estimates from the SDK. A gateway's bill can differ.

## textkit with a real model

`examples/sample-repo`: a slugify function that drops accented letters. Run
through the manual "Real model demo" workflow, with a Claude model behind an
Anthropic-compatible gateway (OpenRouter), capped at $3.

- The model-written contract had **5 blocking checks**: accented cases, input in
  decomposed (NFD) form, a new regression test, and the full suite.
- The baseline failed before work, as it should.
- **Attempt 1 passed.** The Stop hook never had to send the worker back.
- Cost: **$0.27**.

One finding from this run: the model wrote protected paths as pytest node ids,
which v0.1 couldn't match, so nothing was protected. v0.2 added function-level
protection (`path::name`) to close that gap.

## robot-shop, scripted

`examples/robot_shop_demo.py`, scripted model: rename payment's `/pay/<id>` route
to `/checkout/<id>` in [robot-shop](https://github.com/instana/robot-shop) at a
pinned commit.

- The first contract covers only payment. Sarathi sends it back, because web,
  load and load-gen call payment and have no check.
- The wider contract is accepted. Attempt 1 is sent back on
  `web-calls-checkout` and `load-gen-calls-checkout` until those call sites
  change (`web/static/js/controller.js`, `load-gen/robot-shop.py`).

CI runs this on every push.

## robot-shop with a real model

The same task with a real model.

**First try: stopped at the contract ($0.23).** The model put its evidence
inside a waiver's caller name, so the contract didn't validate. Fix: a
malformed contract now gets one more try, and evidence is moved out of the edge.

**Second try: failed after 3 attempts ($0.80).**

- The contract cost $0.19. It had 10 checks, and it checked **all 3 callers**
  crossdep found (web at 1 hop; load and load-gen at 2 hops) instead of waiving
  any. It wrote its own route test, since robot-shop has none.
- The worker changed payment, web and load-gen. **9 of 10 checks passed on every
  attempt.**
- The one failing check, `web-caller-updated`, was a `grep -E` pattern with
  `$scope` in the middle. In that pattern `$` means end of line, so the check
  could never pass. The worker's edit was right; a plain text match on the same
  line passes.

<p align="center">
  <img src="images/robot-shop-run.svg" alt="Plan graph of the failed robot-shop run: three implement and verify rounds, each passing 9 of 10 checks with web-caller-updated failing, and a note that the check's regex could never match." width="420">
</p>

**What changed because of it:**

- **Check lint**: patterns that can never match are sent back before any work,
  and a saved contract with one is refused.
- **Stuck stop**: the same checks failing on two attempts in a row stops the
  run. This run would have stopped after two attempts.
- The contract prompt now asks for plain text matches for literal code.

**A real run after these fixes has not happened yet.** Total spent on
robot-shop so far: $1.03.

## CI

Every push runs ruff, about 95 tests, the textkit demo on both paths (send-back
and replan) and the scripted robot-shop demo, on Python 3.10 to 3.13. Tests
never call a model. Real-model runs are a manual workflow that only maintainers
can start.

## Not shown yet

- A completed real-model run on a multi-service repo.
- Runs on large repos, or on non-Python worker tasks.
- Learned habits and review councils (see [design](design.md#next)).

**Next:** [Model access](model-access.md)
