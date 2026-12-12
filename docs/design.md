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

## Next

1. **Learned habits.** Per task, pick which sources of the developer's habits to
   use (repo conventions, past corrections, a rules file, review feedback),
   record the choice in the plan, and confirm new habits before they become rules.
2. **Review council.** Several fresh reviewers, one lens each, at two gates: plan
   review and pre-PR. Objections trigger a replan; deterministic checks still
   decide done.
3. **Richer plan graph.** Subagents as nodes with their own checks, and
   replanning that edits the graph instead of restarting the attempt.
4. **Cross-service context.** Use crossdep's impact queries to add contract
   criteria for callers of the changed code.
5. **Ticket input.** Start from a Jira or GitHub issue instead of a prompt.
