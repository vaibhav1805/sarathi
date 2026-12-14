# Sarathi design

## Problem

A developer using a coding agent does three jobs the agent does not: deciding
what done means, checking whether it is done, and pushing back when it is not.
Sarathi takes those jobs so one prompt is enough. Requests also differ: a
one-line fix needs no design, and a vague business ask needs requirements before
code. One fixed pipeline is too much for the fix and too little for the business
ask, so each run is sized to its request.

## First slice (v0.1)

| Part | What it does | Where |
| --- | --- | --- |
| Goal contract | Prompt + repo context become a validated contract: goal, criteria, assumptions, out of scope, protected paths. At least one blocking deterministic check is required. | `contract.py`, `backends.py` |
| Approval | The contract is shown before any work. `--yes` skips it. | `cli.py` |
| Baseline | Checks run before work; if all blocking checks already pass, Sarathi warns that the contract proves nothing. | `commander.py` |
| Worker | Claude Code via the Agent SDK, `acceptEdits`, inside the repo, with what is left of the run's budget after the reserve and the per-call hold-back as `max_budget_usd`. | `backends.py` |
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
| Review council | Independent read-only reviewers, one lens each (scope, tests, impact, and security at the plan gate). The loop planner picks the seats and the contract's risk can add more (up to four at each gate; `product` joins the change gate when research listed requirements). At the plan gate they can add checks or object (the contract is derived again once, then the run stops as `council_blocked`); at the change gate objections become failing report lines and drive a re-plan. They can only make the contract stricter; deterministic checks still decide done. See [review council](council.md). | `council.py` |
| Saved contracts | `sarathi contract --out` and `run --contract`: read and edit the contract before any code changes. | `cli.py` |
| Ticket input | `--issue` reads a GitHub issue or Jira issue; discovery finds code, docs, Graphify nodes, commits and services with a reason for each, records them in the plan graph, and lists what the ticket leaves open. The contract must state assumptions for those. | `ticket.py`, `discover.py` |
| Discovery agent | Before the contract, for a ticket or a plain prompt (now only when the loop planner picks it), an agent with no built-in tools explores the MCP servers already set up (repo `.mcp.json`, `~/.claude.json`), installed local tools and the workspace's other repos. Local commands go through a per-tool read-only allowlist; files through Sarathi's own masked readers; MCP tools only when lookup-named. Own budget; every call recorded with what it found. | `explore.py`, `localtools.py`, `mcpctx.py` |
| Relevance review | Two reviewers (change, risk) score each discovered item; items both score below 4 are dropped and recorded with reasons. Services and ticket-named items are kept. | `relevance.py` |
| Secret guard | Discovery skips secret-looking files and masks credential-looking lines. The contract writer, review checks, review-council seats, the refinement reviewer and the worker's Read/Grep/Glob are refused reads of those files. The worker's shell is refused commands that name one (`cat .env`, `~/.aws`) or print credentials (`printenv`, `$..._TOKEN`). Widened later to the newer stages: see below. | `secretfiles.py`, `hooks.py` |

See [evidence](evidence.md) for the runs behind these.

## Self-shaping slice

Each run is sized to its request. [The loop](loop.md) has the user-facing
detail. All of this has tests with scripted models only.

