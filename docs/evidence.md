# Evidence

What Sarathi has done on real repos so far, including what failed. All runs are
from December 2026, on v0.2 or the commits just before it.

**On this page:** [Summary](#summary) · [textkit with a real model](#textkit-with-a-real-model) · [robot-shop, scripted](#robot-shop-scripted) · [robot-shop with a real model](#robot-shop-with-a-real-model) · [CI](#ci) · [Not shown yet](#not-shown-yet)

## Summary

| Run | Model | Result | Cost |
| --- | --- | --- | --- |
| textkit accent bug | Real, through a gateway | Passed on the first attempt | $0.27 |
| robot-shop route rename | Scripted | Narrow contract sent back; worker sent back until all callers changed | none |
| robot-shop route rename | Real, through a gateway | Failed three times on Sarathi's own mistakes, each fixed; **the fourth run passed on attempt 1** | $2.15 over 4 runs |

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

**Third try: stuck after 2 attempts ($0.62).**

- The contract cost $0.21. It used plain text matches everywhere, so the prompt
  change worked, and it checked all 3 callers.
- 9 of 10 checks passed on both attempts, and the stuck stop ended the run
  after the second one, as designed.
- The failing check searched the whole repo for the old route. It found
  Sarathi's **own state file**, which the demo kept inside robot-shop and which
  stores the contract text, old route included. The worker's edit was right.

**What changed because of it:**

- The demo keeps its state file outside the repo, and Sarathi warns when a
  state file sits inside the repo it is changing.
- **Check refinement**: when the same checks fail twice while the work looks
  right, a separate reviewer can propose a narrower check. Sarathi applies it
  on its own only when it leaves out files the run itself added; anything else
  needs your yes. It would not have fixed this run, because the state file was
  not added by the run, so it would have asked you first.

**Fourth try: passed on attempt 1 ($0.50).** Actions run 48955965363 (Real
model demo #5), at commit `36d5902`. That was before ticket input, the review
council and the discovery agent existed, so none of them ran.

- The first contract draft had no blocking check for web or load-gen, so
  Sarathi sent it back. The second draft had **12 checks** covering all 3
  callers, including that nginx still routes `/api/payment/` to payment: 10
  blocking checks from the model, 1 advisory (`compose-valid`), and Sarathi's
  own `impact-scope`. The contract cost $0.34 in all.
- The baseline passed 6 of 12 before any work, as it should.
- The worker renamed the route, updated the web frontend and both load-gen
  calls, and added an AST-based route test. **All 12 checks passed on the first
  attempt.** Work cost $0.16.
- Sarathi committed the change on a `sarathi/<run>` branch. Refinement was not
  needed.

<p align="center">
  <img src="images/robot-shop-pass.svg" alt="The robot-shop run that passed: 12 of 12 checks on attempt 1, $0.50 in all. Context, then callers of payment (web, load, load-gen). The first contract draft had no check for web or load-gen and was sent back. The second draft had 12 checks covering all 3 callers ($0.34 for both drafts). The baseline passed 6 of 12 before any work, as expected. Attempt 1 edited payment, web and load-gen and added a route test ($0.16), verification passed 12 of 12, and the change was committed on a sarathi branch." width="300">
</p>

Total spent on real robot-shop runs: **$2.15** over 4 runs ($1.03 for the first
two, $0.62 for the third, $0.50 for the one that passed).

## CI

Every push runs ruff and about 260 tests on Python 3.10 to 3.13, the textkit
demo on both paths (send-back and replan), the scripted robot-shop demo from a
prompt and from a ticket (with scripted review council), and `sarathi discover`. Tests
never call a model. Real-model runs are a manual workflow that only maintainers
can start.

## Not shown yet

- More than one task on a multi-service repo. So far it is one rename on
  robot-shop.
- Runs on large repos, or on non-Python worker tasks.
- A real-model run with ticket input, the discovery agent or the review
  council. So far these run only with scripted models in tests and CI.
- Learned habits: not built yet (see [design](design.md#next)).

**Next:** [Model access](model-access.md)
