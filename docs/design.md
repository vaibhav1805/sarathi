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
| Guard hook | Denies file-tool edits outside the repo or to protected paths, and shell commands matching `git push`, `gh pr merge`/`create`, sudo and hard resets. Single protected functions (`path::name`) are checked after each attempt instead. Pattern-based: a guard rail, not a sandbox. | `hooks.py`, `policy.py` |
| Verifier | Runs checks in a subprocess with model credentials stripped, a command deny list and timeouts. Review questions go to a fresh read-only model; they are advisory by default, never run in the Stop hook, and can never be the only blocking check. | `verifier.py` |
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

## Hardening after the first real runs (v0.2.x)

| Part | What it does | Where |
| --- | --- | --- |
| Contract retry | A contract that doesn't validate goes back to the model once with the error; evidence written into an edge is moved out. | `commander.py`, `contract.py` |
| Check lint | Finds checks that can never pass, such as a `$` mid-pattern in `grep -E`. Derived contracts go back once; saved ones are refused. | `checklint.py` |
| Stuck stop | The same checks failing on two attempts in a row stops the run as `stuck`. `--no-stop-on-repeat` turns it off. | `commander.py` |
| Check refinement | Before that stop, a separate read-only reviewer (never the worker) judges each failing check against the change. If it says the check is wrong it names paths to leave out; Sarathi then runs the same command on a copy of the repo without them. Used on its own only when every path is a file the run added and none is protected; a different check, or any other path, needs a yes. Every proposal is a `refine` node in the plan graph. `--no-refine` turns it off. | `refine.py` |
| Review council | Independent read-only reviewers, one lens each (scope, tests, impact), sized by risk. At the plan gate they can add checks or object (the contract is derived again once, then the run stops as `council_blocked`); at the change gate objections become failing report lines and drive a re-plan. They can only make the contract stricter; deterministic checks still decide done. See [review council](council.md). | `council.py` |
| Saved contracts | `sarathi contract --out` and `run --contract`: read and edit the contract before any code changes. | `cli.py` |
| Ticket input | `--issue` reads a GitHub issue or Jira issue; discovery finds code, docs, Graphify nodes, commits and services with a reason for each, records them in the plan graph, and lists what the ticket leaves open. The contract must state assumptions for those. | `ticket.py`, `discover.py` |
| Discovery agent | Before the contract, for a ticket or a plain prompt, an agent with no built-in tools explores the MCP servers already set up (repo `.mcp.json`, `~/.claude.json`), installed local tools and the workspace's other repos. Local commands go through a per-tool read-only allowlist; files through Sarathi's own masked readers; MCP tools only when lookup-named. Own budget; every call recorded with what it found. | `explore.py`, `localtools.py`, `mcpctx.py` |
| Relevance review | Two reviewers (change, risk) score each discovered item; items both score below 4 are dropped and recorded with reasons. Services and ticket-named items are kept. | `relevance.py` |
| Secret guard | Discovery skips secret-looking files and masks credential-looking lines. The contract writer, review checks, review-council seats, the refinement reviewer and the worker's Read/Grep/Glob are refused reads of those files. The worker's shell is refused commands that name one (`cat .env`, `~/.aws`) or print credentials (`printenv`, `$..._TOKEN`). | `secretfiles.py`, `hooks.py` |

See [evidence](evidence.md) for the runs behind these.

Decisions taken for this slice (proposed defaults, open to change): Python,
one SQLite file, one repo per run, draft PR as the furthest end state, one cost
cap per run.

## Why deterministic checks decide

A model reviewer can be talked round by the same transcript that convinced the
worker. Commands, files and patterns cannot. Reviews still run and can be marked
blocking, but a contract always needs at least one blocking check that is not a
review, and the Stop hook only runs deterministic checks.

## Known limits

- A weak contract can pass trivially. The baseline warning catches the case
  where everything already passes; it does not catch checks that are too loose.
- Protected paths stop the worker from editing tests, not from adding a
  `conftest.py` that changes how they run. Contracts should protect those too.
- The deny lists are guard rails. File tools are checked by path, but shell
  commands only by pattern, so a shell command can still edit a protected file
  or slip past the push rule. Run Sarathi in a disposable container.