| Part | What it does | Where |
| --- | --- | --- |
| Loop planner | Before any paid step, picks the fewest stages from a fixed library (explore, research, design, contract, plan council, work, verify, change council, security) and gives a reason for each. `--loop auto` makes one small model call (capped at $0.10) and falls back to keyword rules; `rules` is free; `full` runs every stage. Flags and the floor are applied after. | `stages.py`, `loopsteps.py` |
| Floor | Every code change keeps the contract, the work, the independent verifier, the security review and a cost cap. Only `--security off` drops part of it, with a warning. | `stages.py` |
| Research and design | Read-only stages that spend from the run's shared pool, or a hard cap with `--research-budget` or `--design-budget`. Research turns a business request into requirements and open points; `--research-web` lets it search and fetch the web. Design picks where the code goes, the conventions, rejected alternatives and risks, and names any decision the person should see. | `stages.py`, `backends.py` |
| Escalations | Callers found mid-run add the `impact` seat at both gates. Contract risk adds seats through the council's risk sizing. A failed attempt adds design once (not for reviewer-only failures, with no budget left, or with `--design off`). Open points need stated assumptions; a contract with none goes back once. | `commander.py` |
| Security review | One read-only reviewer on every code change, after the change council. Critical and high findings send the work back at most `--security-rounds` times (default 2), within `--max-attempts`, then the run stops as `stuck`. Medium and low findings go into the PR description. It spends what is left, the reserve and `--budget-buffer` included; `--security-budget` caps a round. | `gatesteps.py`, `council.py` |
| Local scanners | bandit, gitleaks (`--redact`, only rule, file and line kept) and semgrep (repo config only, metrics off) run on the changed files when already installed. Nothing is installed. `--no-scanners` turns them off. | `scan.py` |
| Effect record | At the end, records which stages changed the outcome, on the plan graph and in the robot-shop demo's `result.json` (`stage_effects`). The retro and lessons read it; the loop planner does not. | `loopsteps.py`, `stages.py` |
| Budget | One shared pool per run (`--budget`, default $200, or `--no-budget`), a reserve of one security round's cap (5% of the cap, at least $0.10, or `--security-budget`) kept only when security is on the plan, a per-call hold-back ($0.50, or 5% of the cap if less), an optional buffer (`--budget-buffer`) that only pays to finish work already started, stage flags as optional hard caps, no model call on less than $0.10, and a stall guard after two attempts with no progress. All spend sits on a plan-graph node. See [budget](budget.md). | `budget.py` |
| Scorecard | Each run writes `scorecard.json` (checks, reviewer findings, stages, cost, questions, time) to the run store, outside the repo, built from the plan graph and the log. `sarathi show` prints it. It has no baseline. | `scorecard.py` |

## Setup and freshness

| Part | What it does | Where |
| --- | --- | --- |
| `sarathi init` | Finds the repos in a workspace, gets crossdep (downloads release 0.2.4 with a checksum check when none is found), scans the workspace into one service map and adds the Sarathi MCP server for Claude Code. A one-repo workspace's `.mcp.json` is listed in `.git/info/exclude` so a run's delivery never commits it. | `bootstrap.py`, `config.py` |
| `sarathi refresh` | Runs `git fetch` in each repo (never pull, merge or checkout; uses your git credentials). Rescans when HEAD moved, edits are uncommitted, or repos were added or removed. Warns for repos behind upstream. No model call. Every run checks freshness the same way without fetching. | `bootstrap.py`, `config.py` |
| crossdep 0.2.4 | The pinned version. Since 0.2.3 it keeps services with the same name in two repos apart (repo-qualified ids). CI and the real-model workflow install it too. | `bootstrap.py`, `impact.py` |
| Claude Code entry | `sarathi mcp` lets Claude Code start and follow runs in the background; you approve the contract in a dialog. A plugin hook stops the agent from approving its own run. | `mcp_server.py`, `jobs.py`, `guard.py` |
| Secret guard, widened | Secret-looking files are also refused to the research and design stages and the security reviewer, besides the worker's tools and shell, council reviewers and discovery. | `secretfiles.py`, `hooks.py`, `backends.py`, `council.py` |

Decisions taken for this slice (proposed defaults, open to change): Python,
one SQLite file, one repo per run, draft PR as the furthest end state, one cost
cap per run.

## Plugin and assisted mode

