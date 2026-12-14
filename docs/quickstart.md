# Quickstart

From a free scripted demo to a real autonomous run on your own repo.

**On this page:** [Install](#install) · [Watch the loop with no key](#watch-the-loop-with-no-key) · [Run it on your repo](#run-it-on-your-repo) · [Set up a folder of repos](#set-up-a-folder-of-repos) · [Read a run afterwards](#read-a-run-afterwards) · [Contract first, code second](#contract-first-code-second)

## Install

Needs Python 3.10+ and git. Sarathi is not on PyPI yet (the name will be
`sarathi-agent`), so install from source. Don't run `pip install sarathi`: that
name on PyPI is an unrelated project.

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
accented letters, into a temporary folder. A scripted model plays every part
(planner, contract writer, worker, security reviewer), so nothing is billed (the
`$0.06` it prints is the scripted model's fake figure). What happens:

1. The first thing printed is the loop the rules planner picked, one line per
   stage with `+` (runs) or `-` (skipped) and the reason:

   ```
   Loop for this code change (rules planner):
     + explore: the request names no file, route or service, so what is set up around the repo may matter (rules)
     + contract: every code change needs a checkable definition of done (floor)
     + work: the worker makes the change (floor)
     + verify: Sarathi, not the worker, decides done (floor)
     + security: every code change gets a security review before delivery (floor)
     - design: a change this specific needs no separate design (rules)
     - plan_council: turned off (--council off) (flag)
     - change_council: turned off (--council off) (flag)
   ```

   `(floor)` marks the stages every code change keeps. The demo turns the
   council off. The next line, `explore: 0 items from 0 calls`, is the discovery
   agent finding nothing to look at in the temporary folder.
2. Sarathi derives a contract: the existing tests still pass, a regression test
   for accents exists, `'Crème Brûlée'` becomes `'creme-brulee'`, the whole suite
   passes, and `tests/test_slugify.py` must not be edited.
3. Sarathi runs the checks once before any work. They fail, as they should; the
   plan graph marks that step `done` because it ran.
4. The worker stops after a half fix. The Stop hook runs the checks and sends it
   back: `worker sent back: accents-fixed, full-suite`.
5. The second stop passes. The security review reads the change
   (`security: approves`), and Sarathi commits on `sarathi/<run>`. The run ends
   `done (cost $0.0600)`, followed by which stages changed the outcome.

To see a replan instead of a send-back, turn the Stop hook's send-backs off:

```bash
python examples/demo.py --stop-blocks 0
```

```
[stop-check] worker stopped with failing checks: accents-fixed, full-suite
[loop] added the design stage at attempt 1: attempt 1 failed its checks
[replan] new attempt with fresh context; failing: accents-fixed, full-suite
[stop-check] checks pass, worker may stop
[security] council (change gate, 1 seat):
  security: approves. nothing in this lens blocks
[run] finished: done
```

The failed attempt adds the design stage once, as the planner had left it out.
`--stop-blocks` is a demo flag. In `sarathi run`, the Stop hook sends the worker
back up to 3 times per attempt.

For a business request, run `python examples/business_demo.py` (offline,
about a second). A business request, "Let returning customers get 10% off their
cart", gets discovery, research, design and a scope reviewer; the contract is
sent back once because it states no assumptions for what the request left open.
Its `$0.020` stage costs are fake.

## Run it on your repo

> **Before the first real run:** use a disposable container with only the repo
> mounted, and start from a clean checkout. Contract checks are shell commands
> a model wrote, and delivery commits every non-ignored change in the working
> tree. See [Safety](../README.md#safety).

Sarathi uses the Claude Code sign-in you already have
([other options](model-access.md)). Then:

```bash
cd path/to/your/repo
sarathi run "slugs break for accented titles, fix it" --budget 2
```

What you will see:

1. The loop: each stage with `+` or `-` and its reason. With the default
   `--loop auto` the planner is one small model call (capped at $0.10); if it
   fails, the free rules decide (`--loop rules` uses only them). The loop is
   printed again before you approve only if it grew.
2. The stages picked before the contract. The discovery agent looks around
   read-only (your MCP servers, local tools such as `git`, `gh` or `kubectl`);
   research and design run for business requests and features; the review
   council may check the draft. `--no-explore`, `--research off`, `--design off`
   and `--council off` skip them.
3. The contract, then `Run the worker against this contract? [y/N]`. Without a
   terminal, `run` refuses to start unless you pass `--yes`. Sarathi asks again
   only if a reviewer wants to change a check that keeps failing.
4. The run, attempt by attempt, until the change is delivered, the run is
   `stuck`, or the attempts (`--max-attempts`, default 3) or the budget run out.
   Once the checks pass, a security review reads the change; high or critical
   findings send the work back, at most `--security-rounds` times (default 2).
5. The plan graph, and the branch `sarathi/<run>` with one commit. Your checkout
   is left on that branch. Medium and low security findings are printed and go
   into the PR description. Add `--pr` to push it and open a **draft** pull
   request; Sarathi never merges.

The budget: `--budget` (default $200) caps the whole run, and every stage
spends from that one pool. When the plan has a security review, one round's cap
(5% of `--budget`, at least $0.10, or `--security-budget`) is kept back for it;
delivery is git only and needs none. Each call also holds back $0.50, or 5% of
the cap if that is less, for a last turn that runs over. A stage flag
(`--explore-budget`, `--research-budget`, `--design-budget`) sets a hard cap for
that stage, and `--budget-buffer` lets the run go over the cap by that much,
only to finish work it already started. No model call starts with less than
$0.10. `--no-budget` runs with no cap; spend is still recorded, and the run
still stops after `--max-attempts` or two attempts in a row with no progress.
See [budget](budget.md).

When the run ends, `sarathi show <run>` prints its
[scorecard](budget.md#scorecard): checks, reviewer findings, what each stage
cost and changed, questions to you, and time.

The exit code is 0 when the run is `done` (or `answered`, for a question), and 1 when it fails or stops. To throw a run away: `git checkout - && git branch -D sarathi/<run>`.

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

A run ends by printing which stages changed the outcome, and the plan graph's
last `loop` node keeps that record. Then a free retro (no model call) reads the
run's record and prints `retro: N incident(s) ...` if it found anything.
Lessons it proposes wait for you and are used only after you accept them:

```bash
sarathi retro <run-id>        # what went wrong in this run
sarathi learn list            # the local queue of incidents across runs
sarathi lessons               # this repo's lessons; `sarathi lessons accept <id>`
```

See [learning mode](learning.md).

## Contract first, code second

To read and edit the contract before any code changes, split the run:

```bash
sarathi contract "slugs break for accented titles, fix it" --out contract.json \
  --loop rules --no-explore --research off --design off --council off   # cheapest look
# read contract.json, tighten a check, protect another test
sarathi run "slugs break for accented titles, fix it" --contract contract.json
```

`contract` has no budget flag and uses the default $200 pool.
Discovery, research and design spend from it, and their flags set hard caps, but
contract derivation and the council are not capped mid-call, so the flags above
give the cheapest draft.

A saved contract skips derivation and the stages that shaped it: discovery,
research, design and the plan gate. Sarathi still lints its checks, checks the callers of the services it
changes, and runs the security review. Check a contract on its own at any time
with `sarathi verify contract.json`.

**Next:** [Concepts](concepts.md)
