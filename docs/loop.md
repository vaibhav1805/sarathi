# The self-shaping loop

Each run is sized to its request. Before any paid step, a planner picks the
fewest stages a request needs. It reads the request and what Sarathi already
knows for free (the ticket, the services the request names, the callers
crossdep finds), and it prints each stage it picked or skipped with a reason.
Evidence found during the run can add a stage later. Every code change keeps a
fixed floor.

**On this page:** [Request shapes](#request-shapes) · [Stages](#stages) · [Business requests](#business-requests) · [Questions](#questions) · [Planners](#planners) · [Stages added during a run](#stages-added-during-a-run) · [Security review](#security-review) · [Cost caps](#cost-caps) · [What each stage did](#what-each-stage-did) · [Saved contracts](#saved-contracts) · [Flags](#flags) · [Try it](#try-it)

<p align="center">
  <img src="images/loop-shapes.svg" alt="The loop planner picks the fewest stages each request needs. A question, 'Which services call payment's /pay route?', runs explore and research and ends with an answer: no contract, approval or change. A code change, 'Rename payment's /pay/<id> route to /checkout/<id>', names the route, so it skips explore, research and design. It runs a contract checking the 3 callers crossdep found, a plan council with the impact seat, your approval, work, verify, a change council with the impact seat and a security review, ending on a branch or draft PR. A business request, 'Let returning customers get 10% off their cart', runs explore, research, design, a contract with assumptions for the open points, then the same path with scope seats instead of impact seats. Contract, work, verify and security are the floor for every code change, with a cost cap. During a run, callers found add the impact seat, a failed attempt adds design once, and high security findings send the work back, at most 2 rounds, then the run stops as stuck." width="900">
</p>

All of this has tests with scripted models only. No real-model run has used the
planner or the research, design or security stages yet, so their cost and value
on real repos are not measured.

## Request shapes

The diagram shows the three shapes the planner tells apart.

- **A question** ("Which services call payment's /pay route?") runs discovery
  and research and ends with status `answered`: an answer, and no contract,
  approval, branch or change. See [Questions](#questions).
- **A named code change** ("Rename payment's /pay/<id> route to
  /checkout/<id>") says what to change, so it skips discovery, research and
  design. When crossdep finds callers, the `impact` reviewer joins both
  councils.
- **A business request** ("Let returning customers get 10% off their cart")
  adds discovery, research and design before the contract, and a `scope`
  reviewer at both councils. See [Business requests](#business-requests).

## Stages

The stages, in the order they run. A **council** is a group of read-only
reviewers at a **gate**, a fixed point in the run: the plan gate checks the
contract before you approve it, and the change gate checks the finished change
after every check passes. Each reviewer sits in one **seat** with one lens
(`scope`, `tests`, `impact` or `security`). [Review council](council.md) has
the details.

| Stage | What it does | Picked when (rules planner) |
| --- | --- | --- |
| `explore` | The discovery agent: read-only lookups in MCP servers you set up, local tools, other workspace repos | A ticket, a business request, a question, or a request that names no file, route or service |
| `research` | Turns a business request into requirements and the points it leaves open, or answers a question | A business request; every question |
| `design` | How this repo should make the change: where the code goes, which conventions, rejected alternatives, risks | A business request, a new feature, a ticket that leaves two or more points open |
| `contract` (floor) | The checkable definition of done | Always, for a code change |
| `plan_council` | Reviewers check the contract before you approve it | Anything but a trivial change (a typo, a comment, a version bump) |
| `work` (floor) | Claude Code makes the change | Always, for a code change |
| `verify` (floor) | Sarathi runs every check itself | Always, for a code change |
| `change_council` | Reviewers check the finished change | When a seat applies: `impact` when there are callers, `scope` for business or designed changes |
| `security` (floor) | One read-only security reviewer checks the finished change | Always, for a code change |

Your approval comes between the plan gate and the work. The floor for every code
change is the contract, the work, the independent verifier, the security review
and a cost cap (`--budget`, default $5). Flags can't drop the floor, except
`--security off`, which warns.

Seats at the plan gate: `impact` when the services the request touches have
callers, `scope` for business, designed or ticket work, `security` when the
request mentions sensitive things (auth, tokens, payments, uploads, SQL and the
like). At the change gate the security reviewer is not a seat, because the
security stage reviews every change.

The loop is printed once when it is planned, each stage with `+` (picked) or
`-` (skipped) and its reason. It is printed again at the plan gate only if it
grew. It is also stored on the plan graph (`loop` nodes), shown to the
plan-gate reviewers and written into the draft PR's description.

## Business requests

A business request is one written in product terms that names no code. The
rules planner spots one by its words ("customers", "KPI", "so that", "discount"
and the like) when the request has at most one code-like token. The model
planner reads the whole request.

Either way, the result is a change in this repo or an answer about it. Sarathi
doesn't do market research, write documents or change anything outside the
repo. Research writes the requirements and lists what the request leaves open;
design says where the code goes. The contract must state assumptions about the
open points, and you read them when you approve the contract.

## Questions

A request that asks for an answer and no change runs discovery (when it is on)
and research, then ends with status `answered`. Nothing in the repo changes, and
there is no contract, approval or branch. The exit code is 0, as for `done`.

Who decides that a request is a question:

- With `--loop rules`, a request that starts with a question word (what, which,
  how, does, ...) or ends with `?` is a question, unless it asks for a change
  ("Can you add ...?", "How do I make ...?", "please").
- With `--loop auto`, the planner model decides. If it calls the request a
  question, no floor applies, because nothing will change.
- A run with a saved contract (`--contract`) is always a code change.

If research gives no answer, or you passed `--research off`, a question ends as
`failed`.

## Planners

`--loop auto` (default) makes one small model call with no tools, capped at
$0.10, then applies your flags and the floor. If the call fails or its answer
is unusable, the free rules planner decides, and the printed loop says so.
`--loop rules` always uses the rules. `--loop full` runs every optional stage
with every seat, to compare.

The planner sees only the request and the free facts above. It does not read
the repo, and it learns nothing from earlier runs.

For a code change, the model planner chooses only among the optional stages. It
cannot drop the floor, and a stage you turned off stays off.

## Stages added during a run

- **Discovery finds callers** the request did not name: the `impact` seat joins
  both councils.
- **The contract carries risk**: it protects existing code, has four or more
  checks, or the change touches more than five files. The council's risk sizing
  adds the `scope` and `tests` seats, and `impact` too when the contract
  changes services that others call. This can add a gate the planner skipped.
- **An attempt fails** and the plan had no design stage: design runs once, with
  the failing checks in view, before the next attempt. It does not run when
  only reviewer objections failed, when the budget is used up, when no attempt
  is left, or with `--design off`.
- **Research, a design decision or a ticket leaves points open**: the contract
  must state assumptions about them. A contract that states none is sent back
  to the model once.

Each addition is printed (`loop: added ...`) and recorded on the plan graph
with its reason. Seats are added this way only with `--council auto`.

## Security review

Every code change gets one read-only security reviewer, after the checks pass
and the change council (if any) is satisfied. If `bandit`, `gitleaks` or
`semgrep` is already installed, Sarathi runs it on the changed files first and
gives the reviewer the findings, which the reviewer judges. Sarathi installs
nothing. gitleaks runs with `--redact` and only the rule, file and line are
kept. semgrep runs only with a config in the repo (`.semgrep.yml`,
`.semgrep.yaml` or `.semgrep/`) and with metrics off. `--no-scanners` turns
the scanners off.

- **Critical or high** findings send the work back, like a failing check, at
  most `--security-rounds` times (default 2), within `--max-attempts`
  (default 3). If the review still finds them after that, the run stops as
  `stuck` with the findings.
- **Medium and low** findings never block. They are printed at the end and go
  into the commit message and the draft PR's description.
- `--security always` is accepted and today behaves like `auto`, because every
  code change already gets the review.
- `--security off` is yours to choose; the run warns that nothing reviewed the
  change for security.

## Cost caps

Each paid stage has its own cap inside the run's budget (`--budget`, default
$5). These are caps, not measured costs:

| Stage | Cap | Flag |
| --- | --- | --- |
| Loop planner (`--loop auto`) | $0.10 | |
| Discovery agent | $0.50 | `--explore-budget` |
| Research | $0.30 | `--research-budget` |
| Design | $0.30 | `--design-budget` |
| Security review | $0.25 per round | `--security-budget` |

No capped stage gets more than what is left of the run's budget. Contract derivation,
review checks, check refinement and the relevance review count toward the
budget but are not capped mid-call. See [Budget](concepts.md#budget).

## What each stage did

When a run ends, Sarathi records for each stage whether it changed the outcome:
a reviewer added a check or objected, verification sent the worker back,
security sent the work back, research put requirements and open points into the
contract. Design shows "effect unknown" unless it ran after a failure and a
later attempt passed. The record is printed (`stage effects:`), stored on the
plan graph, and written to `result.json` (`stage_effects`) by the robot-shop
demo's `--out`. Nothing uses this record yet.

## Saved contracts

A saved contract (`run --contract`) is always treated as a code change, but it
does not skip discovery, research or design. Pass
`--no-explore --research off --design off` with it if you don't want them. A
saved contract that already carries `council-` checks skips the plan gate.

For the cheapest look at a contract with `sarathi contract`, which has no
run-wide budget cap: `--loop rules --no-explore --research off --design off
--council off`.

## Flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `--loop` | `auto` | `auto`, `rules` or `full` |
| `--research`, `--design` | `auto` | `auto` lets the planner decide, `off` never, `always` every run |
| `--security` | `auto` | Part of the floor; `always` behaves like `auto`; `off` only by your choice, with a warning |
| `--research-web` | off | Let research search and fetch the web |
| `--research-budget`, `--design-budget` | `0.30` | Cost cap per stage, in USD, inside the run's budget |
| `--security-budget` | `0.25` | Cost cap per security review round |
| `--security-rounds` | `2` | Times high or critical findings may send the work back before the run stops as `stuck` |
| `--no-scanners` | off | Don't run bandit, gitleaks or semgrep even when installed |
| `--no-explore` | off | Never run the discovery agent |
| `--council` | `auto` | `off` drops both council gates (the security review stays); `1`, `2` or `3` picks a fixed number of seats from `scope`, `tests`, `impact` |

[CLI reference](reference/cli.md) lists every flag.

## Try it

```bash
python examples/business_demo.py      # offline, about a second, no cost
python examples/robot_shop_demo.py    # scripted model; needs network and crossdep
```

`business_demo.py` runs a business request ("Let returning customers get 10%
off their cart"): research and design run, the contract is sent back once
because it states no assumptions for the open points, and the change passes.
Then a question ("Which code decides what a customer pays for their cart?")
ends `answered` with the repo unchanged. Its $0.020 stage costs are scripted,
not real. `--loop full` runs every stage, to compare.

`robot_shop_demo.py` renames payment's route across robot-shop's callers with a
scripted model, and the security review sends one finding back. It fetches
robot-shop at a pinned commit (unless you pass `--robot-shop` with a checkout)
and needs the crossdep binary on PATH or via `--crossdep`.

**Next:** [Concepts](concepts.md)
