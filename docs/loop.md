# The self-shaping loop

Sarathi no longer runs the same stages for every request. Before any paid
stage, a planner reads the request and what Sarathi already knows for free
(the ticket, the services the request names, the callers crossdep finds) and
picks the fewest stages this request needs. Evidence found during the run can
add a stage later. A fixed floor stays for every code change.

All of this has tests with scripted models only. No real-model run has used the
planner, the research, design or security stages yet, so their cost and value
on real repos are not measured.

## Stages

| Stage | What it does | Picked when (rules planner) |
| --- | --- | --- |
| `explore` | The discovery agent: read-only lookups in MCP servers you set up, local tools, other workspace repos | A ticket, a business request, or a request that names no file, route or service |
| `research` | Turns a business request into requirements and the points it leaves open; answers a question | A business request; every question |
| `design` | How this repo should make the change: where the code goes, which conventions, rejected alternatives, risks | A business request, a new feature, a ticket that leaves two or more points open |
| `plan_council` | Reviewers check the contract before code changes | Anything but a trivial change; seats chosen from the request (below) |
| `change_council` | Reviewers check the finished change | When a seat applies: `impact` with callers, `scope` for business or designed changes |
| **Floor:** `contract`, `work`, `verify`, `security` | Checkable definition of done, the worker, the independent verifier, a security review | Always, for a code change |

Plus the cost cap: a code change run with no `--budget` still gets a cap
(`floor_cap_usd`, $5).

Seats at the plan gate: `impact` when the services the request touches have
callers, `scope` for business, designed or ticket work, `security` when the
request mentions sensitive things (auth, tokens, payments, uploads, SQL and the
like). Contract risk can add seats after the contract is written, using the
council's risk sizing (`--council auto`); each addition is recorded with its
reason.

## Two kinds of run

- **Change.** The floor applies. The chosen stages and the reason for each are
  printed, stored on the plan graph (`loop` nodes) and shown to the plan-gate
  reviewers and in the draft PR's description.
- **Question.** A request that asks for an answer ("Which services call
  payment's /pay route?") runs `explore` and `research` only and ends with
  status `answered`. Nothing in the repo changes, and there is no contract.

## Planners

`--loop auto` (default) asks a model for the plan with a small budget ($0.10)
and no tools, then applies your flags and the floor. If the call fails or the
answer is unusable, the free rules planner decides. `--loop rules` always uses
the rules. `--loop full` runs every stage, to compare.

The model planner can only choose among the optional stages. It cannot drop
the floor, and a stage you turned off stays off.

## Stages added during a run

- **Discovery finds callers** the request did not name: the `impact` seat joins.
- **The contract carries risk** (protected paths, many checks, cross-service
  checks): seats are added by the council's risk sizing.
- **An attempt fails** and the plan had no design stage: design runs once, with
  the failing checks in view, before the next attempt.
- **Research or a design decision leaves points open**: the contract must state
  an assumption for each, or it is sent back.

## Security review

Every code change gets one read-only security reviewer once the checks pass and
the change council (if any) is satisfied. If `bandit`, `gitleaks` or `semgrep`
is already installed, Sarathi runs it on the changed files first and gives the
reviewer the findings. It installs nothing. gitleaks runs with `--redact` and
only the rule, file and line are kept. semgrep runs only with a config in the
repo (`.semgrep.yml`, `.semgrep.yaml` or `.semgrep/`) and with metrics off.

- **Critical or high** findings send the work back, like a failing check, at
  most `--security-rounds` times (default 2). After that the run stops as
  `stuck` with the findings.
- **Medium and low** findings never block. They go into the draft PR's
  description.
- `--security off` is yours to choose; the run warns that nothing reviewed the
  change for security.

## What each stage did

When a run ends, Sarathi records for each stage whether it changed the outcome:
a reviewer added a check or objected, verification sent the worker back,
security sent the work back, research put requirements and open points into the
contract. Design shows "effect unknown" unless it ran after a failure and the
next attempt passed. The record is printed, stored on the plan graph and in the
robot-shop demo's `result.json`. Nothing learns from it yet.

## Flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `--loop` | `auto` | `auto`, `rules` or `full` |
| `--research`, `--design` | `auto` | `auto` lets the planner decide, `off` never, `always` every run |
| `--security` | `auto` | Part of the floor; `off` only by your choice, with a warning |
| `--research-web` | off | Let research search the web |
| `--research-budget`, `--design-budget` | `0.30` | Cost cap per stage, in USD, inside the run's budget |
| `--security-budget` | `0.25` | Cost cap per security review round |
| `--security-rounds` | `2` | High or critical rounds before the run stops as `stuck` |
| `--no-scanners` | off | Don't run bandit, gitleaks or semgrep even when installed |
| `--no-explore` | off | Never run the discovery agent |
| `--council off` | | Drops both council gates; the security review stays |

## Try it

```bash
python examples/business_demo.py      # a business request, then a question (scripted, no cost)
python examples/robot_shop_demo.py    # a cross-service rename; a security finding is sent back
```
