# Sarathi design

## Problem

A developer using a coding agent does three jobs the agent does not: deciding
what done means, checking whether it is done, and pushing back when it is not.
Sarathi takes those jobs so one prompt is enough.

## First slice (v0.1)

| Part | What it does | Where |
| --- | --- | --- |
| Goal contract | Prompt + repo context become a validated contract: goal, criteria, assumptions, out of scope, protected paths. At least one blocking deterministic check is required. | `contract.py`, `backends.py` |
| Approval | The contract is shown before any work. `--yes` skips it. | `cli.py` |
| Baseline | Checks run before work; if all blocking checks already pass, Sarathi warns that the contract proves nothing. | `commander.py` |
| Worker | Claude Code via the Agent SDK, `acceptEdits`, inside the repo, with the run's remaining budget as `max_budget_usd`. | `backends.py` |
| Stop hook | Runs the deterministic checks when the worker tries to stop and sends it back with the failing lines, up to a limit. | `hooks.py` |
| Guard hook | Denies edits outside the repo or to protected paths, and push, merge, sudo and hard resets. | `hooks.py`, `policy.py` |
| Verifier | Runs checks in a subprocess with credentials stripped, a command deny list and timeouts. Review questions go to a fresh read-only model and are advisory. | `verifier.py` |
| Replan | A failed attempt becomes a fresh session whose brief carries the failing checks and the last summary. | `commander.py` |
| Plan graph | Nodes, edges, costs and a progress log in one SQLite file, behind a small interface. | `store.py` |
| Delivery | Commit on `sarathi/<run>`; `--pr` pushes and opens a draft PR. Never merges. | `delivery.py` |

## Cross-service slice (v0.2)

| Part | What it does | Where |
| --- | --- | --- |
| Caller discovery | crossdep's `dependents` (2 hops by default) plus a scan for real call sites (gateway routes, service URLs, `*_HOST` variables), each mapped to its owning service with `crossdep owner`. Shown to the model before it writes the contract. | `impact.py` |
| Coverage rule | Every caller of a service in the contract's `services` needs a blocking deterministic check with `protects: "caller->service"`, or a waiver with a reason. Gaps go back to the model once; then the run stops. | `impact.py`, `commander.py` |
| Scope check | `impact-scope`, added by Sarathi: files changed since HEAD are mapped to services; a changed service with callers must be declared or be a protected caller. | `impact.py`, `verifier.py` |
| Function-level protection | `path::name` entries (pytest ids, Go, JS titles, Java methods) are fingerprinted before work and checked after; the file stays editable. | `protect.py`, `verifier.py` |
| crossdep access | Through its CLI with `--json`. Any `DepGraph` works, so tests use an in-memory graph and a fake CLI. | `impact.py` |

Decisions taken for this slice (proposed defaults, open to change): Python,
one SQLite file, one repo per run, draft PR as the furthest end state, one cost
cap per run.

## Why deterministic checks decide

A model reviewer can be talked round by the same transcript that convinced the
worker. Commands, files and patterns cannot. Reviews still run, but only to add
information to the report, never to declare done.

## Known limits

- A weak contract can pass trivially. The baseline warning catches the case
  where everything already passes; it does not catch checks that are too loose.
- Protected paths stop the worker from editing tests, not from adding a
  `conftest.py` that changes how they run. Contracts should protect those too.
- The budget is checked after each model turn, so one turn can overshoot.
- The deny lists are guard rails. Run Sarathi in a disposable container.
- Caller checks are only as good as the model writes them. In the robot-shop
  demo they are text checks on the call sites; a real end-to-end check would
  start the services. Sarathi enforces that each caller has a check, not that
  the check is strong.
- Call-site detection is pattern-based (routes, URLs, host variables). Callers
  that use a generated client or a message queue are found only through
  crossdep's edges, without line-level call sites.
- crossdep sometimes has two names for one service (robot-shop's `load` and
  `load-gen`). The contract then needs a check or a waiver for each name.
- `impact-scope` compares against HEAD, so changes that were already in the
  working tree before the run count as the worker's.

## Next

1. **Learned habits.** Per task, pick which sources of the developer's habits to
   use (repo conventions, past corrections, a rules file, review feedback),
   record the choice in the plan, and confirm new habits before they become rules.
2. **Review council.** Several fresh reviewers, one lens each, at two gates: plan
   review and pre-PR. Objections trigger a replan; deterministic checks still
   decide done.
3. **Richer plan graph.** Subagents as nodes with their own checks, and
   replanning that edits the graph instead of restarting the attempt.
4. **Stronger caller checks.** Contract templates per edge kind (HTTP route,
   queue topic, shared table) and, where a compose file exists, a check that
   starts the caller and the changed service together.
5. **Ticket input.** Start from a Jira or GitHub issue instead of a prompt.
