# Quickstart

From a free scripted demo to a real autonomous run on your own repo.

**On this page:** [Install](#install) · [Watch the loop with no key](#watch-the-loop-with-no-key) · [Run it on your repo](#run-it-on-your-repo) · [Set up a folder of repos](#set-up-a-folder-of-repos) · [Read a run afterwards](#read-a-run-afterwards) · [Contract first, code second](#contract-first-code-second)

## Install

Needs Python 3.10+ and git. Sarathi is not on PyPI yet (the name will be
`sarathi-agent`), so install from source:

```bash
git clone https://github.com/vaibhav1805/sarathi && cd sarathi
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
sarathi --version            # sarathi 0.2.0
```

Install with `[dev]` for the demo. Its contract runs `python -m pytest`, and
without pytest every attempt fails the same way, so the run ends as `stuck`.

## Watch the loop with no key

```bash
python examples/demo.py
```

The demo copies `examples/sample-repo`, a tiny slugify library whose slugs drop
accented letters, into a temporary folder. A scripted model plays both the
contract writer and the worker, so nothing is billed (the `$0.05` it prints is
the scripted model's fake figure). The first line, `explore: 0 items`, is the
discovery agent finding nothing to look at in the temporary folder. What
happens:

1. Sarathi derives a contract: the existing tests still pass, a regression test
   for accents exists, `'Crème Brûlée'` becomes `'creme-brulee'`, the whole suite
   passes, and `tests/test_slugify.py` must not be edited.
2. Sarathi runs the checks once before any work. They fail, as they should; the
   plan graph marks that step `done` because it ran.
3. The worker stops after a half fix. The Stop hook runs the checks and sends it
   back: `worker sent back: accents-fixed, full-suite`.
4. The second stop passes, and Sarathi commits on `sarathi/<run>`.

To see a replan instead of a send-back, turn the Stop hook's send-backs off:

```bash
python examples/demo.py --stop-blocks 0
```

```
[stop-check] worker stopped with failing checks: accents-fixed, full-suite
[replan] new attempt with fresh context; failing: accents-fixed, full-suite
[stop-check] checks pass, worker may stop
[run] finished: done
```

`--stop-blocks` is a demo flag. In `sarathi run`, the Stop hook sends the worker
back up to 3 times per attempt.

## Run it on your repo

> **Before the first real run:** use a disposable container with only the repo
> mounted, and start from a clean checkout. Contract checks are shell commands
> a model wrote, and delivery commits every non-ignored change in the working
> tree. See [Safety](../README.md#safety-in-one-screen).

Sarathi uses the Claude Code sign-in you already have
([other options](model-access.md)). Then:

```bash
cd path/to/your/repo
sarathi run "slugs break for accented titles, fix it" --budget 2
```

What you will see:

1. Before the contract, the discovery agent looks around read-only (your MCP
   servers, local tools such as `git`, `gh` or `kubectl`) and the review council
   may check the draft. `--no-explore` and `--council off` skip them.
2. The contract, then `Run the worker against this contract? [y/N]`. Without a
   terminal, `run` refuses to start unless you pass `--yes`. Sarathi asks again
   only if a reviewer wants to change a check that keeps failing.
3. The run, attempt by attempt, until the checks pass, the run is `stuck`, the
   attempts (`--max-attempts`, default 3) or the budget (`--budget`, default $5)
   run out.
4. The plan graph, and the branch `sarathi/<run>` with one commit. Your checkout
   is left on that branch. Add `--pr` to push it and open a **draft** pull
   request; Sarathi never merges.

The exit code is 0 only when the run is `done`. To throw a run away:
`git checkout - && git branch -D sarathi/<run>`.

To start from a ticket instead, pass it with `--issue`:

```bash
sarathi discover --issue acme/shop#42          # what Sarathi finds for it, no model
sarathi run --issue https://github.com/acme/shop/issues/42 --budget 2
sarathi run --issue SHOP-123                    # Jira: set JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
```

No tracker handy? `sarathi discover --issue examples/issues/robot-shop-pay-to-checkout.json`
shows the JSON format an exported issue uses. Ticket input has tests with
scripted models only so far.

## Set up a folder of repos

If your repos sit under one parent folder, set it up once:

```bash
sarathi init --workspace ~/code
```

This downloads crossdep (checksum checked), builds one cross-service graph of
every repo under the folder, checks Claude Code, and adds Sarathi to the
folder's `.mcp.json`. From then on, `sarathi run` inside any of those repos checks
callers across all of them, and Claude Code opened in `~/code` can start runs
for you; you approve the contract in a dialog. Details in
[Set up once, start from Claude Code](claude-code.md).

## Read a run afterwards

Every run is kept in one SQLite file (`~/.local/state/sarathi/sarathi.db`, or
`$SARATHI_HOME/sarathi.db`, or `--db`).

```bash
sarathi show                                          # all runs
sarathi show <run-id> --events                        # plan graph and progress log
sarathi show <run-id> --dot | dot -Tsvg > plan.svg    # plan graph as a picture (needs Graphviz)
```

The demos use their own temporary database, so their runs don't show up here.

## Contract first, code second

To read and edit the contract before any code changes, split the run:

```bash
sarathi contract "slugs break for accented titles, fix it" --out contract.json \
  --no-explore --council off            # cheapest look; `contract` has no budget cap
# read contract.json, tighten a check, protect another test
sarathi run "slugs break for accented titles, fix it" --contract contract.json
```

A saved contract skips derivation, but Sarathi still lints its checks and still
checks the callers of the services it changes. Check a contract on its own at
any time with `sarathi verify contract.json`.

**Next:** [Concepts](concepts.md)
