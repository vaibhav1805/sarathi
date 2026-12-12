# CLI reference

```
sarathi [--db PATH] [--version] <command> ...
```

| Global flag | Default | Meaning |
| --- | --- | --- |
| `--db` | `$SARATHI_HOME/sarathi.db`, else `~/.local/state/sarathi/sarathi.db` | SQLite file with every run's plan graph, costs and log |
| `--version` | | Print the version |

## `sarathi run "<prompt>"` or `sarathi run --issue <ticket>`

Derive a contract, ask for approval, run Claude Code until the checks pass, and
deliver.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--issue` | | Start from a ticket: a GitHub issue URL, `owner/repo#N`, a Jira key, or a saved issue JSON file. A prompt given as well adds instructions. See [ticket input](../concepts.md#ticket-input-and-discovery) |
| `--repo` | `.` | Repository to work in (one per run) |
| `--budget` | `5` | Cost cap for the whole run, in USD |
| `--max-attempts` | `3` | Fresh attempts before the run fails |
| `--yes` | off | Skip contract approval. Required when there is no terminal |
| `--contract FILE` | | Use a saved contract instead of deriving one. It is still linted and its callers still checked |
| `--pr` | off | Push the branch and open a **draft** pull request |
| `--no-deliver` | off | Leave the changes uncommitted |
| `--no-stop-on-repeat` | off | Keep going when the same checks fail on two attempts in a row |
| `--no-refine` | off | Stop as `stuck` without asking a separate reviewer whether the failing check is wrong |
| `--model` | `$SARATHI_MODEL` or Claude Code's default | Model id |
| `--claude-cli` | `$SARATHI_CLAUDE_CLI` or the SDK's bundled CLI | Path to a `claude` binary to use |
| `--crossdep-db` | `$CROSSDEP_DB`, or `crossdep.db` in the repo | crossdep database for caller checks |
| `--impact-depth` | `2` | How many hops of callers to include |
| `--council` | `auto` | Review council at the plan and change gates: `auto` sizes it by risk (1 to 3 reviewers), `1`/`2`/`3` fixes the size, `off` skips it. See [review council](../council.md) |
| `--council-model` | `$SARATHI_COUNCIL_MODEL`, else `--model` | Model for the reviewers |

Not flags: the Stop hook sends the worker back up to 3 times per attempt.

Exit code: 0 when the run is `done`; 1 when it is `failed`, `stuck`,
`council_blocked`, `over_budget` or `cancelled`.

## `sarathi contract "<prompt>"` or `sarathi contract --issue <ticket>`

Derive the contract the same way `run` does (callers checked, automatic checks
added), print it, and stop. Runs with no budget cap.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--out FILE` | | Write the contract JSON here, for `run --contract` |
| `--issue`, `--repo`, `--model`, `--claude-cli`, `--crossdep-db`, `--impact-depth` | as for `run` | |

## `sarathi discover --issue <ticket>`

Read a ticket and print what Sarathi would hand the model: the code, docs,
code-graph nodes, commits and services it found, why it picked each, and what
the ticket leaves open. No model is called and nothing is changed.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--issue` | required | As for `run` |
| `--repo` | `.` | Repository to search |
| `--crossdep-db` | as for `run` | Names the services that own the code found |
| `--json` | off | Print the ticket and the findings as JSON |

## `sarathi verify <contract.json>`

Run a contract's deterministic checks against a repo, without a model.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--repo` | `.` | Repository to check |
| `--crossdep-db` | as for `run` | crossdep database, for the `impact-scope` check |

## `sarathi show [run-id]`

With no run id, list runs. With one, print its plan graph.

| Flag | Meaning |
| --- | --- |
| `--events` | Also print the progress log |
| `--dot` | Print the plan graph as Graphviz DOT |

## Environment variables

| Variable | Meaning |
| --- | --- |
| `SARATHI_HOME` | Folder for the state database |
| `SARATHI_MODEL` | Default model id |
| `SARATHI_CLAUDE_CLI` | Default `claude` binary |
| `SARATHI_COUNCIL_MODEL` | Default model for the review council |
| `CROSSDEP_DB` | Default crossdep database |
| `GITHUB_TOKEN` or `GH_TOKEN` | Reads private GitHub issues over the REST API when `gh` is not installed and signed in |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | Read a Jira issue by key (Jira Cloud REST v3, https only). Without them, save the issue as JSON and pass the file |
| Model access variables | See [model access](../model-access.md) |

## Examples

| Script | Flags |
| --- | --- |
| `examples/demo.py` | `--real` (use Claude Code), `--budget` (default 1), `--stop-blocks` (default 3; 0 shows the replan path) |
| `examples/robot_shop_demo.py` | `--real`, `--contract-only`, `--contract FILE`, `--budget` (default 3), `--model`, `--robot-shop PATH`, `--crossdep PATH`, `--out DIR`, `--issue FILE` (start from a ticket, for example `examples/issues/robot-shop-pay-to-checkout.json`) |