| Part | What it does | Where |
| --- | --- | --- |
| Claude Code plugin | The MCP server, `/sarathi:run`, `/sarathi:status`, `/sarathi:here`, `/sarathi:retro`, `/sarathi:lessons`, the stage skills, the reviewer agents and the hooks. Stage prompts are read from the plugin's skills and agents, so the CLI and the plugin share one copy. | `plugin/`, `prompts.py` |
| Assisted mode | `/sarathi:here`: the work stays in the person's own session. Sarathi holds the contract and the Stop-hook gate, requires research and a product review before the session may stop, and records the task as a run. | `here.py` |
| Status line and audit panel | One line on where Sarathi stands for a repo, for Claude Code's status line and the plugin's mod, and the activity rows the audit panel draws. | `livestatus.py`, `plugin/hooks/register.jsx` |

## Learning mode

See [learning mode](learning.md). It has run only in scripted tests in CI.

| Part | What it does | Where |
| --- | --- | --- |
| Retro | After every run, thirteen fixed detectors read the run's record with no model call and queue what went wrong in a local incident queue. | `retro.py` |
| Lessons | Some incidents propose a lesson about the repo. Only lessons the person accepts reach later runs, as quoted notes for the contract writer and the worker. | `lessons.py` |
| Self-fix | `sarathi learn fix` prepares a fix run on a separate clone from a failing repro test, with a seeded contract. Protected code (budget, approval, policy, hooks, verifier, reviewers, learning mode) may not change, and a `learned` pull request is checked by the base branch's guard in CI. | `selffix.py`, `learnguard.py` |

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
- The budget is checked before each attempt (what is left after the reserve
  must cover what the last attempt cost) and by the SDK for worker turns
  and every capped stage (planner, discovery, research, design, council seats,
  security). The SDK checks after a turn, so a turn can go past a call's cap.
  The pool holds back one turn's worth per call ($0.50, or 5% of the cap if
  less) so a call given all that is left still ends inside the run's cap; a turn
  that costs more than that can still overshoot, and the retro flags it as
  `over_cap`. Review checks get what is left of the pool, and one with less than
  $0.10 left is not run. Contract derivation, check refinement and the
  relevance review count toward it but are not capped mid-call.
- The rules planner reads keywords. A business request phrased in code terms
  gets the wrong shape, and a request worded as a question that asks for no
  change is answered read-only and ends `answered` instead of changing code.
  The printed loop shows the shape before any paid step, and a request read as
  a change still stops for your approval of the contract. `--research` and
  `--design` add or drop those stages.
- Per-stage caps are caps, not measurements. No real-model run has used the
  planner, research, design, the security review or the scanners yet, nor the
  reserve, the buffer, the shared pool or `--no-budget`. The $200 default, the
  5% reserve, the $0.10 minimum call and the two-attempt stall guard are a first
  choice, not measured.
- `--budget-buffer` is a `sarathi run` flag only. Runs started from Claude Code
  (`start_run`) have no buffer.
- Caller checks are only as good as the model writes them. In the robot-shop
  demo they are text checks on the call sites; a real end-to-end check would
  start the services. Sarathi enforces that each caller has a check, not that
  the check is strong.
- Call-site detection is pattern-based (routes, URLs, host variables). Callers
  that use a generated client or a message queue are found only through
  crossdep's edges, without line-level call sites.
- crossdep sometimes has two names for one service: v0.2.1 lists robot-shop's
  `load` and `load-gen` apart, and v0.2.3 and later fold them into `load-gen`. When
  both show up, the contract needs a check or a waiver for each name.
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

## Architecture

<p align="center"><img src="images/architecture.svg" alt="How Sarathi is put together: entry points (CLI, Claude Code plugin with MCP server, /sarathi:here assisted mode), the commander running context, loop planner, goal contract, plan council and your approval, then Claude Code working under a guard hook, the verifier, change council, security review and delivery; state outside the repo: crossdep graph, run store and scorecards, learning queue and lessons, budget pool." width="860"></p>

The commander is one class built from mixins, one per part of a run: gathering
context, the loop, the contract, the gates, the budget and the text a run
writes. Everything a run keeps lives outside the repo, under `$SARATHI_HOME`.
See [how it works](how-it-works.md) for a tour.

## Layout

