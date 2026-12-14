# The self-shaping loop

Each run is sized to its request. Before any paid step, a planner picks the
fewest stages a request needs. It reads the request and what Sarathi already
knows for free (the ticket, the services the request names, the callers
crossdep finds), and it prints each stage it picked or skipped with a reason.
Evidence found during the run can add a stage later. Every code change keeps a
fixed floor.

**On this page:** [Request shapes](#request-shapes) · [Stages](#stages) · [Business requests](#business-requests) · [Planners](#planners) · [Stages added during a run](#stages-added-during-a-run) · [Security review](#security-review) · [Cost caps](#cost-caps) · [What each stage did](#what-each-stage-did) · [Saved contracts](#saved-contracts) · [Prior art](#prior-art) · [Flags](#flags) · [Try it](#try-it)

<p align="center">
  <img src="images/loop-shapes.svg" alt="The loop planner picks the fewest stages each request needs. A code change, 'Rename payment's /pay/<id> route to /checkout/<id>', names the route, so it skips explore, research and design. It runs a contract checking the 3 callers crossdep found, a plan council with the impact seat, your approval, work, verify, a change council with the impact seat and a security review, ending on a branch or draft PR. A business request, 'Let returning customers get 10% off their cart', runs explore, research, design, a contract with assumptions for the open points, then the same path with scope seats instead of impact seats. Contract, work, verify and security are the floor for every code change, with a cost cap. During a run, callers found add the impact seat, a failed attempt adds design once, and high security findings send the work back, at most 2 rounds, then the run stops as stuck." width="760">
</p>

All of this has tests with scripted models only. No real-model run has used the
planner or the research, design or security stages yet, so their cost and value
on real repos are not measured.

## Request shapes

The diagram shows the two shapes the planner tells apart.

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
| `explore` | The discovery agent: read-only lookups in MCP servers you set up, local tools, other workspace repos | A ticket, a business request, or a request that names no file, route or service |
| `research` | Turns a business request into requirements and the points it leaves open, asking one expert per angle it names (repeats dropped; at most 30 requirements and 20 open points reach the contract, the rest stay in the run record); with `--research-web`, also looks for existing tools first (prior art) | A business request, or a request to build a new tool when `--research-web` is on |
| `design` | How this repo should make the change: where the code goes, which conventions, rejected alternatives, risks | A business request, a new feature, a ticket that leaves two or more points open |
| `contract` (floor) | The checkable definition of done | Always, for a code change |
| `plan_council` | Reviewers check the contract before you approve it | Anything but a trivial change (a typo, a comment, a version bump) |
| `work` (floor) | Claude Code makes the change | Always, for a code change |
| `verify` (floor) | Sarathi runs every check itself | Always, for a code change |
| `change_council` | Reviewers check the finished change | When a seat applies: `impact` when there are callers, `scope` for business or designed changes |
| `security` (floor) | One read-only security reviewer checks the finished change | Always, for a code change |

Your approval comes between the plan gate and the work. The floor for every code
change is the contract, the work, the independent verifier, the security review
and a cost cap (`--budget`, default $200, or `--no-budget`). Flags can't drop the floor, except
`--security off`, which warns.

Seats at the plan gate: `impact` when the services the request touches have
callers, `scope` for business, designed or ticket work, `security` when the
request mentions sensitive things (auth, tokens, payments, uploads, SQL and the
like). At the change gate the security reviewer is not a seat, because the
security stage reviews every change.

The loop is printed once when it is planned, each stage with `+` (picked) or
`-` (skipped) and its reason. Every optional stage that does not run has a
reason, from either planner. It is printed again at the plan gate only if it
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

The run has one budget (`--budget`, default $200), shared by every paid step.
No stage gets a share of it: each spends from the same pool until the pool is
used up. The loop planner (`--loop auto`) is capped at $0.10.

| Stage | Cap with no flag | Flag for a hard cap |
| --- | --- | --- |
| Discovery agent | what is left of the pool | `--explore-budget` |
| Research | what is left of the pool | `--research-budget` |
| Design | what is left of the pool | `--design-budget` |
| Security review | the reserve, per round | `--security-budget` |

- **Stage flags.** A stage flag is an optional hard cap for that stage. It is
  never more than what is left of the pool. Each stage's node records its cap
  and whether a flag or the pool set it.
- **Reserve.** 5% of `--budget` ($10 at $200, and never less than $0.10), or
  `--security-budget` when set, is kept back for the security review and
  delivery, so a change that passes its checks can still be reviewed and
  delivered. Attempts and optional stages spend only what is left after the
  reserve. If that can't cover another attempt (judged by what the last one
  cost), the run stops as `over_budget` before starting it and says why.
