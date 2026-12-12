# Review council

The council is a set of independent reviewers that look at a run twice: at the
plan, before any code changes, and at the change, after every check passes and
before anything is delivered. Each reviewer is a fresh, read-only model session
with one lens. It did not write the contract or the code.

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

A fourth lens, `security`, sits at the plan gate when the request mentions
sensitive things, and runs as its own stage on every code change: see
[the loop](loop.md#security-review).

With `--council auto`, the [loop planner](loop.md) picks the seats from the
request (for example `impact` when the services it touches have callers), and
the risk sizing below can add seats once the contract exists. Each addition is
recorded with its reason. `--council auto` (the default) sizes the council by risk: one reviewer
(`scope`) for a small local change; two (`scope`, `tests`) when the contract
protects paths, has four or more checks, or the change touches more than five
files; all three when the change crosses services (it names services, waives a
caller or has a caller check). `--council 1|2|3` picks a fixed size, `off` skips
it.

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
as `council_blocked` before any code changes. A contract you gave with
`--contract` is never derived again, so an objection stops it straight away. A
saved contract that already carries `council-` checks has been through the plan
gate (`sarathi contract` runs it), so `run --contract` skips that gate.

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
contract and diff in its prompt. `SARATHI_COUNCIL_MODEL` (or `--council-model`)
runs the reviewers on a cheaper model than the worker. On robot-shop, three
reviewers at two gates is six sessions; an objection adds one more attempt and
one more change gate.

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

`--no-council` runs the demo as before.
