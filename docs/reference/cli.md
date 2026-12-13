# CLI reference

Sarathi isn't on PyPI yet. Install it from a clone (`pip install -e .` or
`pipx install -e .`); that puts `sarathi` on your `PATH`. From a clone without
installing, `PYTHONPATH=src python -m sarathi` runs the same CLI.

**On this page:** [Global flags](#global-flags) · [run](#sarathi-run-prompt-or-sarathi-run---issue-ticket) · [contract](#sarathi-contract-prompt-or-sarathi-contract---issue-ticket) · [discover](#sarathi-discover---issue-ticket) · [verify](#sarathi-verify-contractjson) · [show](#sarathi-show-run-id) · [init](#sarathi-init) · [refresh](#sarathi-refresh-path) · [mcp](#sarathi-mcp) · [jobs, approve, guard-approval](#sarathi-jobs-job-sarathi-approve-job-and-sarathi-guard-approval) · [Environment variables](#environment-variables) · [Examples](#examples)

## Global flags

```
sarathi [--db PATH] [--version] <command> ...
```

| Global flag | Default | Meaning |
| --- | --- | --- |
| `--db` | `$SARATHI_HOME/sarathi.db`, else `~/.local/state/sarathi/sarathi.db` | SQLite file with every run's plan graph, costs and log |
| `--version` | | Print the version |

## `sarathi run "<prompt>"` or `sarathi run --issue <ticket>`

Plan the loop, derive a contract, ask for approval, run Claude Code until the
checks pass, run the security review, and deliver. The planned loop is
printed first, each stage with `+` or `-` and its reason, and again at the
approval only if it grew. See [the loop](../loop.md).

**Request**

| Flag | Default | Meaning |
| --- | --- | --- |
| `prompt` | | The request, in plain words. Give a prompt, `--issue`, or both |
| `--issue` | | Start from a ticket: a GitHub issue URL, `owner/repo#N`, a Jira key, or a saved issue JSON file. A prompt given as well adds instructions. See [ticket input](../concepts.md#ticket-input-and-discovery) |
| `--repo` | `.` | Repository to work in (one per run) |
| `--contract FILE` | | Use a saved contract (from `sarathi contract --out`) instead of deriving one. It is still linted and its callers still checked. The run skips discovery, research, design and the plan gate, which made it |

**The loop**

| Flag | Default | Meaning |
| --- | --- | --- |
| `--loop` | `auto` | How the run picks its stages: `auto` (one small model call, capped at $0.10; the rules if it fails), `rules` (free keyword rules), `full` (every stage) |
| `--research` | `auto` | Research stage (requirements for a business request): `auto` lets the planner decide, `off` never, `always` every run |
| `--design` | `auto` | Design stage (how this repo should make the change): `auto`, `off`, `always`. With `off`, a failed attempt doesn't add design either |
| `--security` | `auto` | Security review of the finished change, part of the floor for every code change. `off` only by your choice, with a warning. `always` is accepted and today behaves like `auto`, since every code change already gets the review |
| `--research-web` | off | Let the research stage search and fetch the web, and look for existing tools (prior art) whenever it runs on a change, recording what it found or why it found none |
| `--research-budget` | 6% of `--budget` | A hard cost cap for the research stage, in USD. Without the flag the cap is the share ($0.30 of $5), and the stage may borrow up to one more share from unspent budget that is not reserved |
| `--design-budget` | 6% of `--budget` | The same for the design stage |
| `--security-budget` | 5% of `--budget` | A hard cost cap per security review round, in USD ($0.25 of $5 without the flag). Without the flag a round may borrow up to one more share from unspent budget under `--budget`; the buffer is never borrowed. One round's cap is kept back as the reserve |
| `--security-rounds` | `2` | Times high or critical security findings may send the work back, within `--max-attempts`, before the run stops as `stuck` |
| `--no-scanners` | off | Don't run bandit, gitleaks or semgrep on the changed files, even when installed |

**Discovery** (runs when the loop planner picks `explore`)

| Flag | Default | Meaning |
| --- | --- | --- |
| `--no-explore` | off | No discovery agent: don't explore MCP servers, local tools or workspace repos before the contract. See [ticket input and discovery](../concepts.md#ticket-input-and-discovery) |
| `--no-mcp` | off | Discovery agent: don't ask the MCP servers already set up |
| `--no-local-tools` | off | Discovery agent: don't run local tools (`kubectl`, `helm`, `gh`, ...) |
| `--no-workspace` | off | Discovery agent: don't read the workspace's other repos |
| `--mcp-config FILE` | | Another MCP config file (JSON with `mcpServers`) to read as well; repeatable |
| `--explore-budget` | 10% of `--budget` | A hard cost cap for the discovery agent, in USD. Without the flag the cap is the share ($0.50 of $5), and the agent may borrow up to one more share from unspent budget that is not reserved |
| `--no-relevance` | off | Keep everything discovery found instead of dropping what reviewers call unrelated |

**Review council**

| Flag | Default | Meaning |
| --- | --- | --- |
| `--council` | `auto` | Review council at the plan and change gates. `auto`: the loop planner picks the seats (0 to 4 reviewers per gate), and the contract's risk can add seats. `1`, `2` or `3`: both gates, with that many seats from scope, tests and impact, in that order. `off`: no council at either gate; the security review stays. See [review council](../council.md) |
| `--council-model` | `$SARATHI_COUNCIL_MODEL`, else `--model` | Model for the reviewers and the security review. With `--council off`, the security review uses `$SARATHI_COUNCIL_MODEL`, else `--model` |

**Budget and attempts**

| Flag | Default | Meaning |
| --- | --- | --- |
| `--budget` | `5` | Cost cap for the whole run, in USD. Every stage counts toward it. One security round's cap is kept back as a reserve, so attempts and optional stages spend only the rest. If that can't cover another attempt, the run stops as `over_budget` before starting it, with the reason |
| `--budget-buffer` | `0` | USD the run may spend on top of `--budget`, only to finish work already started: an attempt in flight, the security review and delivery. Nothing new starts on it. Using it prints a warning and is stored with the run. See [budget](../concepts.md#budget) |
| `--max-attempts` | `3` | Fresh attempts before the run fails |
| `--no-stop-on-repeat` | off | Keep going when the same checks fail on two attempts in a row |
| `--no-refine` | off | Stop as `stuck` without asking a separate reviewer whether the failing check is wrong |

**Approval and delivery**

| Flag | Default | Meaning |
| --- | --- | --- |
| `--yes` | off | Skip contract approval. Required when there is no terminal |
| `--pr` | off | Push the branch and open a **draft** pull request |
| `--no-deliver` | off | Leave the changes uncommitted |

**Model and crossdep**

| Flag | Default | Meaning |
| --- | --- | --- |
| `--model` | `$SARATHI_MODEL` or Claude Code's default | Model id |
| `--claude-cli` | `$SARATHI_CLAUDE_CLI` or the SDK's bundled CLI | Path to a `claude` binary to use |
| `--crossdep-db` | `$CROSSDEP_DB`, else the workspace graph from `sarathi init`, else `crossdep.db` in the repo | crossdep database for caller checks |
| `--no-refresh` | off | Don't rescan the workspace graph when the code changed since the last scan (commits, uncommitted edits, new or removed repos). Runs never `git fetch` |
| `--impact-depth` | `2` | How many hops of callers the contract must check or waive |

Not flags: the Stop hook sends the worker back up to 3 times per attempt.

Exit code: 0 when the run is `done` (or `answered`, when the request asked for
no change); 1 when it is
`failed`, `stuck`, `council_blocked`, `over_budget`, `cancelled` (you
declined the contract) or `stopped` (interrupted). A run that is killed or
crashes is not left `running`; see `sarathi show`.

## `sarathi contract "<prompt>"` or `sarathi contract --issue <ticket>`

Derive the contract the same way `run` does (loop planned, callers checked,
automatic checks added), print it, and stop.

It takes every `run` flag above except the budget, attempt, approval and
delivery flags and `--contract`, with the same defaults, plus:

| Flag | Default | Meaning |
| --- | --- | --- |
| `--out FILE` | | Write the contract JSON here, for `run --contract` |

There is no run budget cap. The planner, discovery, research and design keep
their own caps (the shares are taken of $5, with no borrowing); contract derivation and the plan-gate council have none. For
the cheapest look at a contract, turn the optional stages off:

```bash
sarathi contract "..." --loop rules --no-explore --research off --design off --council off --out contract.json
```

The run is recorded with status `contract`.

Exit code: 0 when a contract or an answer was printed; 1 when no contract came
out or the plan-gate council blocked it.

## `sarathi discover --issue <ticket>`

Read a ticket and print what Sarathi would hand the model: the code, docs,
code-graph nodes, commits and services it found, why it picked each, and what
the ticket leaves open. No model is called and nothing is changed. It also
lists the MCP servers, local tools and workspace repos a run's discovery agent
would explore.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--issue` | required | As for `run` |
| `--repo` | `.` | Repository to search |
| `--crossdep-db` | as for `run` | Names the services that own the code found |
| `--json` | off | Print the ticket and the findings as JSON |

## `sarathi verify <contract.json>`

Run a contract's deterministic checks against a repo, without a model. Exit
code 0 when every blocking check passes, else 1.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--repo` | `.` | Repository to check |
| `--crossdep-db` | as for `run` | crossdep database, for the `impact-scope` check |
| `--no-refresh` | off | Don't rescan the workspace graph first |

## `sarathi show [run-id]`

With no run id, list runs. With one, print its plan graph, including the loop
the planner picked, and then the run's [scorecard](../concepts.md#scorecard):
checks, reviewer findings, stages, spend by stage with the cap, the buffer used
and the floor reserve, questions to you, and time. When money stopped the run,
the last line says why (`stopped: ...`). The scorecard is built from the state
file, so a stopped or crashed run has one too.

A run still marked `running` whose process is gone (killed, crashed) is marked
`stopped` when any command opens the state file, and `show` notes it. Its log
says why, and the tokens of a model call that was cut off when Sarathi could see
them; the SDK reports a call's dollars only when it finishes.

| Flag | Meaning |
| --- | --- |
| `--events` | Also print the progress log |
| `--dot` | Print the plan graph as Graphviz DOT |

## `sarathi bench`

Compare Claude Code alone with Sarathi on tasks graded by hidden answer keys.
Needs the `bench` extra (`pip install -e ".[dev,bench]"`) and a source checkout,
or `--tasks`: the tasks are in `bench/tasks/`, not in the wheel. So far it has
only run with scripted models. Full description: [the bench](../bench.md).

```bash
sarathi bench validate                       # each key fails at its pinned commit, passes on its reference patch
sarathi bench --dry-run --out /tmp/bench     # arms a, b and c with scripted models; one table
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `validate` | | Check the answer keys only; no arm runs, no model |
| `--dry-run` | off | Run the arms with scripted models (no model call, no cost) |
| `--real` | off | Run the arms with a real model, each in a container that mounts only its workspace. Costs money; never the default |
| `--tasks DIR` | `bench/tasks` of the checkout | A folder whose sub-folders are tasks |
| `--arms` | `a,b,c` | Arms to run: `a` (Claude Code alone), `b` (contract + verifier), `c` (defaults), `c-nocouncil` |
| `--out DIR` | `$SARATHI_HOME/bench/<time>` | Where `bench.json` and each run's record go |
| `--sandbox` | `docker` | Where keys run: `docker` (the task's pinned image, no network) or `local` |
| `--budget` | 5 | Cost cap per arm and task in USD, the same for every arm |
| `--model` | | `--real`: the model id, the same for every arm |
| `--image` | `sarathi-bench` | `--real`: the image built from `bench/Dockerfile` |

One of `validate`, `--dry-run` or `--real` is required. `validate` exits 1 when
a key is unsound; `--dry-run` exits 0 when every arm ran and was graded, whatever
the scores.

## `sarathi init`

Set up a workspace: find or download crossdep, scan every repo into one graph,
check Claude Code, write the config, and register the Claude Code entry point.
Safe to run again. See [Set up once, start from Claude Code](../claude-code.md).

| Flag | Default | Meaning |
| --- | --- | --- |
| `--workspace` | `.` | A repo, or a folder of repos |
| `--depth` | `2` | How many folder levels to look down for repos |
| `--exclude REPO` | | Leave this repo out (folder name or path under the workspace; repeatable). Kept for `refresh` and later `init` runs. A clone of Sarathi itself is always left out |
| `--crossdep PATH` | | Use this crossdep binary |
| `--crossdep-version` | the pinned, tested release (0.2.4) | Release to download when none is found, checksum checked; `latest` asks GitHub |
| `--no-download` | off | Never download; fail if no crossdep is found |
| `--docs` | off | Also run crossdep's model pass (structure docs, semantic search). Calls a model |
| `--claude-code` | `project` | `project` (workspace `.mcp.json`), `plugin` or `user` (change your user settings, ask first), `none`. `plugin` needs `sarathi` on your `PATH` and stops with a message if it is not |
| `--yes` | off | Answer yes to the questions about your user settings |
| `--json` | off | Print the report as JSON |

Exit code: 0 when every step worked, else 1.

## `sarathi refresh [path]`

Run `git fetch` in each repo of the workspace that holds PATH (default `.`),
then rescan the workspace, picking up new repos and dropping removed ones. No
model call. The fetch uses your git credentials, never prompts, and only updates
remote-tracking branches: nothing is pulled, merged or checked out. Repos behind
their upstream get a warning. A repo cloned into the workspace since the last
scan is fetched on the same refresh that picks it up.

Runs check freshness on their own, without fetching: when a repo has new
commits or uncommitted edits, or the folder has new or removed repos, the run
rescans before it starts. See
[keep the graph fresh](../claude-code.md#keep-the-graph-fresh).

| Flag | Default | Meaning |
| --- | --- | --- |
| `--no-fetch` | off | Skip `git fetch` |

## `sarathi mcp`

Serve Sarathi's MCP tools over stdio, for Claude Code: `start_run`,
`approve_contract`, `run_status`, `list_runs`, `stop_run`. `init` registers it.

## `sarathi jobs [job]`, `sarathi approve <job>` and `sarathi guard-approval`

`jobs` lists runs started from Claude Code, or shows one with its log.
`approve` prints a waiting contract and asks you to approve it (`--reject` to
reject). It refuses without a real terminal, so an agent can't approve for you.
`guard-approval` is the plugin's PreToolUse hook; it is not meant to be run by
hand.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `SARATHI_HOME` | Folder for the state database, config, workspace graphs and jobs |
| `SARATHI_CROSSDEP_RELEASES` | Mirror to download crossdep releases from (same layout as GitHub's) |
| `SARATHI_MODEL` | Default model id |
| `SARATHI_CLAUDE_CLI` | Default `claude` binary |
| `SARATHI_COUNCIL_MODEL` | Default model for the review council and the security review |
| `CROSSDEP_DB` | Default crossdep database |
| `SARATHI_CROSSDEP_BIN` | crossdep binary to use (`init` sets it from the config) |
| `GITHUB_TOKEN` or `GH_TOKEN` | Reads private GitHub issues over the REST API when `gh` is not installed and signed in |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | Read a Jira issue by key (Jira Cloud REST v3, https only). Without them, save the issue as JSON and pass the file |
| Model access variables | See [model access](../model-access.md) |

## Examples

All three run offline with scripted models unless you pass `--real`.

| Script | What it shows | Flags |
| --- | --- | --- |
| `examples/demo.py` | A bug fix on a small repo: the loop, the contract, the worker sent back, the security review, `done (cost $0.0600)` (scripted costs), then the run's scorecard | `--real` (use Claude Code), `--budget` (default 1), `--stop-blocks` (default 3; 0 shows the replan path), `--out DIR` (also write `scorecard.json` there; use a folder outside the repo) |
| `examples/business_demo.py` | A business request ("Let returning customers get 10% off their cart") gets research, design and assumptions. About a second; its $0.020 stage costs are made up | `--loop {auto,rules,full}` (default `auto`) |
| `examples/robot_shop_demo.py` | A cross-service rename on robot-shop; callers are checked and a security finding is sent back. Needs network access (it fetches robot-shop at a pinned commit) and crossdep | `--real`, `--contract-only`, `--contract FILE`, `--budget` (default 3), `--model`, `--robot-shop PATH`, `--crossdep PATH`, `--out DIR`, `--issue FILE` (start from a ticket, for example `examples/issues/robot-shop-pay-to-checkout.json`), `--council {auto,off,1,2,3}` (default `auto` offline, `off` with `--real`), `--no-council`, `--no-explore`, `--loop {auto,rules,full}` (default `auto`) |
