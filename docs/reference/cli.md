# CLI reference

Sarathi isn't on PyPI yet. Install it from a clone (`pip install -e .` or
`pipx install -e .`); that puts `sarathi` on your `PATH`. From a clone without
installing, `PYTHONPATH=src python -m sarathi` runs the same CLI.

> **Don't `pip install sarathi`.** That name on PyPI is an unrelated project.

**On this page:** [Global flags](#global-flags) · [run](#sarathi-run-prompt-or-sarathi-run---issue-ticket) · [contract](#sarathi-contract-prompt-or-sarathi-contract---issue-ticket) · [discover](#sarathi-discover---issue-ticket) · [verify](#sarathi-verify-contractjson) · [show](#sarathi-show-run-id) · [status, statusline](#sarathi-status-and-sarathi-statusline) · [retro](#sarathi-retro-run-id) · [learn list](#sarathi-learn-list) · [learn judge](#sarathi-learn-judge-fingerprint-verdict) · [learn fix](#sarathi-learn-fix---test-path---clone-dir) · [lessons](#sarathi-lessons-acceptretire-id) · [init](#sarathi-init) · [refresh](#sarathi-refresh-path) · [mcp](#sarathi-mcp) · [jobs, approve, guard-approval](#sarathi-jobs-job-sarathi-approve-job-and-sarathi-guard-approval) · [here](#sarathi-here--assisted-mode) · [Environment variables](#environment-variables) · [Examples](#examples)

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
checks pass, run the security review, deliver, and then run the free retro
([learning mode](../learning.md)). The planned loop is
printed first, each stage with `+` or `-` and its reason, and again at the
approval only if it grew. See [the loop](../loop.md).

**Request**

| Flag | Default | Meaning |
| --- | --- | --- |
| `prompt` | | The request, in plain words. Give a prompt, `--issue`, or both |
| `--issue` | | Start from a ticket: a GitHub issue URL, `owner/repo#N`, a Jira key, or a saved issue JSON file. A prompt given as well adds instructions. See [ticket input](../concepts.md#ticket-input-and-discovery) |
| `--repo` | `.` | Repository to work in (one per run) |
| `--contract FILE` | | Use a saved contract (from `sarathi contract --out`) instead of deriving one. It is still linted and its callers still checked. The run skips discovery, research, design and the plan gate, which made it |
| `--resumes RUN_ID` | | With `--contract`: this run continues RUN_ID, and `sarathi show` adds up the whole build (cost and time over every run). Found on its own when `--contract` is the `contract.json` a usage-limit stop saved in its run folder |

**The loop**

| Flag | Default | Meaning |
| --- | --- | --- |
| `--loop` | `auto` | How the run picks its stages: `auto` (one small model call, capped at $0.10; the rules if it fails), `rules` (free keyword rules), `full` (every stage) |
| `--research` | `auto` | Research stage (requirements for a business request): `auto` lets the planner decide, `off` never, `always` every run |
| `--design` | `auto` | Design stage (how this repo should make the change): `auto`, `off`, `always`. With `off`, a failed attempt doesn't add design either |
| `--security` | `auto` | Security review of the finished change, part of the floor for every code change. `off` only by your choice, with a warning. `always` is accepted and today behaves like `auto`, since every code change already gets the review |
| `--research-web` | off | Let the research stage search and fetch the web, and look for existing tools (prior art) whenever it runs on a change, recording what it found or why it found none |
| `--research-budget` | none | A hard cost cap for the research stage, in USD. Without the flag the stage spends from the run's shared pool |
| `--design-budget` | none | The same for the design stage |
| `--security-budget` | none | A hard cost cap per security review round, in USD. One round's cap is the reserve, kept back only when the plan has the security review; without the flag the reserve is 5% of `--budget`, at least $0.10 ($10 of $200). Delivery needs no reserve |
| `--security-rounds` | `2` | Times high or critical security findings may send the work back, within `--max-attempts`, before the run stops as `stuck` |
| `--no-scanners` | off | Don't run bandit, gitleaks or semgrep on the changed files, even when installed |
| `--no-retro` | off | Skip the retro after the run (learning mode's free checks of the run's record) |
| `--no-lessons` | off | Don't give the run the lessons you accepted for this repo (`sarathi lessons`) |

**Discovery** (runs when the loop planner picks `explore`)

| Flag | Default | Meaning |
| --- | --- | --- |
| `--no-explore` | off | No discovery agent: don't explore MCP servers, local tools or workspace repos before the contract. See [ticket input and discovery](../concepts.md#ticket-input-and-discovery) |
| `--no-mcp` | off | Discovery agent: don't ask the MCP servers already set up |
| `--no-local-tools` | off | Discovery agent: don't run local tools (`kubectl`, `helm`, `gh`, ...) |
| `--no-workspace` | off | Discovery agent: don't read the workspace's other repos |
| `--mcp-config FILE` | | Another MCP config file (JSON with `mcpServers`) to read as well; repeatable |
| `--explore-budget` | none | A hard cost cap for the discovery agent, in USD. Without the flag the agent spends from the run's shared pool |
| `--no-relevance` | off | Keep everything discovery found instead of dropping what reviewers call unrelated |

**Review council**

| Flag | Default | Meaning |
| --- | --- | --- |
| `--council` | `auto` | Review council at the plan and change gates. `auto`: the loop planner picks the seats (0 to 4 reviewers per gate), and the contract's risk can add seats. `1`, `2` or `3`: both gates, with that many seats from scope, tests and impact, in that order. `off`: no council at either gate; the security review stays. See [review council](../council.md) |
| `--council-model` | `$SARATHI_COUNCIL_MODEL`, else `--model` | Model for the reviewers and the security review. With `--council off`, the security review uses `$SARATHI_COUNCIL_MODEL`, else `--model` |

**Budget and attempts**

| Flag | Default | Meaning |
| --- | --- | --- |
| `--budget` | `200` | Cost cap for the whole run, in USD: one pool every stage spends from. When the plan has the security review, one round's cap is kept back as a reserve for it, so attempts and optional stages spend only the rest. Each call also holds back $0.50, or 5% of the cap if less, for a last turn that runs over. No model call starts with less than $0.10. If what is left can't cover another attempt, the run stops as `over_budget` before starting it, with the reason |
| `--no-budget` | off | No cost cap and no reserve: every stage spends what it needs. Spend is still recorded, stage flags are still hard caps, and the run still stops after `--max-attempts` or when it stalls. An error together with `--budget` |
| `--budget-buffer` | `0` | USD the run may spend on top of `--budget`, only to finish work already started: an attempt in flight, the security review and delivery. Nothing new starts on it. Using it prints a warning and is stored with the run. See [budget](../budget.md) |
| `--max-attempts` | `3` | Fresh attempts before the run fails. Whatever the budget, the run also stops as `stuck` when two attempts in a row fail at least as many checks as the best attempt so far |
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

It uses the default $200 pool. The planner is capped at $0.10, discovery,
research and design spend from the pool unless their flags set hard caps, and contract derivation and the plan-gate council are not capped mid-call. For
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
the planner picked, and then the run's [scorecard](../budget.md#scorecard):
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

## `sarathi status` and `sarathi statusline`

`sarathi status [--repo PATH] [--json] [--since TIME] [--audit]` prints one line on where Sarathi
stands for a repo: an assisted contract, a run waiting for approval, or the newest run.
`--json` adds `line`, `notices` (alerts and finishes after `--since`) and `now`; the
plugin's mod uses it. With `--json`, `--audit` adds `audit`: the run's activity rows in
time order (stages, paid model calls, checks, verdicts, gates) and `left_usd`, which
the mod's side panel draws. `sarathi statusline` is the command for Claude Code's
`statusLine` setting: it reads the session's JSON on stdin and never fails.

## `sarathi retro <run-id>`

Learning mode, pass 1, on a run already recorded. Every run ends with a retro
unless `--no-retro`; this command runs one again, for example on a run from an
older version. It calls no model and costs nothing. Thirteen rule-based detectors
read the run's record (plan graph, event log, job record, stage effects) and
list what went wrong, each with its evidence:

| Detector | Fires when |
| --- | --- |
| `policy_refusal` | the check policy refused a contract check or a reviewer's check |
| `contract_rejected` | the run failed at the contract step, or its contract was sent back two or more times before it got through |
| `check_cannot_run` | a check errored for an environment reason (missing command, network, port, timeout) |
| `late_check_failure` | a check got through the contract step and the gate, then could not run in the work |
| `crash` | the run, or a single stage, ended with an exception; a usage or rate limit is its own class |
| `stage_bloat` | research gave more than 30 requirements or 20 open points, or the contract has more than 45 checks |
| `cost_mismatch` | the job record, the run, its nodes and its cost log disagree on spend |
| `promise_not_kept` | a reviewer's checks never reached the contract: asked for and none added with no reason, added and then dropped, or every one it proposed refused |
| `flag_ignored` | `--research-web` was on and research recorded no prior-art search, or no research stage ran at all |
| `stall_or_repeat` | the stall guard fired, the same checks failed twice, or check refinement ran |
| `stage_no_effect` | an optional stage cost $0.10 or more and changed nothing (a hint for this project, not a bug) |
| `over_cap` | the run spent more than its cap and its buffer |
| `check_unpaid` | a check never ran because its review reached its own cap before it answered (advisory ones fail quietly) |

The retro adds a `retro` node to the plan graph, writes `retro.json` beside
`scorecard.json`, fills the scorecard's `learning` section, and adds each
incident to the local learning queue (`$SARATHI_HOME/learning/queue.jsonl`).
The same incident seen in another run adds a sighting, not a new entry.

| Flag | Meaning |
| --- | --- |
| `--json` | Print the retro as JSON |
| `--no-queue` | Only print: don't queue what it finds, and don't record the retro on the run or write `retro.json` |
| `--evidence FP` | Print what one finding rests on, as JSON: the finding, the records it names, the contract's checks and their last results. For the `retro-reviewer` subagent; reads only |

A finding marked `needs_judgment` (today: `promise_not_kept`) is a candidate the rules flag but can't
settle. The plugin's `/sarathi:retro` asks the read-only `retro-reviewer` subagent about it, and its
verdict lands on the learning queue as `confirmed` or `unconfirmed`.

Exit code: 0; 2 when the run, or with `--evidence` a single matching finding, is not found.

## `sarathi learn list`

The learning queue: every incident the retros found, sorted by the number of
runs it was seen in, then by when it was last seen. An incident's status is
`new`, `confirmed`, `unconfirmed`, `regressed`, `filed`, `fixed` or
`dismissed`. Nothing in it is filed anywhere. Filing an issue from it is your
decision. No command dismisses, files or fixes an incident yet.

| Flag | Meaning |
| --- | --- |
| `--all` | Also show fixed and dismissed incidents |
| `--json` | Print the queue as JSON |

## `sarathi learn judge <fingerprint> <verdict>`

Records a reviewer's verdict on one queued incident: `confirmed` or `unconfirmed`, with `--reason` and
`--by` (default `retro-reviewer`). A unique start of the fingerprint is enough. An incident you dismissed,
filed or fixed keeps its status; dismissing one is yours to do, never a reviewer's.

Exit code: 0; 2 for a verdict other than `confirmed` or `unconfirmed`, or when no single incident
matches.

## `sarathi learn fix --test PATH --clone DIR`

Gets a self-build run ready for one Sarathi bug. It calls no model and starts
nothing. It checks that:

- `--clone` is a separate clone of the sarathi repo, not the Sarathi that is
  running (the commander never edits itself);
- the repro test is under `tests/learned/` and fails on the clone now, on an
  assertion (a test that errors while importing reproduces nothing);
- the repro test does not call protected code itself. If it does, no self-fix
  can pass, so nothing is prepared: it writes the bug up for a person
  (`needs-person-<test name>-<short commit>.md` in the same folder), says which
  protected code the test calls, and exits with 3. Protected code the test reaches only through
  unprotected code does not count.

Then it writes a seeded contract to
`$SARATHI_HOME/learning/fixes/fix-<test name>-<short commit>.json`, with four blocking
checks: `repro-passes` (the repro test passes), `suite-passes` (the whole suite
passes), `lint` (`ruff check src tests`) and `protected-unchanged` (nothing on
the protected list changed, checked by the installed `learnguard` so the worker
can't edit the list it is checked against). The protected code and the repro
test are also the contract's protected paths. It prints the `sarathi run ...
--contract ... --budget 20` command that starts the fix, with no `--yes`, so
you still approve the contract before any work. Add `--pr` to that command for a
draft pull request, and label it `learned` so CI's learned-guard workflow
checks the protected list.

Exit code: 0 when the run is prepared; 2 when it is not (not a separate clone,
the test isn't under `tests/learned/`, or it doesn't fail on an assertion);
3 when the repro calls protected code and the bug needs a person.

| Flag | Meaning |
| --- | --- |
| `--test PATH` | The repro test, under `tests/learned/` in the clone |
| `--clone DIR` | A separate clone of the sarathi repo |
| `--summary TEXT` | One line on the bug, for the prompt and the contract |
| `--budget USD` | The fix run's budget (default 20) |

## `sarathi lessons [accept|retire <id>]`

What runs in one repo taught about running Sarathi there. The retro proposes a
lesson when an incident says something about the repo rather than about
Sarathi. Today only three detectors propose one: `policy_refusal` (a check
pattern the check policy refuses here), `check_cannot_run` (a missing command,
one that isn't executable, no network, a port in use, a timeout) and
`stage_no_effect` (a stage that keeps costing money and changing nothing). A proposed lesson is
never used. Once you accept it, later runs in the repo get it as a quoted note
for the contract writer and the worker; it never changes a plan, a contract or
a check on its own. A lesson not seen again for 30 days stops being used, and
a run uses at most 20.

Lessons live in `$SARATHI_HOME/projects/<repo folder name>-<8-character hash of its path>/lessons.jsonl`,
outside the repo. Only you accept or retire a lesson: the plugin's guard refuses both commands from
Claude Code. Exit code: 0; 2 when the id is missing or matches no single lesson.

| Argument or flag | Meaning |
| --- | --- |
| `accept <id>` | Use this lesson in later runs (a unique start of the id is enough) |
| `retire <id>` | Stop using it; the retro won't propose it again |
| `--repo PATH` | The repo (default: the current folder) |
| `--all` | Also show retired lessons |
| `--json` | Print the lessons as JSON |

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
hand. It refuses the agent running `sarathi approve`, `sarathi here
approve|reject|stop|record|gate` or `sarathi lessons accept|retire`, and writing
a job's `approval.json`, assisted-mode state, lessons files or the learning
queue.

Exit codes: `approve` gives 1 for an unknown job or one not waiting for
approval, and 2 without a real terminal; `jobs <job>` gives 1 for an unknown
job.

## `sarathi here …` (assisted mode)

For `/sarathi:here`, which works in your own Claude Code session ([assisted mode](../claude-code.md#assisted-mode-sarathihere)).
All take `--repo` (default: the current folder).

| Command | Does |
| --- | --- |
| `here begin [--prompt TEXT]` | Puts the task on record before its contract exists, so the status line and the audit panel show it from the start. Prints the lessons you accepted for this repo, for Claude Code to weigh before planning |
| `here note <step> <text>` | Records one step Claude Code took (`angles`, research, design, contract, work, review). It decides nothing, and the panel marks it as a note |
| `here schema` | Prints the contract's JSON format and an example, so a session never reads Sarathi's source to write one |
| `here propose <contract.json> [--prompt TEXT]` | Refused until the task's research is on record: an `angles` note (`here note angles ...`), at least 2 `research-expert` subagents (recorded by the PostToolUse hook), and a research note of 80 characters or more (`here note research ...`). Then checks the contract, adds the automatic checks and keeps it for your approval |
| `here approve` / `here reject` | Yours to run (`! sarathi here approve` in Claude Code); refused when Claude Code tries |
| `here record` | The plugin's PostToolUse hook: logs each file Claude Code changes and each reviewer's verdict, and puts a `retro-reviewer` verdict on the learning queue. Refused when Claude Code runs it itself |
| `here gate` | The plugin's Stop hook: runs the checks and sends Claude Code back while they fail |
| `here status [--json]` | The contract and where it stands |
| `here retro [--json] [--evidence FP]` | The retro of the repo's task, run again on its record; with `--evidence`, what one finding rests on, as JSON (reads only) |
| `here stop` | Ends assisted mode for the repo. Yours to run; refused when Claude Code tries |

Each task in assisted mode is also recorded as a run in `$SARATHI_HOME/sarathi.db` (research experts,
the contract, each Stop-hook check, each reviewer's verdict, how it ended), so `sarathi show` lists it
and the retro reads it. Its status is the task's (`started`, `approved`, `passed`, `stuck`, `stopped`).
The retro runs by itself when the task passes, gets stuck, is stopped or rejected. Recording never fails
the session: a write that fails is noted in the task's state (`record_error`). A `here` command that
fails exits with 1.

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
