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
| `--no-explore` | off | No discovery agent: don't explore MCP servers, local tools or workspace repos before the contract. See [ticket input and discovery](../concepts.md#ticket-input-and-discovery) |
| `--no-mcp` | off | Discovery agent: don't ask the MCP servers already set up |
| `--no-local-tools` | off | Discovery agent: don't run local tools (`kubectl`, `helm`, `gh`, ...) |
| `--no-workspace` | off | Discovery agent: don't read the workspace's other repos |
| `--mcp-config FILE` | | Another MCP config file (JSON with `mcpServers`) to read as well; repeatable |
| `--explore-budget` | `0.5` | Cost cap for the discovery agent, in USD, inside the run's budget |
| `--no-relevance` | off | Keep everything discovery found instead of dropping what reviewers call unrelated |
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
| `--crossdep-db` | `$CROSSDEP_DB`, else the workspace graph from `sarathi init`, else `crossdep.db` in the repo | crossdep database for caller checks |
| `--no-refresh` | off | Don't rescan the workspace graph when the code changed since the last scan (commits, uncommitted edits, new or removed repos) |
| `--impact-depth` | `2` | How many hops of callers to include |
| `--council` | `auto` | Review council at the plan and change gates: `auto` sizes it by risk (1 to 3 reviewers), `1`/`2`/`3` fixes the size, `off` skips it. See [review council](../council.md) |
| `--council-model` | `$SARATHI_COUNCIL_MODEL`, else `--model` | Model for the reviewers |
| `--loop` | `auto` | How the run picks its stages: `auto` (a small model call, the rules if it fails), `rules` (free), `full` (every stage). See [the loop](../loop.md) |
| `--research`, `--design` | `auto` | Research and design stages: `auto` lets the planner decide, `off` never, `always` every run |
| `--security` | `auto` | Security review of the change. Part of the floor for code changes; `off` only by your choice, with a warning |
| `--research-web` | off | Let the research stage search the web |
| `--research-budget`, `--design-budget` | `0.30` | Cost cap for each stage, in USD, inside the run's budget |
| `--security-budget` | `0.25` | Cost cap per security review round |
| `--security-rounds` | `2` | Times high or critical findings may send the work back before the run stops as `stuck` |
| `--no-scanners` | off | Don't run bandit, gitleaks or semgrep even when installed |

Not flags: the Stop hook sends the worker back up to 3 times per attempt.

Exit code: 0 when the run is `done`; 1 when it is `failed`, `stuck`,
`council_blocked`, `over_budget` or `cancelled`.

## `sarathi contract "<prompt>"` or `sarathi contract --issue <ticket>`

Derive the contract the same way `run` does (callers checked, automatic checks
added), print it, and stop. It runs the discovery agent and the plan-gate
council like `run` does, with no budget cap; add `--no-explore --council off`
for the cheapest draft.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--out FILE` | | Write the contract JSON here, for `run --contract` |
| `--issue`, `--no-explore`, `--no-mcp`, `--no-local-tools`, `--no-workspace`, `--mcp-config`, `--explore-budget`, `--no-relevance`, `--repo`, `--model`, `--claude-cli`, `--crossdep-db`, `--impact-depth`, `--council`, `--council-model`, `--no-refresh`, and the loop flags (`--loop`, `--research`, `--design`, `--security`, ...) | as for `run` | A question prints the answer instead of a contract |

## `sarathi discover --issue <ticket>`

Read a ticket and print what Sarathi would hand the model: the code, docs,
code-graph nodes, commits and services it found, why it picked each, and what
the ticket leaves open. No model is called and nothing is changed. It also lists the MCP servers, local tools and workspace repos a run's discovery agent would explore.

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
| `--no-refresh` | off | Don't rescan the workspace graph first |

## `sarathi show [run-id]`

With no run id, list runs. With one, print its plan graph.

| Flag | Meaning |
| --- | --- |
| `--events` | Also print the progress log |
| `--dot` | Print the plan graph as Graphviz DOT |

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
| `--crossdep-version` | the tested release (0.2.3) | Release to download; `latest` asks GitHub |
| `--no-download` | off | Never download; fail if no crossdep is found |
| `--docs` | off | Also run crossdep's model pass (structure docs, semantic search). Calls a model |
| `--claude-code` | `project` | `project` (workspace `.mcp.json`), `plugin` or `user` (change your user settings, ask first), `none`. `plugin` needs `sarathi` on your `PATH` and stops with a message if it is not |
| `--yes` | off | Answer yes to the questions about your user settings |
| `--json` | off | Print the report as JSON |

## `sarathi refresh [path]`

Run `git fetch` in each repo of the workspace that holds PATH (default `.`), then
rescan it, picking up new repos and dropping removed ones. No model call. The fetch
only updates remote-tracking branches; repos behind their upstream are reported, never
pulled. A repo cloned into the workspace since the last scan is fetched on the
same refresh that picks it up. Runs also rescan on their own (without fetching) when a repo has new commits,
edits not committed yet, or the folder has new or removed repos.

| Flag | Default | Meaning |
|---|---|---|
| `--no-fetch` | off | Skip `git fetch` |

## `sarathi mcp`

Serve Sarathi's MCP tools over stdio, for Claude Code: `start_run`,
`approve_contract`, `run_status`, `list_runs`, `stop_run`. `init` registers it.

## `sarathi jobs [job]` and `sarathi approve <job>`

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
| `SARATHI_COUNCIL_MODEL` | Default model for the review council |
| `CROSSDEP_DB` | Default crossdep database |
| `SARATHI_CROSSDEP_BIN` | crossdep binary to use (`init` sets it from the config) |
| `GITHUB_TOKEN` or `GH_TOKEN` | Reads private GitHub issues over the REST API when `gh` is not installed and signed in |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | Read a Jira issue by key (Jira Cloud REST v3, https only). Without them, save the issue as JSON and pass the file |
| Model access variables | See [model access](../model-access.md) |

## Examples

| Script | Flags |
| --- | --- |
| `examples/demo.py` | `--real` (use Claude Code), `--budget` (default 1), `--stop-blocks` (default 3; 0 shows the replan path) |
| `examples/robot_shop_demo.py` | `--real`, `--contract-only`, `--contract FILE`, `--budget` (default 3), `--model`, `--robot-shop PATH`, `--crossdep PATH`, `--out DIR`, `--issue FILE` (start from a ticket, for example `examples/issues/robot-shop-pay-to-checkout.json`), `--council {auto,off,1,2,3}` (scripted reviewers offline; off with `--real`), `--no-council`, `--no-explore`, `--loop {auto,rules,full}` |
| `examples/business_demo.py` | `--loop {auto,rules,full}`. Scripted: a business request (research, design, assumptions for what it leaves open), then a question answered with no change |