- Checks strip model credentials only (`ANTHROPIC_*`, `CLAUDE_CODE_*`,
  `AWS_SECRET*`, `OPENROUTER*`). Other secrets and credential files stay
  reachable from checks. The worker's shell is checked by pattern, so a command
  that reaches a secret file indirectly (a script that reads it, a search over
  the whole repo) still can; Grep over file contents can match lines in one.
- Delivery commits every non-ignored change in the working tree, not only the
  worker's. Start from a clean checkout.
- The budget is checked before each attempt and by the SDK for worker turns.
  Contract derivation and reviews count toward it but are not capped mid-call.
- Caller checks are only as good as the model writes them. In the robot-shop
  demo they are text checks on the call sites; a real end-to-end check would
  start the services. Sarathi enforces that each caller has a check, not that
  the check is strong.
- Call-site detection is pattern-based (routes, URLs, host variables). Callers
  that use a generated client or a message queue are found only through
  crossdep's edges, without line-level call sites.
- crossdep sometimes has two names for one service (robot-shop's `load` and
  `load-gen`). The contract then needs a check or a waiver for each name.
- Discovery matches words, not meaning. A ticket written in the users'
  language ("the button says Checkout") finds code only where the same words
  appear; the contract writer then reads further on its own. Confluence and
  other wikis are read only through MCP servers you have set up.
- The local-tool allowlist reads output that can still hold sensitive values
  it does not recognize: a ConfigMap with a password under an unusual key, or a
  custom resource that embeds credentials. Environment variable values and
  credential-shaped lines are hidden; other values are not. Run discovery with
  `--no-local-tools` against clusters where that matters.
- MCP tools are judged read-only by name, not by what they do. A lookup-named
  tool with side effects would be allowed; a read tool with an unusual name is
  refused. Tool annotations (`readOnlyHint`) are not read yet.
- The relevance review sees each item's path, reason and a few lines, not the
  whole file, so it can drop a file whose matching lines look generic.
- The Jira reader was tested against recorded API answers, not a live Jira.
- `impact-scope` compares against HEAD, so changes that were already in the
  working tree before the run count as the worker's.

## Layout

```
src/sarathi/
  contract.py   goal contract schema and validation
  checklint.py  finds checks that can never pass (misplaced regex anchors)
  refine.py     narrows a check that keeps failing while the work is right
  council.py    review council: independent reviewers at the plan and change gates
  verifier.py   independent checks (commands, files, advisory reviews)
  policy.py     command deny list and protected-path matching
  hooks.py      Stop hook (verifier) and PreToolUse guard
  backends.py   ClaudeBackend (Agent SDK) and FakeBackend (tests, demo)
  commander.py  the loop: context, contract, attempts, replan, delivery
  store.py      SQLite plan graph, costs and progress log
  context.py    repo context (files, README, conventions, test commands)
  ticket.py     GitHub and Jira ticket readers; what a ticket leaves open
  discover.py   finds code, docs, history and services for a ticket, with reasons
  explore.py    the discovery agent: sources, its read-only file tools, guard, answer cleanup
  localtools.py read-only allowlist per local tool (kubectl, helm, docker, git, gh, aws, ...)
  mcpctx.py     finds MCP servers already set up; judges MCP tools read-only by name
  relevance.py  change and risk reviewers that drop unrelated discovered items
  secretfiles.py  files and lines that never reach a model
  impact.py     callers of changed services, via crossdep; coverage and scope checks
  protect.py    function-level protection (path::name)
  delivery.py   branch, commit, optional draft PR
  cli.py        `sarathi` command
```

## Next

1. **Learned habits.** Per task, pick which sources of the developer's habits to
   use (repo conventions, past corrections, a rules file, review feedback),
   record the choice in the plan, and confirm new habits before they become rules.
2. **Real-model runs of the new parts.** Ticket input, the discovery agent, the
   review council and check refinement have tests with scripted models only.
3. **Richer plan graph.** Subagents as nodes with their own checks, and
   replanning that edits the graph instead of restarting the attempt.
4. **Stronger caller checks.** Contract templates per edge kind (HTTP route,
   queue topic, shared table) and, where a compose file exists, a check that
   starts the caller and the changed service together.
5. **Wider discovery.** Matching by meaning as well as by words, and MCP tool
   annotations to decide which tools are read-only.