```
src/sarathi/
  cli.py           `sarathi` command
  __main__.py      `python -m sarathi`
  __init__.py      package version
  commander.py     the commander: runs one request from context to delivery and the retro
  gathersteps.py   context before the contract: ticket, discovery, discovery agent, relevance review
  loopsteps.py     the loop: picks stages, runs research and design, records stage effects
  contractsteps.py derives the contract, sends it back once for unchecked callers, adds automatic checks
  gatesteps.py     the change council, the security review and check refinement
  budget.py        the run's one pool, the reserve, the hold-back and the money stops
  runtext.py       the worker's brief, why a run stopped, the pull request's title and body
  stages.py        the loop planner's rules, the stage library and the floor
  contract.py      goal contract schema and validation
  checklint.py     finds checks that can never pass (misplaced regex anchors)
  refine.py        narrows a check that keeps failing while the work is right
  council.py       review council: independent reviewers at the plan and change gates
  scan.py          bandit, gitleaks and semgrep on the changed files, when already installed
  verifier.py      independent checks (commands, files, advisory reviews)
  policy.py        command deny list and protected-path matching
  hooks.py         Stop hook (verifier) and PreToolUse guard
  guard.py         plugin hook: the agent may not approve a run or accept lessons itself
  backends.py      ClaudeBackend (Agent SDK) and FakeBackend (tests, demo)
  prompts.py       stage prompts, read from the plugin's skills and agents
  store.py         SQLite plan graph, costs and progress log
  scorecard.py     the run's scorecard, built from the plan graph and the log
  context.py       repo context (files, README, conventions, test commands)
  ticket.py        GitHub and Jira ticket readers; what a ticket leaves open
  discover.py      finds code, docs, history and services for a ticket, with reasons
  explore.py       the discovery agent: sources, its read-only file tools, guard, answer cleanup
  localtools.py    read-only allowlist per local tool (kubectl, helm, docker, git, gh, aws, ...)
  mcpctx.py        finds MCP servers already set up; judges MCP tools read-only by name
  relevance.py     change and risk reviewers that drop unrelated discovered items
  secretfiles.py   files and lines that never reach a model
  impact.py        callers of changed services, via crossdep; coverage and scope checks
  protect.py       function-level protection (path::name)
  delivery.py      branch, commit, optional draft PR
  bootstrap.py     `sarathi init` and `sarathi refresh`: crossdep, the service map, the Claude Code entry
  config.py        Sarathi's state folder, workspaces, freshness and `git fetch`
  mcp_server.py    `sarathi mcp`: lets Claude Code start and follow runs
  jobs.py          runs started from Claude Code, in the background
  here.py          assisted mode (`/sarathi:here`): the contract and the Stop-hook gate in your session
  livestatus.py    where Sarathi stands for a repo, for the status line and the plugin's mod
  retro.py         learning mode: the retro's detectors and the incident queue
  lessons.py       learning mode: a repo's lessons, proposed and accepted
  selffix.py       learning mode: prepares a self-fix run from a repro test
  learnguard.py    learning mode: the protected list a self-fix may not change
plugin/            the Claude Code plugin: skills, agents, hooks and the status mod
```

## Next

1. **Learned habits.** Partly built: lessons are past corrections, proposed by
   the retro and confirmed by the person before they reach a run. What remains:
   other sources of habits (repo conventions, a rules file, review feedback),
   and a loop planner that learns stage choices from the effect record, which
   today only the retro and lessons read.
2. **Real-model runs of the new parts.** Ticket input, the discovery agent, the
   review council, check refinement, the loop planner, the research, design and
   security stages, the scanners and `--research-web` have tests with scripted
   models only.
3. **Richer plan graph.** Subagents as nodes with their own checks, and
   replanning that edits the graph instead of restarting the attempt.
4. **Stronger caller checks.** Contract templates per edge kind (HTTP route,
   queue topic, shared table) and, where a compose file exists, a check that
   starts the caller and the changed service together.
5. **Wider discovery.** Matching by meaning as well as by words, and MCP tool
   annotations to decide which tools are read-only.
