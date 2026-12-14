<div align="center">

# Sarathi

**The control plane for your coding agent.**<br>
Your agent says it's done. Sarathi checks.

[![CI](https://github.com/vaibhav1805/sarathi/actions/workflows/ci.yml/badge.svg)](https://github.com/vaibhav1805/sarathi/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB.svg)](pyproject.toml)
[![Status](https://img.shields.io/badge/status-pre--alpha%20v0.2-b06000.svg)](docs/evidence.md)
[![Built on](https://img.shields.io/badge/built%20on-Claude%20Agent%20SDK-7c3aed.svg)](docs/model-access.md)

*Sarathi (सारथी) is the charioteer: the one who steers so the warrior can fight.*

Pre-alpha. Works with Claude Code today.

</div>

You give Sarathi one request: a bug, a ticket, a change that touches other
services, or a business ask like "let returning customers get 10% off their
cart". It turns that into **checks you approve once** and lets Claude Code work.
Each time the agent tries to stop, **Sarathi runs the checks itself**. It ends
on a branch or draft PR and never merges.

<p align="center">
  <img src="docs/images/hero.svg" alt="How Sarathi works, as a loop. Your request goes in: a prompt, a ticket, or a request from Claude Code. Sarathi picks only the stages this request needs. It writes a goal contract, the checks that define done, and you approve it once. Claude Code then works, with guarded edits and a budget cap. Each time the work tries to stop, Sarathi runs the checks itself, not on the agent's word, and sends any failures back. When all checks pass, a security review runs, as it does on every code change, and the run ends on a branch or a draft pull request for you to review. Sarathi never merges. Afterwards a free retro, with no model call, proposes lessons, and only the lessons you accept are used by the next run in this repo." width="800">
</p>

## Why

- **Today, you're the loop.** A coding agent stops when it thinks it's
  finished. You read its "done", find what fails, and prompt again. Sarathi
  takes that job.
- **"Done" should be a fact, not the agent's word.** The checks are written
  and shown to you before any code changes. The agent can't talk its way past
  a failing check.
- **One pipeline doesn't fit every request.** A one-line fix needs no design. A
  business ask needs requirements first. Sarathi picks the steps each request
  needs and tells you why.
- **It should get better at your repo.** Every finished run ends with a free look back.
  What it learns is used only once you accept it.

## What you get

- **Checks you approve before any code changes.** A goal contract: commands
  that must pass, files that must exist, tests that must not be touched.
  [Concepts](docs/concepts.md#goal-contract)
- **Independent verification.** Every time Claude Code tries to stop, Sarathi
  runs every check and sends back what failed.
  [How it works](docs/how-it-works.md)
- **Only the steps a request needs.** Research, design and discovery run only
  when the request calls for them. Contract, verification, security review and
  a cost cap run on every code change unless you turn one off. [The loop](docs/loop.md)
- **Callers count too.** With [crossdep](https://github.com/vaibhav1805/crossdep),
  every service that calls the code you change must be checked or waived.
  [Cross-service changes](docs/cross-service.md)
- **Reviewers and a security review.** Read-only reviewers can add checks or
  object, never wave a failing check through. High security findings send the
  work back. [Review council](docs/council.md)
- **Learning mode, with your say.** A free retro after every run. Lessons for
  your repo apply only after you accept them, and guarded self-fixes never touch
  protected code. [Learning mode](docs/learning.md)
- **Bounded.** One budget per run (default $200), a stop when attempts stop
  improving, and the furthest it goes is a draft PR. [Budget](docs/budget.md)

## Install

Needs Python 3.10+ and git. Sarathi isn't on PyPI yet, so install from source.
(Don't run `pip install sarathi`: that name on PyPI is an unrelated project.)

```bash
git clone https://github.com/vaibhav1805/sarathi && cd sarathi
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"     # [dev] adds pytest, which the demo's checks run
sarathi --version
```

For a real run you need Claude Code signed in, or an API key, gateway, Bedrock
or Vertex credentials. [Model access](docs/model-access.md).

## Try it in a minute (no API key)

The demo uses a scripted model, so it costs nothing and takes a few seconds.

```bash
python examples/demo.py
```

It fixes an accent bug in a tiny library. It prints the steps it picked, the
checks that define done, and then the work: the agent tries to stop too early,
and Sarathi sends it back (trimmed; the cost is the scripted model's fake
figure):

```
Loop for this code change (rules planner):
  + contract: every code change needs a checkable definition of done (floor)
  + verify: Sarathi, not the worker, decides done (floor)
  + security: every code change gets a security review before delivery (floor)
  - design: a change this specific needs no separate design (rules)
Goal: slugify transliterates accented Latin letters to ASCII instead of dropping them

Done means:
- [accents-fixed] 'Crème Brûlée' becomes 'creme-brulee' -- checked by: `python -c "..."` exits 0
- [full-suite] Whole suite incl. the new test passes -- checked by: `python -m pytest -q` exits 0
Do not edit:
- tests/test_slugify.py

[stop-check] worker sent back: accents-fixed, full-suite
[stop-check] checks pass, worker may stop
security review (change gate, 1 seat):
  security: approves. nothing in this lens blocks
run 20261214-063808-c2b68c: done (cost $0.0600)
delivery: committed 2 file(s) on sarathi/20261214-063808-c2b68c
```

Then try a business request, also offline:

```bash
python examples/business_demo.py
```

Sarathi notices what the request left open, sends back a contract that
ignores it, and asks for stated assumptions:

```
Left open by the request:
- Who counts as returning: one past order, or more?
- Does the discount stack with coupons?
contract sent back: the request leaves these open and the contract states no assumptions about them ...
Assumptions:
- A returning customer is anyone with at least one order in shop.orders
- The discount does not stack with coupons; this shop has no coupons yet
```

## Use it on your repo

Start from a clean checkout, ideally in a container with only the repo
mounted ([why](#safety)).

```bash
cd ~/code/my-repo
sarathi run "slugify drops accented letters; transliterate them instead"
```

Sarathi shows the steps and the contract, waits for your yes, then works until
the checks pass or it stops and says why. Some common commands:

| Command | What it does |
| --- | --- |
| `sarathi run "<request>"` | Plan, write the contract, ask you, work, verify, review, deliver |
| `sarathi run --issue <url or key>` | Start from a GitHub or Jira ticket |
| `sarathi run "<request>" --pr` | End on a draft PR instead of a branch |
| `sarathi contract "<request>" --out c.json` | Only write the contract. Edit it, then `sarathi run --contract c.json` |
| `sarathi verify c.json` | Run a contract's checks yourself, no model |
| `sarathi show [run-id]` | List runs, or show one run's plan graph and scorecard |
| `sarathi retro <run-id>` | What went wrong in a run (free, no model) |
| `sarathi lessons` | This repo's proposed lessons; `sarathi lessons accept <id>` to use one |

Every command and flag: [CLI reference](docs/reference/cli.md). A guided first
real run: [quickstart](docs/quickstart.md).

## Use it from Claude Code

Set up a folder of repos once. This builds one cross-service map of every repo
in it and lets Claude Code hand tasks to Sarathi:

```bash
sarathi init --workspace ~/code
```

Then open Claude Code in `~/code` and ask it to have Sarathi do a task. You
approve each contract in a dialog, and the run carries on in the background.

For slash commands in every folder, install the plugin. It needs `sarathi` on
your `PATH` (`pipx install -e .` from your clone). Inside Claude Code:

```
/plugin install sarathi --marketplace vaibhav1805/sarathi
```

With Claude Code older than 2.1.275, from a shell:
`claude plugin marketplace add vaibhav1805/sarathi`, then
`claude plugin install sarathi@sarathi`.

| Command | What it does |
| --- | --- |
| `/sarathi:run <task>` | A full Sarathi run in the background |
| `/sarathi:here <task>` | Assisted mode: your own session does the work, held to a contract you approve |
| `/sarathi:status [job]` | Where a run stands |
| `/sarathi:retro [run]` | The retro of a run |
| `/sarathi:lessons` | This repo's lessons (accepting one stays yours) |

[Setup, modes and who approves](docs/claude-code.md).

## What real runs show

Honest numbers, including the runs that failed.

| Run | Result | Cost |
| --- | --- | --- |
| `textkit` accent bug, real model | Model-written contract with 5 blocking checks. Passed on the first attempt | $0.27 |
| robot-shop: rename a payment route 3 other services call, real model | Passed all 12 checks on attempt 1, on the 4th real run. The first 3 failed on Sarathi's own bugs, since fixed | $0.50 ($2.15 for all 4) |

These runs came before the loop planner, discovery, the review council,
research, design, the security review and learning mode. Those are tested with
scripted models only, and a default run today makes more model calls, so its
real cost hasn't been measured. Costs are SDK estimates.
[Evidence](docs/evidence.md).

## Safety

- **Run it in a container** with only the repo mounted. Contract checks are
  model-written shell commands, and Claude Code's sandbox doesn't cover hooks
  or MCP servers.
- **Start from a clean checkout.** Delivery commits every non-ignored change in
  the working tree.
- **The guard hook is a guard rail, not a sandbox.** It checks edits by path
  and shell commands by pattern.
- **Secret-looking files stay away from models**, such as `.env` or `*.pem`.
  Discovery only reads, and research reaches the web only with
  `--research-web`.
- **It never merges.** The furthest it goes is a draft PR with `--pr`.

More in [SECURITY.md](SECURITY.md) and the [FAQ](docs/faq.md).

## Documentation

Start at the [docs home](docs/README.md). The most-read pages:

- [Quickstart](docs/quickstart.md): from the demo to a real run on your repo
- [How it works](docs/how-it-works.md): the steps, the floor, the pieces
- [Start from Claude Code](docs/claude-code.md): `init`, the plugin, assisted mode
- [Learning mode](docs/learning.md): retro, lessons, guarded self-fixes
- [FAQ](docs/faq.md): including how Sarathi differs from `/goal`, Ralph loops and Aider
- [CLI reference](docs/reference/cli.md): every command, flag and default

## Status

v0.2, pre-alpha. Expect breaking changes. CI runs about 530 offline tests on
Python 3.10 to 3.13, the scripted robot-shop demo with real crossdep, the
business demo, and a setup job. Not on PyPI yet (the name will be
`sarathi-agent`).

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports: [SECURITY.md](SECURITY.md).

Sarathi is Apache-2.0. The Claude Agent SDK bundles the Claude Code CLI, which is
proprietary software under Anthropic's terms, not under this license.
