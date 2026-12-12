<div align="center">

# Sarathi

**An autonomous agent harness for Claude Code.**<br>
One prompt or ticket in. A checked branch out. No prompting in between.

[![CI](https://github.com/vaibhav1805/sarathi/actions/workflows/ci.yml/badge.svg)](https://github.com/vaibhav1805/sarathi/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB.svg)](pyproject.toml)
[![Status](https://img.shields.io/badge/status-pre--alpha%20v0.2-b06000.svg)](docs/evidence.md)
[![Built on](https://img.shields.io/badge/built%20on-Claude%20Agent%20SDK-7c3aed.svg)](docs/model-access.md)

*Sarathi (सारथी) is the charioteer: the one who steers so the warrior can fight.*

</div>

Give Sarathi a prompt, a GitHub issue or a Jira key. It reads the repo and,
with [crossdep](https://github.com/vaibhav1805/crossdep), the services that
call the code it will change. Then it writes down what "done" means as a
**goal contract**: commands that must pass, files that must exist, tests that
must not be touched. You approve that contract once. After that Sarathi drives
Claude Code on its own, runs every check itself each time the agent tries to
stop, and sends it back or replans with the exact failures. It ends on a branch
or draft PR when the checks pass, or stops and tells you why. It never merges.

> **Real run:** in [robot-shop](https://github.com/instana/robot-shop), renaming
> a payment route that 3 other services depend on passed all 12 checks on the
> first attempt, for $0.50. It was the fourth real run; all four cost
> $2.15, failures included. [Evidence](docs/evidence.md)

<p align="center">
  <img src="docs/images/autonomous-loop.svg" alt="Sarathi's autonomous loop. Your prompt or a ticket (GitHub issue, Jira, or from Claude Code) goes in. Sarathi plans: it discovers the code, the services that call it and your connected tools, read-only, then defines done as checks that must pass. You approve once. Then it runs on its own: Claude Code works with guarded edits and a budget cap, and each time it tries to stop, Sarathi runs every check itself and sends it back with the failures. When all checks pass it ends on a branch or draft PR and never merges; otherwise it stops and says why." width="900">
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
- **Bounded by default.** One budget cap per run, a stop when the same checks
  fail twice, and the furthest it goes is a draft PR.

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

It runs the whole loop on a tiny library with an accent bug, in a few seconds.
The worker stops too early once, and Sarathi sends it back (trimmed output; the
cost is the scripted model's fake figure, nothing is billed):

```
Goal: slugify transliterates accented Latin letters to ASCII instead of dropping them

Done means:
- [accents-fixed] 'Crème Brûlée' becomes 'creme-brulee' -- checked by: `python -c "..."` exits 0
- [full-suite] Whole suite incl. the new test passes -- checked by: `python -m pytest -q` exits 0
Do not edit:
- tests/test_slugify.py

run 20261212-102735-07d417: done (cost $0.0500)
=== progress log ===
[stop-check] worker sent back: accents-fixed, full-suite
[stop-check] checks pass, worker may stop
delivery: committed 2 file(s) on sarathi/20261212-102735-07d417
```

`python examples/demo.py --stop-blocks 0` shows the other path: a fresh attempt
with the failures written into its brief. The [quickstart](docs/quickstart.md)
goes from here to a real model on your own repo.

## Start it from Claude Code

```bash
sarathi init --workspace ~/code    # one cross-service graph of every repo in ~/code
```

Open Claude Code in `~/code` and ask it to have Sarathi do a task. You approve
each contract in a dialog, and the run carries on in the background.
`--claude-code plugin` installs the Sarathi plugin instead, with `/sarathi:run`
in every folder; it needs `sarathi` on your `PATH` (`pipx install -e .`). [Setup, modes and who approves](docs/claude-code.md).

## How it works

| | Part | What it does |
| --- | --- | --- |
| **Start** | Prompt or ticket | A prompt, or `--issue` with a GitHub issue or Jira key. What the ticket leaves open goes into the contract as assumptions. |
| | Loop planner | Picks the fewest stages this request needs and says why; evidence during the run can add one. A question gets an answer and no change. [The loop](docs/loop.md). |
| | Discovery agent | Looks things up, read-only, in the MCP servers you already set up, local tools like `kubectl` and `gh`, and other repos in the workspace. Own cap of $0.50. `--no-explore` skips it. |
| **Decide done** | Goal contract | A model drafts it from your prompt and what was found. At least one blocking check must be a command, a file or a pattern, not a model's opinion. |
| | Research, design | For business requests and new features: requirements and open points, then how this repo should make the change. Each has its own cap and `--research`/`--design off`. |
| | Review council | 1 to 3 read-only reviewers (`--council auto`) can add checks or object, before you approve and again before delivery. They never override a failing check. |
| | Your approval | You approve the contract once. Save it with `sarathi contract --out`, edit it, and run from the file; `--yes` skips this for unattended runs. |
| **Check done** | Stop hook + verifier | When Claude Code tries to stop, Sarathi runs every check in its own subprocess and sends the agent back with what failed. |
| | Security review | Every code change, with bandit, gitleaks or semgrep output when already installed. High findings send the work back; the rest go in the PR. |
| | Replan, stuck stop | A fresh attempt carries the failures. The same checks failing twice stops the run as `stuck`, after a reviewer looks at whether a check is wrong. |
| **Contain** | Guard hook, budget | Blocks edits outside the repo or to protected files, `git push`, PR merges and `sudo`. One cost cap per run (default $5). |
| | Delivery | Ends on `sarathi/<run>` or a draft PR. Never merges. |

Ticket input, the discovery agent, the council, the loop planner and the
research, design and security stages have tests with scripted models only; no
real-model run has used them yet. The diagram of every stage
and each part in detail: [concepts](docs/concepts.md).

## What real runs show

Honest numbers, including the runs that failed. Full write-up: [evidence](docs/evidence.md).

| Run | Model | Result | Cost |
| --- | --- | --- | --- |
| `textkit` accent bug | Real model, through a gateway | Model-written contract with 5 blocking checks. Passed on the first attempt. | $0.27 |
| robot-shop: rename payment's `/pay/<id>` to `/checkout/<id>` | Scripted | A payment-only contract is sent back; the worker is sent back until web and the load generator are updated. Runs in CI. | none |
| Same robot-shop task | Real model, through a gateway | **Passed on the first attempt** on the fourth run: the contract checked all 3 callers crossdep found, and the worker passed all 12 checks. The three runs before it failed on Sarathi's own mistakes; check lint, the stuck stop and check refinement came out of them. | $0.50 for the run that passed; $2.15 over all 4 |

These runs came before the discovery agent and the review council existed. Both
are now on by default, so a default run today may cost more than these figures.

## Safety in one screen

- **Run it in a container** with only the repo mounted. Contract checks are
  model-written shell commands, and Claude Code's sandbox does not cover hooks
  or MCP servers.
- **Start from a clean checkout.** Delivery commits every non-ignored change in
  the working tree onto `sarathi/<run>`.
- **The guard hook is a guard rail, not a sandbox.** It checks file-editing tools
  by path and shell commands by pattern.
- **Discovery only reads, with your credentials.** It uses lookup tools of MCP
  servers you already set up and a read-only allowlist of local commands, and
  masks credential-looking lines before the model sees them. `--no-explore`
  turns it off.
- **Never merges.** The furthest it goes is a draft PR with `--pr`.

More in [SECURITY.md](SECURITY.md) and the [FAQ](docs/faq.md).

## Model access

Locally, nothing to set up: Sarathi drives Claude Code through the Claude Agent
SDK, so it uses your Claude Code sign-in. A product built on Sarathi needs its
users' own API key, gateway, Amazon Bedrock or Google Vertex AI credentials.
[Model access](docs/model-access.md).

## Documentation

| Page | For |
| --- | --- |
| [Quickstart](docs/quickstart.md) | From the demo to a real run on your repo, from a ticket, and reading a run afterwards |
| [Start from Claude Code](docs/claude-code.md) | `sarathi init` for a folder of repos, the plugin and MCP tools, who approves |
| [Concepts](docs/concepts.md) | The contract, discovery, checks, hooks, replanning, budget, plan graph |
| [The loop](docs/loop.md) | How a run picks its stages, the floor, research, design and the security review |
| [Review council](docs/council.md) | Reviewers at the plan and change gates |
| [Cross-service changes](docs/cross-service.md) | Caller checks with crossdep, and protecting single test functions |
| [Evidence](docs/evidence.md) | Real runs, their costs, and what failed |
| [Model access](docs/model-access.md) | Sign-in, API keys, gateways, Bedrock, Vertex |
| [CLI reference](docs/reference/cli.md) | Every command, flag and default |
| [FAQ](docs/faq.md) | Including how Sarathi differs from `/goal`, Ralph loops and Aider |
| [Design](docs/design.md) | Decisions, known limits, what comes next |

## Status

v0.2, pre-alpha. CI runs about 310 tests on Python 3.10 to 3.13, plus the
scripted demos and `sarathi discover`. Not yet on PyPI (the name will be
`sarathi-agent`); install from source. Expect breaking changes.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports: [SECURITY.md](SECURITY.md).

Sarathi is Apache-2.0. The Claude Agent SDK bundles the Claude Code CLI, which is
proprietary software under Anthropic's terms, not under this license.
