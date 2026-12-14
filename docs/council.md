# Review council

The council is a set of independent reviewers that look at a run at two
**gates**: at the plan, before any code changes, and at the change, after every
check passes and before anything is delivered. Each reviewer sits in one
**seat**: a fresh, read-only model session with one lens. It did not write the
contract or the code.

The council is on by default (`--council auto`) and has tests with scripted
reviewers only. No real-model run has used it yet, so its cost and usefulness
on real repos are not measured.

## Gates

| Gate | When | What a reviewer sees |
| --- | --- | --- |
| Plan | After the contract is derived and checked against crossdep's callers, before you approve it | The request, the contract, the callers crossdep found, the repo (read-only) |
| Change | After every deterministic check passes, before the commit or draft PR | The same, plus the diff, the files the run added and the verification report |

## Lenses

| Lens | Plan gate asks | Change gate asks |
| --- | --- | --- |
| `scope` (correctness and scope) | Do the checks prove the request, and only the request? | Does the change do what was asked and nothing else? |
| `tests` (tests and safety) | Could a wrong change still pass these checks? | Were tests weakened, a check gamed, or unsafe code added? |
| `impact` (cross-service impact) | Which dependents does no check cover, including ones the graph misses? | Does the change break anything outside the files it touched? |
| `security` | Does the contract miss a security property the request needs (who may call it, input validation, limits, secrets, personal data, logging)? | Not a council seat: the [security review](loop.md#security-review) runs as its own stage on every code change and asks whether the change is unsafe |
| `product` (the `product-reviewer` agent) | Not a plan-gate seat | Does the finished change meet each requirement research listed? |

## Who sits

With `--council auto` (the default), the [loop planner](loop.md) picks the
seats from the request, before any paid step. The model planner (`--loop auto`)
chooses from the same four lenses; the rules planner picks them like this:

- `impact` at both gates when the services the request touches have callers,
  or when discovery finds callers later in the run;
- `scope` at both gates for a business request or a designed change, and at the
  plan gate for a ticket;
- `security` at the plan gate when the request mentions sensitive things (auth,
  tokens, payments, uploads, SQL and the like);
- `scope` alone at the plan gate when nothing else applies;
- `product` at the change gate when research listed requirements (unless
  `--council off`).

A trivial change (a typo, a comment, a version bump, with no callers) gets no
plan gate. A local change (no callers, not a business request, no design) gets
no change gate.

## Risk sizing

Once the contract exists, and again once the change exists, its risk can add
seats the planner did not pick:

| The contract or change | Seats risk sizing asks for |
| --- | --- |
| Changes services that others call (names services, waives a caller, or has a caller check) | `scope`, `tests`, `impact` |
| Protects existing code, has four or more checks, or touches more than five files | `scope`, `tests` |
| Anything smaller | none added |

Seats already picked stay, and risk can add a gate the planner skipped.
Each addition is printed and recorded with its reason. So a gate seats 0 to 4
reviewers: the plan gate up to four (`scope`, `tests`, `impact`, `security`),
the change gate up to four (`scope`, `tests`, `impact`, `product`).

`--council 1|2|3` instead seats a fixed number at both gates, taken in order
from `scope`, `tests`, `impact`. `--council off` skips both gates; the security
review still runs.

## What a reviewer can do

- **Approve.** Notes are recorded.
- **Add checks.** Up to three per reviewer. Each is validated, linted for checks
  that can never pass and checked against the command policy, like any contract
  check, and gets an id starting with `council-`. A duplicate of an existing check
  is refused. An added `review` check is always advisory.
- **Object**, with the blocking findings and where they are.

A reviewer can never change or remove a check. The contract only gets stricter.

## What Sarathi does with the answers

At the plan gate, added checks join the contract before the baseline. An
objection sends a derived contract back to the model once, with the objections;
only the reviewers that objected look again. If they still object, the run stops
as `council_blocked` before any code changes. A saved contract has been through
the plan gate already (`sarathi contract` runs it), so `run --contract` skips
that gate.

A check's `protects` link names a caller->service edge (`web->payment`). When a
reviewer puts something else there (a user group, a service the graph does not
know), the check is kept, the link moves into its evidence, and the council
node says which check was adjusted and why.

At the change gate, added checks run at once. Each objection becomes a failing
line in the verification report (`council-scope`, `council-tests`,
`council-impact`), so Sarathi re-plans on it like on any failing check, and the
next attempt's brief carries the finding. The same objection on two attempts in
a row stops the run as `stuck`.

Deterministic checks still decide done. The council only runs at the change
gate once they all pass, and an approval never overrides a failing check. A
reviewer that gives no answer never blocks; it is reported as a warning. If the
budget runs out before the change gate, nothing is delivered.

Every gate is a `council` node in the plan graph with each reviewer's verdict,
findings, added and refused checks, and cost.

## Cost

One reviewer is one read-only session of at most 15 turns that gets the
contract and diff in its prompt. Each seat spends from the run's one pool and is
capped at what is left of it after the security reserve and the per-call
hold-back (see [budget](budget.md)). `SARATHI_COUNCIL_MODEL` (or
`--council-model`) runs the reviewers on a cheaper model than the worker.

On robot-shop with the rules planner, a run can use up to eight review
sessions: four at the plan gate, three at the change gate, plus the security
review. That count is worked out from the code, not measured. An objection adds
one more attempt and one more change gate.

## Offline demo

`python examples/robot_shop_demo.py` runs the council with scripted reviewers
(CI runs it on every push). The findings are true of robot-shop at the pinned
commit:

- Plan gate, `tests`: `route-renamed` only matches the decorator text, so the
  new route on the wrong function would pass it. The reviewer adds
  `council-tests-checkout-route-on-order-handler`, which parses `payment.py` and
  checks that `POST /checkout/<id>` is served by the function that calls
  `queueOrder`.
- Plan gate, `impact`: no caller outside the contract; the Istio canary routes
  payment by host, not path.
- Change gate, `scope`: the scripted worker also changed the payment button from
  "Pay Now" to "Checkout". Every check passed; the reviewer objected, Sarathi
  re-planned, and the second attempt put the label back before delivery.

The demo also needs network (it fetches robot-shop at a pinned commit) and the
crossdep binary. Its scripted security review sends back a debug line that logs
every request header; see [the loop](loop.md#security-review). `--no-council`
runs the demo without the council.