- **Minimum call.** No model call starts with less than $0.10 left for it, since
  a call cut off mid-answer is paid for and worth nothing. A stage with less is
  skipped with a warning, an attempt is not started, and a review check is not
  run. When every check that failed was a review check the budget could not
  pay for, the run stops as `over_budget` with that reason instead of trying
  again. A review check that reaches its cap mid-answer counts the same way.
- **No budget.** `--no-budget` runs with no cap and no reserve: every stage may
  spend what it needs. Spend is still recorded on every node and in the
  scorecard, stage flags are still hard caps, and the run still stops after
  `--max-attempts` or when it stalls. `--budget` and `--no-budget` together are
  an error.
- **Stall guard.** When two attempts in a row fail at least as many checks as
  the best attempt so far, the run stops as `stuck` and says so, whatever the
  budget. Security review rounds don't count toward it.
- **Buffer.** `--budget-buffer` (default 0) may be spent on top of `--budget`,
  only to finish work already started: an attempt in flight, the security
  review and delivery. Nothing new starts on it. Using it prints a warning and
  is stored with the run.

Contract derivation, review checks, check refinement and the relevance review
count toward the budget but are not capped mid-call. `sarathi show <run>`
prints spend by stage, the cap, the buffer used and the reserve. See
[Budget](concepts.md#budget).

## What each stage did

When a run ends, Sarathi records for each stage whether it changed the outcome:
a reviewer added a check or objected, verification sent the worker back,
security sent the work back, research put requirements and open points into the
contract. Design shows "effect unknown" unless it ran after a failure and a
later attempt passed. The record is printed (`stage effects:`), stored on the
plan graph, kept in the run's [scorecard](concepts.md#scorecard), and written
to `result.json` (`stage_effects`) by the robot-shop demo's `--out`. A stage that failed (an error, or no answer) is shown as
`FAILED` with why, and the run warns that it went on without it. Nothing uses
this record yet.

## Saved contracts

A saved contract (`run --contract`) is always treated as a code change. It is
what discovery, research, design and the plan gate produce, so a run that uses
it skips them, and the printed loop says why. `--research always` or `--design
always` still runs that stage. The work, the verifier, the change gate and the
security review run as usual.

## Prior art

A request to build something may already be solved. With `--research-web` on,
every research stage on a change looks for existing tools first, however the
request is worded, and lists up to five: what each does, and whether to use it,
borrow from it, or why it does not fit. When it finds none, it says what it
searched for and why nothing fit; an answer with neither is flagged as a
warning. The list or the note goes to the design stage, the contract and the
worker. The look runs only with `--research-web`, which is off by default.

The planner picks the research stage on its own for a request worded as a new
tool ("build a CLI that ...", "create a library for ..."); for any other
request, `--research always` runs it. Without `--research-web` the planner says
that a prior-art look needs web search.

For the cheapest look at a contract with `sarathi contract`, which has no
run-wide budget cap: `--loop rules --no-explore --research off --design off
--council off`.

## Flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `--loop` | `auto` | `auto`, `rules` or `full` |
| `--research`, `--design` | `auto` | `auto` lets the planner decide, `off` never, `always` every run |
| `--security` | `auto` | Part of the floor; `always` behaves like `auto`; `off` only by your choice, with a warning |
| `--research-web` | off | Let research search and fetch the web, and look for existing tools (prior art) whenever it runs on a change |
| `--research-budget`, `--design-budget` | none | A hard cost cap for that stage, in USD. Without it the stage spends from the run's shared pool |
| `--security-budget` | 5% of `--budget`, at least $0.10 | A hard cost cap per security review round. One round's cap is the reserve |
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
It ends with a read-only question that changes nothing. Its $0.020 stage costs
are scripted, not real. `--loop full` runs every stage, to compare.

`robot_shop_demo.py` renames payment's route across robot-shop's callers with a
scripted model, and the security review sends one finding back. It fetches
robot-shop at a pinned commit (unless you pass `--robot-shop` with a checkout)
and needs the crossdep binary on PATH or via `--crossdep`.

**Next:** [Concepts](concepts.md)
