# Set up once, start from Claude Code

`sarathi init` prepares a folder of repos in one step, and lets Claude Code hand
tasks to Sarathi so you don't type `sarathi run` yourself. You still approve every
contract before any code changes.

**On this page:** [Set up a workspace](#set-up-a-workspace) · [Start a run from Claude Code](#start-a-run-from-claude-code) · [Install the plugin by hand](#install-the-plugin-by-hand) · [Who approves](#who-approves) · [Keep the graph fresh](#keep-the-graph-fresh) · [Assisted mode](#assisted-mode-sarathihere) · [See where it stands](#see-where-it-stands) · [Where things live](#where-things-live)

## Set up a workspace

Keep your repos under one parent folder, for example `~/code/payments`,
`~/code/web`, `~/code/loadgen`. Then:

```bash
pip install -e .          # from a clone, until sarathi-agent is on PyPI
sarathi init --workspace ~/code
```

> **Don't `pip install sarathi`.** That name on PyPI is an unrelated project.
> Sarathi isn't on PyPI yet; install it from source as in the
> [quickstart](quickstart.md#install).

Example output (your paths and versions will differ):

```
[ok  ] workspace: /home/you/code: 3 repos under it (payments, web, loadgen)
[ok  ] crossdep: crossdep 0.2.4 at ~/.local/state/sarathi/bin/crossdep (downloaded release v0.2.4, checksum verified)
[skip] model pass: offline readers only. Structure docs and semantic search need a model: run `sarathi init --docs` to add them
[ok  ] crossdep scan: 3 repo(s): 6 services, 15 edges (1 flagged) in 0.4s -> ~/.local/state/sarathi/workspaces/code-1a2b3c4d/crossdep.db
[ok  ] Claude Code: /usr/local/bin/claude 2.1.346 (Claude Code)
[ok  ] model access: Claude Code is signed in (claude.ai)
[ok  ] config: ~/.local/state/sarathi/config.json
[ok  ] Claude Code entry: wrote the sarathi MCP server to /home/you/code/.mcp.json
```

What it does, in order:

1. **Finds the repos.** The folder itself if it is a repo, otherwise every git
   repo up to two levels down (`--depth`). It skips hidden folders,
   `node_modules`, `vendor` and build output, and a clone of Sarathi itself
   (the quick start puts it next to your code; its examples would add fake
   services). `--exclude NAME` leaves out another repo; `init` prints what it
   left out, and `refresh` keeps the list.
2. **Gets crossdep.** It uses `--crossdep PATH`, then a `crossdep` on your `PATH`
   (0.2.0 or newer), then a copy it downloaded before. Otherwise it downloads the
   release this Sarathi version is tested with (`--crossdep-version`, or `latest`)
   from crossdep's GitHub releases, checks its SHA-256 against the release's
   `checksums.txt`, and keeps only the binary. `--no-download` turns downloads off.
3. **Builds one cross-service graph** of all the repos with `crossdep scan`. The
   scan is rule-based and needs no model. The database lives in Sarathi's state
   folder, never inside a repo.
4. **Checks Claude Code** is installed and has model access, and says what to do
   if not. `init` itself never calls a model.
5. **Writes the config**, so every `sarathi run`, `contract` and `verify` inside
   the folder finds the graph without flags.
6. **Registers the Claude Code entry point** (below).

It is safe to run again: it reuses the binary, keeps other servers in
`.mcp.json`, and replaces the workspace's entry in the config.

`--docs` adds crossdep's model pass: per-service structure docs and semantic
search. It uses the same model access as Claude Code (`claude -p`), unless you
set `CROSSDEP_MODEL` or `CROSSDEP_LLM`, so it costs a little. Runs reuse the docs
afterwards without another model call.

## Start a run from Claude Code

`init` gives Claude Code three ways to reach Sarathi. Pick one with
`--claude-code`:

| Mode | What it changes | Where it works |
| --- | --- | --- |
| `project` (default) | Adds the `sarathi` MCP server to `.mcp.json` in the workspace folder | When you open Claude Code in that folder. Claude Code asks you once to allow the server |
| `plugin` | Installs the Sarathi plugin: the MCP server, `/sarathi:run`, `/sarathi:here`, `/sarathi:status`, `/sarathi:retro`, `/sarathi:lessons`, the stage skills and reviewer agents, the approval guard below and a status mod | Everywhere. Changes your user settings, so `init` asks first |
| `user` | `claude mcp add --scope user sarathi` | Everywhere. Changes your user settings, so `init` asks first |
| `none` | Nothing | Use `sarathi run` from a terminal |

Pick one mode. With two, Claude Code sees two copies of the same tools. The
plugin starts `sarathi mcp` and its approval hook by name, so `sarathi` must be
on the `PATH` Claude Code starts with: `pipx install -e .` from your clone does
that (`pipx install sarathi-agent` once it is on PyPI). After a `pip install` into
a virtualenv you have not activated, `init --claude-code plugin` stops and says
so instead of installing a plugin that cannot start. `project` and `user` write
the full path of the `sarathi` command that `init` finds on your `PATH`; when
there is none, they write the full path of the Python that runs `init`, with
`-m sarathi`. Either way they work from a virtualenv as is.

Then, in Claude Code, ask in your own words:

```
> have sarathi rename the payment /pay endpoint to /checkout
```

or, with the plugin, `/sarathi:run rename the payment /pay endpoint to /checkout`.

The plugin's commands:

| Command | Does |
| --- | --- |
| `/sarathi:run <task>` | Starts a background run (below) |
| `/sarathi:status [job id]` | Where a run stands |
| `/sarathi:here <task>` | [Assisted mode](#assisted-mode-sarathihere): the work stays in your session |
| `/sarathi:retro [run id]` | The retro of a run (see [learning mode](learning.md)) |
| `/sarathi:lessons [accept\|retire <id>]` | This repo's lessons; accepting one is yours to type |
| `/sarathi-status`, `/sarathi-audit` | From the plugin's mod: the status line on demand, and the audit panel ([below](#see-where-it-stands)) |

Claude Code calls the `start_run` tool. Sarathi starts in the background, reads
the repo and the graph, and writes the goal contract. Claude Code then shows you
the contract in a dialog: **Approve and start** or **Reject**. On approve, the run
goes on in the background; ask Claude Code how it is going, or use
`/sarathi:status`. It ends like any run: on a branch, or a draft PR with
`open_pr`.

The MCP tools:

| Tool | Does |
| --- | --- |
| `start_run` | `task` or `issue` (a GitHub issue, Jira key or exported issue, as for `run --issue`), and optionally `repo`, `budget_usd` (default 200), `open_pr`, `max_attempts`, `wait_seconds`. Derives the contract, asks you, starts on your yes |
| `approve_contract` | Shows a waiting contract to you again |
| `run_status` | State, contract, plan graph, cost, and the branch or PR |
| `list_runs` | Runs started this way |
| `stop_run` | Stops a run |

A run works in one repo. Opened at the workspace folder, Claude Code picks the
repo the task is about; the graph still covers callers in the other repos.

## Install the plugin by hand

`sarathi init --claude-code plugin` installs the plugin for you. To do it
yourself, first make sure `sarathi` is on the `PATH` Claude Code starts with
(`pipx install -e .` from your clone). Then, inside Claude Code:

```
/plugin install sarathi --marketplace vaibhav1805/sarathi
```

or from a shell:

```bash
claude plugin install sarathi --marketplace vaibhav1805/sarathi
claude plugin uninstall sarathi       # to remove it
```

With an older Claude Code, add the marketplace first:
`claude plugin marketplace add vaibhav1805/sarathi`, then
`claude plugin install sarathi@sarathi`.

## Who approves

The contract is yours to approve, not the agent's that asked for the run.

- **The dialog.** Sarathi asks with MCP elicitation, which Claude Code shows to
  you in the terminal. The agent only sees whether you approved.
- **No dialog.** If the client can't show one, the agent gets the contract and is
  told that you approve with `sarathi approve <job>` in a terminal of your own.
  That command refuses to run without a real terminal, so an agent's shell tool
  can't use it.
- **Bound to the text you saw.** The approval names the SHA-256 of the contract.
  If the contract file changes afterwards, the run does not start.
- **A guard rail in the plugin.** A `PreToolUse` hook denies the agent running
  `sarathi approve` or writing a job's `approval.json`. It catches mistakes; it is
  not a sandbox, so keep runs in a container as [Safety](../README.md#safety)
  says.

A contract nobody answers expires after an hour and nothing runs. When the same
checks fail twice, a background run still applies a narrower check that only
leaves out files the run itself added. Any other change a reviewer proposes needs
a person, so the run doesn't apply it and stops as `stuck` (or `failed` on its
last attempt).

From a terminal:

```bash
sarathi jobs                 # runs started from Claude Code
sarathi jobs <job>           # one run, with its log
sarathi approve <job>        # read the contract, then approve or reject
```

## Keep the graph fresh

<p align="center">
  <img src="images/refresh.svg" alt="How the service map stays current, with no model call. sarathi refresh runs git fetch in each repo, then always rescans. It never pulls, merges or checks out. Every run checks without fetching. If HEAD moved, edits are uncommitted, or repos were added or removed, the workspace is rescanned; otherwise the map is used as is. Repos behind upstream get a warning." width="760">
</p>

Before every run, Sarathi checks whether the map still matches your code, with no
network and no model:

- **Commits and checkouts.** A repo whose `HEAD` moved since the scan.
- **Edits you haven't committed.** Changed tracked files, staged or not, and new
  files git doesn't ignore. Sarathi keeps only a digest of the diff, on your
  machine; it never reads the contents of untracked files.
- **New or removed repos.** A repo cloned into the folder later is added, and one
  you deleted is dropped. Repos left out with `--exclude` stay out.

If anything changed, it rescans first (offline readers, seconds for a few repos).
crossdep has no per-repo rescan yet, so the whole workspace is rescanned; cross-repo
edges and repo-qualified names depend on every repo anyway.

`sarathi refresh` first runs `git fetch` in each repo, with your own git
credentials, then always rescans the whole workspace. It makes no model call:

```bash
sarathi refresh ~/code             # git fetch each repo, then rescan; no model call
sarathi refresh ~/code --no-fetch  # skip the fetch
```

The fetch only updates remote-tracking branches such as `origin/main`. It never
pulls, merges, checks out or touches your files, and it never prompts for a
password (a remote that needs one is reported and skipped). The map always shows
your local code, so when a repo is behind its upstream Sarathi warns at refresh and
at the start of each run, and records the counts in the run's plan graph. Pull
yourself when you want teammates' changes in.

`--no-refresh` on `run`, `contract` or `verify` skips the automatic rescan.
`--crossdep-db` or `$CROSSDEP_DB` still override the workspace's graph. Structure
docs from `sarathi init --docs` are not rewritten by a rescan, because that calls a
model; run `sarathi init --docs` again when services change a lot.

## Assisted mode: `/sarathi:here`

With the plugin, `/sarathi:here <task>` keeps the work in your own Claude Code
session instead of a background run. It is labelled **assisted** because Claude Code,
not Sarathi, drives the steps; Sarathi only holds the contract and the gate.

0. Claude Code puts the task on record (`sarathi here begin`) and notes each step it
   takes (`sarathi here note <step> "<what was decided>"`), so the status line and the
   audit panel show the task from its first moment, not only once a contract exists.
   `begin` also prints the lessons you accepted for this repo, for Claude Code to weigh
   before it plans.
1. Research comes first, on every task, and it is a council. Claude Code picks the
   angles worth researching from (users, comparable products, UX, technology, risks),
   runs one `research-expert` subagent per angle and merges what they find into
   requirements. Sarathi refuses a contract until the angles, at least two experts and a
   research note of 80 characters or more are on record. It can check that these exist;
   it cannot check that the research is good, so read it in the audit panel. Claude Code
   then uses the `design` and `goal-contract` skills and proposes the contract:
   `sarathi here propose <file> --prompt "<task>"`. The format comes from
   `sarathi here schema`; the skills never read Sarathi's source.
2. You read it and approve it yourself, in the prompt: `! sarathi here approve`
   (or `! sarathi here reject`). Claude Code may not approve for you: the
   approval guard refuses those commands from it.
3. Claude Code works to the contract. Each time it tries to stop, the plugin's
   Stop hook runs the contract's checks (`sarathi here gate`) and sends it back
   with the failures. When it still fails after 5 tries, the contract is marked
   stuck and the session may stop.
4. Once the checks pass, the Stop hook still holds the session until a
   `product-reviewer` subagent has judged the latest files against the research
   requirements and answered `VERDICT: approve`. An objection, or a change after the
   review, sends Claude Code back.
5. It also asks the council and security reviewers as subagents
   (`council-scope`, `council-tests`, `council-impact`, `security-reviewer`), then reports.
6. When the task ends (passed, stuck, stopped or rejected), Sarathi runs its free retro
   on the task's record, which is kept as a run like any other. Lessons it proposes wait
   for you: `/sarathi:lessons` lists them, and only you accept one
   (`! sarathi lessons accept <id>`); the guard refuses Claude Code's own attempts. See
   [learning mode](learning.md).

`sarathi here status` shows the contract and where it stands; `sarathi here stop`
ends it. What assisted mode does not have: the budget pool, the stall guard and the
hidden checks of a full run, because Claude Code's own session spends the money.
Use `/sarathi:run` when you want those.

## See where it stands

Two ways to see a run, or an assisted contract, without asking:

**Status line (any Claude Code).** A plugin can't set Claude Code's status line,
so add it to `~/.claude/settings.json` yourself:

```json
{ "statusLine": { "type": "command", "command": "sarathi statusline" } }
```

It shows one line for the repo the session is in, for example
`sarathi · verify · try 2 · $14.20/$200 · 31/35 checks`: the stage, the attempt,
what the run has spent against its pool, and how many of the contract's checks
pass. In assisted mode it reads `sarathi:here · work · try 2 · 2/5 checks`. It is empty
when there is no run for the repo, or the last one finished more than 6 hours ago.

**The plugin's mod (Claude Code versions with mods).** The plugin's hooks module
(`plugin/hooks/register.jsx`) puts the same line under the prompt, refreshes it every
5 seconds, and shows a toast when something changes: a new warning, a council or
security alert, a budget stop, or the run or contract finishing. `/sarathi-status`
prints the line on demand. Sessions that Sarathi starts for its own stages
(`SARATHI_HARNESS=1`) show nothing. Both read `sarathi status --json`, so the
logic lives in `src/sarathi/livestatus.py` and is tested there.

**The audit panel.** The same mod draws a side panel, "Sarathi audit", that opens by
itself once the repo has a run and on `/sarathi-audit`. It lists what Sarathi did, in
time order, from the run store: each stage starting and ending with its cost, every
paid model call, each check's result, the council's and the security review's
verdicts, warnings and gate decisions, and what is left of the budget. In assisted
mode it shows the task beginning, each step Claude Code notes (research, design), the
contract, your decision, each file changed, each run of the checks and each reviewer's
verdict. A background run also lists each file the worker changed.
Rows are grouped under a header per stage and coloured by outcome (passes and approvals,
failures and objections, warnings and open points, spend, your own decisions), with a
tally of checks passing and failing at the top. Each stage says what it found, not only
that it ran: what discovery and exploration turned up, the research summary, its
requirements and each expert's findings, the design and its risks, the contract's checks,
and every reviewer's verdict and reason.
It only reads (`sarathi status --json --audit`); it starts and approves nothing. The
panel was written against the mod API and passes `claude plugin validate` and
`claude plugin test`, but check it on your own machine: a pane needs a surface that
draws panes (the desktop app, or a terminal of 144 columns or more).

## Where things live

Everything is under `$SARATHI_HOME`, by default `~/.local/state/sarathi`:

| Path | Holds |
| --- | --- |
| `config.json` | Workspaces, their repos, the crossdep binary |
| `bin/crossdep` | The downloaded crossdep |
| `workspaces/<name>-<hash>/crossdep.db` | The graph of one workspace |
| `jobs/<job>/` | Runs started from Claude Code: state, contract, approval, log |
| `sarathi.db` | Every run's plan graph and costs |
| `runs/<run id>/` | One run's `scorecard.json`, `retro.json` and, after a usage limit, `contract.json` |
| `here/` | Assisted-mode state for each repo |
| `learning/queue.jsonl` | The incident queue the retros fill |
| `learning/fixes/` | Contracts `sarathi learn fix` seeds, and its needs-a-person write-ups |
| `projects/<repo name>-<hash>/lessons.jsonl` | One repo's lessons |

`.mcp.json` in the workspace folder holds the full path of the `sarathi` command
(or of the Python that ran `init`), so commit it only if everyone's path matches. When the workspace is a single repo,
`.mcp.json` lands inside that repo: `init` lists it in `.git/info/exclude`, so a
run never commits it, and leaves a `.mcp.json` the repo already tracks alone
(use `--claude-code plugin` or `user` there). Delivery also skips an untracked
`.mcp.json` that holds Sarathi's entry, for repos set up before this.

To undo `init`: remove the `sarathi` entry from `.mcp.json` (or run
`claude mcp remove sarathi` for the `user` mode, or
`claude plugin uninstall sarathi` for the plugin), and
delete `$SARATHI_HOME` if you want the graphs and run history gone too.

**Next:** [Concepts](concepts.md)
