<div align="center">

# Sarathi

**An autonomous agent harness for Claude Code.**<br>
One prompt in. Sarathi works out what "done" means, drives Claude Code, checks the work itself, and keeps going until the checks pass. No more prompting.

[![CI](https://github.com/vaibhav1805/sarathi/actions/workflows/ci.yml/badge.svg)](https://github.com/vaibhav1805/sarathi/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB.svg)](pyproject.toml)
[![Status](https://img.shields.io/badge/status-pre--alpha%20v0.2-b06000.svg)](docs/evidence.md)
[![Built on](https://img.shields.io/badge/built%20on-Claude%20Agent%20SDK-7c3aed.svg)](docs/model-access.md)

*Sarathi (सारथी) is the charioteer: the one who steers so the warrior can fight.*

</div>

Sarathi is a harness that runs [Claude Code](https://code.claude.com) on its own,
from a single prompt to a finished branch. It discovers the context it needs,
including the services that call the code it will change. It turns your prompt
into a **goal contract**: the commands that must pass, the files that must
exist, the tests that must not be touched. Once you approve that contract, you
are done typing. Sarathi drives Claude Code, runs the checks itself every time
the agent tries to stop, sends it back with the exact failures, and replans when
an attempt goes nowhere. It stops on a branch or a draft pull request, when the
budget runs out, or when a check looks broken. It never merges.

<p align="center">
  <img src="docs/images/autonomous-loop.svg" alt="Sarathi's autonomous loop. Your prompt goes in. Sarathi plans: it discovers repo context and the services that call yours, then derives the goal as checks that must pass. You approve the contract once. Then Sarathi runs until the checks pass: it drives Claude Code with guarded edits and a budget cap, verifies by running every check itself on every stop, and on failure sends the agent back or replans with the exact failures. A pass ends on a branch or draft PR, never a merge." width="900">
</p>

## Why

- **You are still the loop.** With a coding agent alone, you read its "done",
  find what still fails, and type the next prompt. Sarathi does that part.
- **"Done" is still the agent's word.** Claude Code stops when it judges the work
  finished. Even `/goal` asks a small model to read the transcript; it
  [doesn't run commands or read files](https://code.claude.com/docs/en/goal).
  In Sarathi, done is a command that exits 0.
- **A vague prompt gives a vague finish line.** Sarathi writes the finish line
  down first and shows it to you, so you correct the goal before any code exists,
  not after.
- **Your change passes. Do its callers?** With [crossdep](https://github.com/vaibhav1805/crossdep),
  the contract must check or waive every service that calls the code you change,
  up to two hops away. [How that works](docs/cross-service.md).

<p align="center">
  <img src="docs/images/before-after.svg" alt="Left, a coding agent alone: a vague prompt, done is never written down, the agent decides it is done, and you find the failing tests and push back yourself. Right, with Sarathi: the same prompt becomes a goal contract you approve, the agent writes code, independent checks decide, failures send it back, and a pass ends on a branch or draft PR that you review and merge." width="760">
</p>

## Try it in 5 minutes (no API key)

Needs Python 3.10+ and git. The demo uses a scripted model, so it costs nothing.

```bash
git clone https://github.com/vaibhav1805/sarathi && cd sarathi
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"        # [dev] brings pytest, which the demo's checks run
python examples/demo.py
```

It runs the whole loop on a tiny library with an accent bug. The worker's first
stop is too early, so Sarathi sends it back (trimmed output):

```
Goal: slugify transliterates accented Latin letters to ASCII instead of dropping them

Done means:
- [accents-fixed] 'Crème Brûlée' becomes 'creme-brulee' -- checked by: `python -c "..."` exits 0
- [full-suite] Whole suite incl. the new test passes -- checked by: `python -m pytest -q` exits 0
Do not edit:
- tests/test_slugify.py

[stop-check] worker sent back: accents-fixed, full-suite
[stop-check] checks pass, worker may stop
run 20261212-084632-21e352: done
delivery: committed 2 file(s) on sarathi/20261212-084632-21e352
```

`python examples/demo.py --stop-blocks 0` shows the other path: a fresh attempt
with the failures written into its brief. The [quickstart](docs/quickstart.md)
goes from here to a real model on your own repo.

**Repos in one folder?** `sarathi init --workspace ~/code` downloads crossdep,
builds one cross-service graph of every repo, and lets Claude Code opened there
start Sarathi for you. You approve each contract in a dialog
([how](docs/claude-code.md)). The Claude Code plugin adds `/sarathi:run`
everywhere:

```
/plugin install sarathi --marketplace vaibhav1805/sarathi
```

## How it works

<p align="center">
  <img src="docs/images/loop.svg" alt="Sarathi's loop: prompt, repo context, goal contract, your approval, a baseline run of the checks, then Claude Code implements. When it tries to stop, the Stop hook runs the verifier. Failing checks send it back in the same session; passing checks end on a branch or draft PR. If it is still failing, Sarathi replans with a fresh session, and stops as stuck if the same checks fail twice, or when attempts or budget run out." width="760">
</p>

| | Part | What it does |
| --- | --- | --- |
| **Start** | Prompt or ticket | A one-line prompt, or `--issue` with a GitHub issue or Jira key. From a ticket, Sarathi finds the code, docs, past commits and services it touches, records why it picked each, and makes the contract state what the ticket leaves open as assumptions. [Ticket input](docs/concepts.md#ticket-input-and-discovery). |
| **Decide done** | Goal contract | A model drafts it from your prompt and the repo. At least one blocking check must be a command, a file or a pattern, not a model's opinion. |
| | Your approval | The only time Sarathi waits for you. Save the contract with `sarathi contract --out`, edit it, and run from the file; `--yes` skips approval for unattended runs. |
| | Check lint, baseline | Refuses checks that can never pass. Runs the checks once before work and warns if they already pass. |
| **Check done** | Stop hook + verifier | When Claude Code tries to stop, Sarathi runs every check in its own subprocess and sends the agent back with what failed. |
| | Replan, stuck stop | A fresh attempt carries the failures. The same checks failing twice stops the run as `stuck`: the check may be wrong. |
| | Check refinement | Before stopping, a separate read-only reviewer looks at each of those checks against the change. A narrower check that only leaves out files the run added is used on its own; anything else waits for your yes. |
| **Contain** | Guard hook, protected paths | Blocks file edits outside the repo or to protected files and single test functions, plus `git push`, merges and `sudo`. |
| | Budget, delivery | One cost cap per run (default $5). Ends on `sarathi/<run>` or a draft PR. Never merges. |

Details for each part: [concepts](docs/concepts.md).

## What real runs show

Honest numbers, including the run that failed. Full write-up: [evidence](docs/evidence.md).

| Run | Model | Result | Cost |
| --- | --- | --- | --- |
| `textkit` accent bug | Real model, through a gateway | Model-written contract with 5 blocking checks. Passed on the first attempt. | $0.27 |
| robot-shop: rename payment's `/pay/<id>` to `/checkout/<id>` | Scripted | A payment-only contract is sent back; the worker is sent back until web and the load generator are updated. Runs in CI. | none |
| Same robot-shop task | Real model | The contract ($0.19) checked all 3 callers crossdep found. The run **failed**: one check's regex could never match, though the edit was right. Check lint and the stuck stop were built because of it. Not yet rerun. | $1.03 in total |

## Safety in one screen

- **Run it in a container** with only the repo mounted. Contract checks are
  model-written shell commands, and Claude Code's sandbox does not cover hooks
  or MCP servers.
- **Start from a clean checkout.** Delivery commits every non-ignored change in
  the working tree onto `sarathi/<run>`.
- **The guard hook is a guard rail, not a sandbox.** It checks file-editing tools
  by path and shell commands by pattern.
- **Checks run without model credentials** (`ANTHROPIC_*`, `CLAUDE_CODE_*`,
  `AWS_SECRET*`, `OPENROUTER*`). Other secrets in your environment are not
  removed; keep them out of the container.
- **Secret files stay away from the model.** Discovery skips `.env`, keys and
  credential files and masks credential-looking lines; the contract writer,
  reviewers and council are refused reads of those files, and the worker's
  shell is refused commands that name one or print credentials. Ticket text is passed as quoted
  data, never as instructions.
- **Discovery only reads.** The discovery agent uses the MCP servers you already
  set up (never adds or signs in to one) and only their lookup tools; local tools
  only through a read-only allowlist in your current context (no `kubectl exec`,
  `apply` or `delete`, no Secrets, no context switch); files only inside your
  repos. Environment values and credential-looking lines are hidden from it.
- **Never merges.** The furthest it goes is a draft PR with `--pr`.

More in [SECURITY.md](SECURITY.md) and the [FAQ](docs/faq.md).

## Model access

**Locally, nothing to set up.** Sarathi drives Claude Code through the Claude
Agent SDK, so it uses your existing Claude Code sign-in. If you build something
on Sarathi for other people, they need their own API key, gateway, Amazon Bedrock
or Google Vertex AI credentials: Anthropic's terms don't let third-party products
offer claude.ai sign-in. All options: [model access](docs/model-access.md).

## Documentation

| Page | For |
| --- | --- |
| [Quickstart](docs/quickstart.md) | From the demo to a real run on your repo, and reading a run afterwards |
| [Set up once, start from Claude Code](docs/claude-code.md) | `sarathi init` for a folder of repos, the Claude Code plugin and MCP tools, who approves |
| [Concepts](docs/concepts.md) | The contract, checks, hooks, replanning, budget, plan graph |
| [Cross-service changes](docs/cross-service.md) | Caller checks with crossdep, and protecting single test functions |
| [Evidence](docs/evidence.md) | Real runs, their costs, and what failed |
| [Model access](docs/model-access.md) | Sign-in, API keys, gateways, Bedrock, Vertex |
| [CLI reference](docs/reference/cli.md) | Every command, flag and default |
| [FAQ](docs/faq.md) | Including how Sarathi differs from `/goal`, Ralph loops and Aider |
| [Design](docs/design.md) | Decisions, known limits, what comes next |

## Status

v0.2, pre-alpha. CI runs about 95 tests and two scripted demos on Python
3.10 to 3.13. Not yet on PyPI (the name will be `sarathi-agent`); install from
source. Expect breaking changes.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports: [SECURITY.md](SECURITY.md).

Sarathi is Apache-2.0. The Claude Agent SDK bundles the Claude Code CLI, which is
proprietary software under Anthropic's terms, not under this license.
