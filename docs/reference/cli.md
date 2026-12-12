# CLI reference

```
sarathi [--db PATH] [--version] <command> ...
```

| Global flag | Default | Meaning |
| --- | --- | --- |
| `--db` | `$SARATHI_HOME/sarathi.db`, else `~/.local/state/sarathi/sarathi.db` | SQLite file with every run's plan graph, costs and log |
| `--version` | | Print the version |

## `sarathi run "<prompt>"`

Derive a contract, ask for approval, run Claude Code until the checks pass, and
deliver.

| Flag | Default | Meaning |
| --- | --- | --- |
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

Not flags: the Stop hook sends the worker back up to 3 times per attempt.

Exit code: 0 when the run is `done`; 1 when it is `failed`, `stuck`,
`over_budget` or `cancelled`.

## `sarathi contract "<prompt>"`

Derive the contract the same way `run` does (callers checked, automatic checks
added), print it, and stop. Runs with no budget cap.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--out FILE` | | Write the contract JSON here, for `run --contract` |
| `--repo`, `--model`, `--claude-cli`, `--crossdep-db`, `--impact-depth` | as for `run` | |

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
| `CROSSDEP_DB` | Default crossdep database |
| Model access variables | See [model access](../model-access.md) |

## Examples

| Script | Flags |
| --- | --- |
| `examples/demo.py` | `--real` (use Claude Code), `--budget` (default 1), `--stop-blocks` (default 3; 0 shows the replan path) |
| `examples/robot_shop_demo.py` | `--real`, `--contract-only`, `--contract FILE`, `--budget` (default 3), `--model`, `--robot-shop PATH`, `--crossdep PATH`, `--out DIR` |
