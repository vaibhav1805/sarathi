# How it works

A one-page tour: what a run does, which parts always run, which run only when
a request needs them, and how the pieces fit together. Each part links to the
page with the detail.

**On this page:** [A run, step by step](#a-run-step-by-step) · [Always, for a code change](#always-for-a-code-change) · [Only when the request needs it](#only-when-the-request-needs-it) · [Different requests, different runs](#different-requests-different-runs) · [How it ends](#how-it-ends) · [The pieces](#the-pieces)

## A run, step by step

1. **Read the request.** A prompt, a GitHub or Jira ticket (`--issue`), or a
   task started from Claude Code.
2. **Pick the stages.** Before any paid step, the loop planner prints each
   stage it picked and why. `--loop auto` (the default) makes one small model
   call capped at $0.10, and uses free keyword rules if that call fails; `--loop rules`
   uses only the rules; `--loop full` runs every stage. [The loop](loop.md).
3. **Look around, if needed.** Read-only discovery, research and design run
   only when the request calls for them.
4. **Write the goal contract.** A model drafts the checks that define done:
   commands that must pass, files that must exist, tests that must not be
   touched. Reviewers may add checks. [Concepts](concepts.md#goal-contract).
5. **You approve, once.** Or save it with `sarathi contract --out`, edit it,
   and run from the file.
6. **Claude Code works.** A guard hook blocks edits outside the repo or to
   protected files, `git push`, PR merges and `sudo`.
7. **Sarathi checks.** Each time the agent tries to stop, Sarathi runs every
   check itself, in its own subprocess, and sends back what failed.
8. **Review and deliver.** A security review reads the change, then the run
   ends on a `sarathi/<run>` branch or a draft PR. It never merges.
9. **Look back.** When the run finishes, a free retro lists what went wrong and proposes lessons for
   next time. [Learning mode](learning.md).

## Always, for a code change

These are the floor: no planner can drop them. Only your own flags can (`--security off`, `--no-budget`).

| Part | What it does |
| --- | --- |
| Goal contract | Drafted from your request and what was found. At least one blocking check must be a command, a file or a pattern, not a model's opinion. A linter and a command policy check it before you see it |
| Your approval | Once, before any code changes. `--yes` skips it for unattended runs |
| Work, then independent verify | Claude Code works under the guard hook. When it tries to stop, Sarathi runs every check and sends it back with what failed. A fresh attempt carries the failures; the same checks failing twice stops the run as `stuck` |
| Security review | Reads the change, with bandit, gitleaks or semgrep output when they are installed. High or critical findings send the work back, at most twice; the rest go in the PR description |
| Budget cap | One pool per run (`--budget`, default $200). Every stage spends from it. [Budget and scorecard](budget.md) |
| Delivery | A commit on `sarathi/<run>`, or a draft PR with `--pr`. Never a merge |

## Only when the request needs it

| Part | When |
| --- | --- |
| Discovery | A ticket, a business request, or a request that names no code. Read-only lookups in your MCP servers, local tools like `kubectl` and `gh`, and the other repos in the workspace. [Concepts](concepts.md#ticket-input-and-discovery) |
| Research and design | Business requests and new features: requirements and open points, then how this repo should make the change. [The loop](loop.md#business-requests) |
| Caller checks | When [crossdep](https://github.com/vaibhav1805/crossdep) finds services that call the changed code: each must be checked or waived. [Cross-service changes](cross-service.md) |
| Review council | Read-only reviewers (scope, tests, impact, security; plus product at the change gate when research listed requirements) before you approve and again before delivery. They can add checks or object, never override a failing check. [Review council](council.md) |

Evidence during a run can add a stage: callers found add the impact reviewer,
and a failed attempt adds design once.

## Different requests, different runs

<p align="center">
  <img src="images/loop-shapes.svg" alt="The loop planner picks the fewest stages each request needs. A code change, 'Rename payment's /pay/&lt;id&gt; route to /checkout/&lt;id&gt;', names the route, so it skips explore, research and design. It runs a contract checking the 3 callers crossdep found, a plan council with the impact seat, your approval, work, verify, a change council with the impact seat and a security review, ending on a branch or draft PR. A business request, 'Let returning customers get 10% off their cart', runs explore, research, design, a contract with assumptions for the open points, then the same path with scope seats instead of impact seats. Contract, work, verify and security are the floor for every code change, with a cost cap. During a run, callers found add the impact seat, a failed attempt adds design once, and high security findings send the work back, at most 2 rounds, then the run stops as stuck." width="760">
</p>

- **A bug fix or a named change** gets the floor and little else.
- **A cross-service change** adds caller checks and the impact reviewer.
- **A business request** adds discovery, research and design first. Where the
  request leaves something open, the contract must state an assumption, or it
  is sent back.
- **A question** (an analysis request) ends `answered` after research, with no
  code change.

## How it ends

| Status | Meaning |
| --- | --- |
| `done` | Every blocking check passed and the security review cleared it. Delivered on a branch or draft PR |
| `answered` | An analysis request, answered without a code change |
| `stuck` | The same checks failed twice, attempts stopped improving, or high security findings came back after 2 rounds |
| `failed` | Attempts ran out (`--max-attempts`, default 3), the contract could not be written, or the run crashed |
| `over_budget` | The pool couldn't pay for the next step. The change stays in the working tree |
| `council_blocked` | A reviewer blocked the contract before any code changed |
| `cancelled` | You rejected the contract |
| `stopped` | Interrupted, or a usage or rate limit was hit. After a limit, the approved contract is saved so you can rerun with `--contract` |

Every run that finishes, and every crash, gets a retro. `sarathi show <run>` prints the run's plan graph and
[scorecard](budget.md#scorecard).

## The pieces

<p align="center">
  <img src="images/architecture.svg" alt="How Sarathi is put together. Three ways in. The CLI, sarathi run with a prompt or --issue for a GitHub or Jira ticket, and the Claude Code plugin, /sarathi:run through the MCP server as a background job, both start the commander, which owns one run from start to end. Its first row plans: context (repo facts, the ticket, MCP tools and callers), the loop planner, the goal contract with checks and protected paths, the plan council, and your approval. Its second row runs: Claude Code works through the Claude Agent SDK with a guard hook on every tool call; when the work tries to stop the verifier runs every check itself and sends failures back; then the change council reads the diff, the security review runs a reviewer plus local scanners, and delivery commits on a branch or opens a draft pull request, never merging. The third way in, /sarathi:here, is assisted mode: your own Claude Code session does the work and the plugin's hooks add the same guard and checks. State lives outside your repo: the crossdep graph of who calls what, the run store with plan graphs, events and scorecards, the learning queue and lessons, and the budget pool that caps every model call." width="860">
</p>

All state lives outside your repo, under `$SARATHI_HOME` (by default
`~/.local/state/sarathi`). The module-by-module layout is in
[design](design.md#layout).
