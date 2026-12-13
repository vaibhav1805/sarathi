<div align="center">

# Sarathi

**An autonomous agent harness for Claude Code.**<br>
One prompt or ticket in. Only the stages it needs. Done when the checks pass, not when the agent says so.

[![CI](https://github.com/vaibhav1805/sarathi/actions/workflows/ci.yml/badge.svg)](https://github.com/vaibhav1805/sarathi/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB.svg)](pyproject.toml)
[![Status](https://img.shields.io/badge/status-pre--alpha%20v0.2-b06000.svg)](docs/evidence.md)
[![Built on](https://img.shields.io/badge/built%20on-Claude%20Agent%20SDK-7c3aed.svg)](docs/model-access.md)

*Sarathi (सारथी) is the charioteer: the one who steers so the warrior can fight.*

Pre-alpha. Not on PyPI yet: install from source.

</div>

Give Sarathi a request: a bug, a cross-service change, or a business
ask like "let returning customers get 10% off their cart". Before any paid step
it picks the fewest stages that request needs and says why.

- **A bug fix or a named change** gets the fixed floor every code change keeps: a
  **goal contract** you approve (commands that must pass, files that must exist,
  tests that must not be touched), Claude Code doing the work, an independent
  check that Sarathi runs itself each time the agent tries to stop, a security
  review, and a cost cap.
- **A cross-service change** adds caller checks: with
  [crossdep](https://github.com/vaibhav1805/crossdep), every service that calls
  the changed code must be checked or waived.
- **A business request** adds discovery, research and design first; the
  contract states assumptions for what the request left open.

A run ends on a branch or draft PR, or stops and says why. It never
merges. [How a run picks its stages](docs/loop.md).

> **Real run (v0.2, before the self-shaping loop):** in
> [robot-shop](https://github.com/instana/robot-shop), renaming a payment route
> that 3 other services depend on passed all 12 checks on the first attempt, for
> $0.50 (SDK estimate). It was the fourth robot-shop run with a real model; the
> four robot-shop runs cost $2.15 in all, failures included.
> [Evidence](docs/evidence.md), and [what has only run with scripted models](#what-real-runs-show).

<p align="center">
  <img src="docs/images/autonomous-loop.svg" alt="Sarathi's autonomous loop. Your prompt or ticket (GitHub, Jira, or from Claude Code) goes in. Sarathi picks only the stages this request needs. It looks around read-only (code, callers, tools; research and design when needed). It defines done as checks. You approve once. Claude Code works with guarded edits and a budget cap. On every stop, Sarathi runs every check itself and sends failures back, then a security review checks the change. When all pass it ends on a branch or draft PR, never merging; otherwise it stops and says why." width="960">
</p>

## Why

- **You're still the loop.** With a coding agent alone, you read its "done",
  find what fails and prompt again. Sarathi does that part.
- **One pipeline doesn't fit every request.** A one-line fix needs no design. A business ask needs requirements before code.
  Sarathi picks the stages for each request and says why. Code changes always
  keep the floor: contract, independent verify, security review, cost cap.
- **"Done" shouldn't be the agent's word.** Claude Code stops when it thinks it's
  finished, and `/goal` has a small model read the transcript; it
  [doesn't run commands or read files](https://code.claude.com/docs/en/goal).
  Other tools, such as Aider, can run your tests. Sarathi writes the checks
  itself, shows them to you before any code changes, and makes them cover callers.
- **Your change passes. Do its callers?** With crossdep, every caller up to two
  hops away must be checked or waived. [How that works](docs/cross-service.md).
- **Bounded.** One cost cap per run, a stop when the same checks fail twice, high
  security findings sent back at most twice, and the furthest it goes is a draft PR.

## Try it in 5 minutes (no API key)

Needs Python 3.10+ and git. The demo uses a scripted model, so it costs nothing.

```bash
git clone https://github.com/vaibhav1805/sarathi && cd sarathi
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"        # [dev] brings pytest, which the demo's checks run
python examples/demo.py
```

It fixes an accent bug in a tiny library, in a few seconds. The first thing it
prints is the loop it picked; the worker then stops too early once, and Sarathi
sends it back (trimmed output; the cost is the scripted model's fake figure,
nothing is billed):

```
Loop for this code change (rules planner):
  + explore: the request names no file, route or service, so what is set up around the repo may matter (rules)
  + contract: every code change needs a checkable definition of done (floor)
  + work: the worker makes the change (floor)
  + verify: Sarathi, not the worker, decides done (floor)
  + security: every code change gets a security review before delivery (floor)
  - design: a change this specific needs no separate design (rules)
Goal: slugify transliterates accented Latin letters to ASCII instead of dropping them

Done means:
- [accents-fixed] 'Crème Brûlée' becomes 'creme-brulee' -- checked by: `python -c "..."` exits 0
- [full-suite] Whole suite incl. the new test passes -- checked by: `python -m pytest -q` exits 0
...
[stop-check] worker sent back: accents-fixed, full-suite
[stop-check] checks pass, worker may stop
security review (change gate, 1 seat):
  security: approves. nothing in this lens blocks
run 20261212-123820-554758: done (cost $0.0600)
delivery: committed 2 file(s) on sarathi/20261212-123820-554758
```

`python examples/business_demo.py` (offline, about a second): a business request
gets research, design and a contract with assumptions for what it left open (its
$0.020 stage costs are fake too). The [quickstart](docs/quickstart.md)
goes from here to a real model on your own repo.

## Start it from Claude Code

```bash
sarathi init --workspace ~/code    # one cross-service graph of every repo in ~/code
```

Open Claude Code in `~/code` and ask it to have Sarathi do a task. You approve
each contract in a dialog, and the run carries on in the background. `--claude-code plugin` installs
the Sarathi plugin instead, with `/sarathi:run` in every folder; it needs
`sarathi` on your `PATH` (`pipx install -e .` from your clone).
[Setup, modes and who approves](docs/claude-code.md).

## How it works

<p align="center">
  <img src="docs/images/loop-shapes.svg" alt="The loop planner picks the fewest stages each request needs. A code change, 'Rename payment's /pay/&lt;id&gt; route to /checkout/&lt;id&gt;', names the route, so it skips explore, research and design. It runs a contract checking the 3 callers crossdep found, a plan council with the impact seat, your approval, work, verify, a change council with the impact seat and a security review, ending on a branch or draft PR. A business request, 'Let returning customers get 10% off their cart', runs explore, research, design, a contract with assumptions for the open points, then the same path with scope seats instead of impact seats. Contract, work, verify and security are the floor for every code change, with a cost cap. During a run, callers found add the impact seat, a failed attempt adds design once, and high security findings send the work back, at most 2 rounds, then the run stops as stuck." width="760">
</p>

Before any paid step, the loop planner prints each stage with its reason.
`--loop auto` (default) makes one small model call, capped at $0.10, and falls
back to free keyword rules (`--loop rules`); `--loop full` runs every stage.

**Always, for a code change:**

| Part | What it does |
| --- | --- |
| Goal contract | A model drafts it from your request and what was found. At least one blocking check must be a command, a file or a pattern, not a model's opinion. |
| Your approval | You approve the contract once. Save it with `sarathi contract --out`, edit it, and run from the file; `--yes` skips this for unattended runs. |
| Work, then independent verify | Claude Code works with a guard hook that blocks edits outside the repo or to protected files, `git push`, PR merges and `sudo`. When it tries to stop, Sarathi runs every check in its own subprocess and sends it back with what failed. A fresh attempt carries the failures; the same checks failing twice stops the run as `stuck`. |
| Security review | Reads the change, with bandit, gitleaks or semgrep output when already installed. High or critical findings send the work back, at most twice; the rest go in the PR description. |
| Budget cap | One cost cap per run (`--budget`, default $5). The planner, discovery, research, design and each security round also have their own smaller caps inside it, as shares of the budget. A reserve keeps the security review affordable, and `--budget-buffer` lets a run finish work it already started. Each run keeps a [scorecard](docs/concepts.md#scorecard). |
| Delivery | Ends on `sarathi/<run>` or a draft PR. Never merges. |

**Only when the request needs it:**

| Part | When |
| --- | --- |
| Discovery | A ticket, a business request, or a request that names no code: read-only lookups in your MCP servers, local tools like `kubectl` and `gh`, and the other repos in the workspace. |
| Research, design | Business requests and new features: requirements and open points, then how this repo should make the change. |
| Review council | Seats chosen by the planner, plus any the contract's risk adds; a trivial change skips the plan gate and a local one the change gate. Read-only reviewers before you approve and again before delivery can add checks or object, never override a failing check. [Review council](docs/council.md). |

Evidence during a run can add a stage: callers found add the impact reviewer,
and a failed attempt adds design once. Flags and the full rules are in
[the loop](docs/loop.md); every part in detail is in [concepts](docs/concepts.md).

## What real runs show

Honest numbers, including the runs that failed. Full write-up: [evidence](docs/evidence.md).

| Run | Model | Result | Cost |
| --- | --- | --- | --- |
| `textkit` accent bug | Real model, through a gateway | Model-written contract with 5 blocking checks. Passed on the first attempt. | $0.27 |
| robot-shop: rename payment's `/pay/<id>` to `/checkout/<id>` | Scripted | A payment-only contract is sent back; the worker is sent back until web and the load generator are updated. Runs in CI. | none |
| Same robot-shop task | Real model, through a gateway | **Passed on the first attempt** on the fourth run: the contract checked all 3 callers crossdep found, and the worker passed all 12 checks. The three runs before it failed on Sarathi's own mistakes; check lint, the stuck stop and check refinement came out of them. | $0.50 for the run that passed; $2.15 over all 4 |

All real runs came before ticket input, discovery, the review council and the
self-shaping loop (planner, research, design, security review, scanners); those,
and check refinement, are tested with scripted models only. A default run today
makes more model calls, and their real cost hasn't been measured (the per-stage
figures are caps). Costs are SDK estimates.

There is no measured comparison with Claude Code alone yet. `sarathi bench`
runs the same tasks through Claude Code alone, contract + verifier, and full
Sarathi, graded by hidden answer keys; it has only run with scripted models, so
it has no result to report. [The bench](docs/bench.md) has the tasks, the
metrics and the pass bar written before any real run.

## Safety in one screen

- **Run it in a container** with only the repo mounted. Contract checks are
  model-written shell commands, and Claude Code's sandbox does not cover hooks
  or MCP servers.
- **Start from a clean checkout.** Delivery commits every non-ignored change in
  the working tree onto `sarathi/<run>`.
- **The guard hook is a guard rail, not a sandbox.** It checks file-editing tools
  by path and shell commands by pattern.
- **Secret-looking files stay away from models.** Reads of files such as `.env`
  or `*.pem` are refused for the worker's tools and shell, the reviewers,
  discovery, research, design and the security reviewer.
- **Discovery only reads, with your credentials.** It uses lookup tools of MCP
  servers you already set up and a read-only allowlist of local commands, and
  masks credential-looking lines before the model sees them. `--no-explore`
  turns it off. Research reaches the web only with `--research-web`.
- **Never merges.** The furthest it goes is a draft PR with `--pr`.

More in [SECURITY.md](SECURITY.md) and the [FAQ](docs/faq.md).

## Model access

Locally, Sarathi uses your Claude Code sign-in through the Claude Agent SDK. A
product built on Sarathi needs its users' own API key, gateway, Amazon Bedrock or
Google Vertex AI credentials. [Model access](docs/model-access.md).

## Documentation

| Page | For |
| --- | --- |
| [Quickstart](docs/quickstart.md) | From the demo to a real run on your repo, tickets, and reading a run afterwards |
| [Start from Claude Code](docs/claude-code.md) | `sarathi init` for a folder of repos, the plugin and MCP tools, who approves, keeping the graph fresh |
| [The loop](docs/loop.md) | How a run picks its stages, the floor, research, design and the security review |
| [Concepts](docs/concepts.md) | The contract, discovery, checks, hooks, replanning, budget, plan graph |
| [Review council](docs/council.md) | Reviewers at the plan and change gates |
| [Cross-service changes](docs/cross-service.md) | Caller checks with crossdep, and protecting single test functions |
| [Evidence](docs/evidence.md) | Real runs, their costs, and what failed |
| [The bench](docs/bench.md) | Claude Code alone against Sarathi on tasks with hidden answer keys: task format, arms, metrics, pass bar. Scripted runs only so far |
| [Model access](docs/model-access.md) | Sign-in, API keys, gateways, Bedrock, Vertex |
| [CLI reference](docs/reference/cli.md) | Every command, flag and default |
| [FAQ](docs/faq.md) | Including how Sarathi differs from `/goal`, Ralph loops and Aider |
| [Design](docs/design.md) | Decisions, known limits, what comes next |

## Status

v0.2, pre-alpha. CI runs about 310 offline tests on Python 3.10 to 3.13, the
scripted robot-shop demo with real crossdep, the business demo, and a setup job
(`init` downloads crossdep, then `refresh` and an MCP handshake). Not yet on PyPI
(the name will be `sarathi-agent`); install from source. Expect breaking changes.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports: [SECURITY.md](SECURITY.md).

Sarathi is Apache-2.0. The Claude Agent SDK bundles the Claude Code CLI, which is
proprietary software under Anthropic's terms, not under this license.
