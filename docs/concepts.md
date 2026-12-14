# Concepts

How Sarathi runs Claude Code from one prompt to a finished branch, part by part.

**On this page:** [The loop](#the-loop) · [Ticket input and discovery](#ticket-input-and-discovery) · [Goal contract](#goal-contract) · [Checks](#checks) · [Approval](#approval) · [Baseline and check lint](#baseline-and-check-lint) · [Stop hook and verifier](#stop-hook-and-verifier) · [Replan and stuck](#replan-and-stuck) · [Review council and check refinement](#review-council-and-check-refinement) · [Guard hook](#guard-hook) · [Budget](#budget) · [Scorecard](#scorecard) · [Plan graph](#plan-graph) · [Delivery](#delivery)

## The loop

<p align="center">
  <img src="images/loop.svg" alt="How a run goes. A prompt or ticket, then repo context, with the service map rescanned if code changed. The loop planner picks stages and says why, then applies your flags and the floor. Read-only discovery comes first when picked. The callers from crossdep add the impact seat. Research and design run for business requests and features. Then the goal contract, sent back once if a caller is not covered or open points get no assumption. The plan-gate council may add checks or block the run. You approve, and a baseline shows the checks fail. In each attempt Claude Code implements and an independent verifier runs every check. When all pass, the change-gate council reads the diff, then the security review runs. With no high findings, it commits on a sarathi branch or opens a draft PR, never merging. Failures, objections or high findings trigger a replan in a fresh session, running design once first if it was not planned. After 3 attempts the run stops as failed. Repeated failures, or high findings after 2 rounds, stop it as stuck. One budget, default $200, covers the run, or none with --no-budget." width="700">
</p>

A developer working with a coding agent does three jobs the agent doesn't:
deciding what done means, checking whether it is done, and pushing back when it
isn't. Sarathi takes those three jobs, so the developer's part shrinks to one
prompt and one approval.

A run picks its stages before any paid step: a planner chooses the fewest this
request needs (discovery, research, design, reviewers) and says why, on top of
a floor every code change keeps (contract, independent verifier, security
review, cost cap). Evidence during the run can add a stage. Dashed boxes in the diagram are the stages that run
only when picked. [The loop](loop.md) has the planner, the floor and what can
be added during a run.

## Ticket input and discovery

### Reading a ticket

`sarathi run --issue <ticket>` starts from a ticket instead of a prompt. Sarathi
reads GitHub issues with `gh` (or the REST API) and Jira issues by key or from a
saved JSON export. Then, before any model is called, it looks for what the
ticket touches:

- code and docs that use the ticket's words, rare words weighted most, with the
  best matching lines,
- nodes of the Graphify code graph, when `graphify-out/graph.json` exists,
- recent commits on those files, and commits whose message uses the same words
  (PR numbers kept),
- the services that own that code, from crossdep, and their callers.

Each item carries the reason it was picked. The ticket and the findings are two
nodes in the [plan graph](#plan-graph), so you can see what the contract was
derived from. `sarathi discover --issue <ticket>` prints the same list without
calling a model.

### What a ticket leaves open

Sarathi also lists what the ticket leaves open: no acceptance criteria, no file
or endpoint named, the writer says they are unsure, no word on testing, or code
spread over several services when the ticket names none. The research stage and
a design decision can add open points too. The contract must state assumptions
about those points; a contract that states none goes back to the model once.
You read those assumptions when you approve the contract.

### The discovery agent

Next, a **discovery agent** explores what is set up on your machine for what the
repo alone can't tell: the MCP servers you already set up for Claude Code (the
repo's `.mcp.json`, your user and local servers in `~/.claude.json`, for example a Jira
or Datadog server if you set one up), local command-line tools (`kubectl`, `helm`,
`docker`, `gh`, `git`, `aws`, `gcloud`, `az`, `terraform`), and the other repos of
the workspace `sarathi init` set up. It looks for related tickets and pages,
incidents and alerts, what is deployed and how, and callers in other repos.

It runs when the [loop planner](loop.md) picks it. The rules planner picks it
for a ticket, a business request, or a request that names no file,
route or service.
`--no-explore` turns it off, and a run with a saved contract (`--contract`)
skips it. What it may do is enforced in code, not by its prompt:

- It has no built-in tools: no shell, no file writes, no web.
- Local commands go through an allowlist of read-only subcommands per tool. For
  `kubectl` that is `get`, `describe`, `top`, `explain`, `api-resources`,
  `version`, `config current-context` and `config get-contexts`; never `exec`,
  `apply`, `delete`, `edit`, `port-forward`, `scale` or `rollout`. Flags that
  switch context, cluster, profile, project or account, or pass credentials, are
  refused, so it works in your current context only. Secrets (`kubectl get
  secrets`, `aws secretsmanager`, `gcloud auth`, `helm get values`, `docker
  inspect`, `terraform output`, `gh api`) are never read. `gh search` must name
  a repo or an owner (`--repo`, `--owner`), so a query never goes to all of
  GitHub. Commands run without a
  shell, with a timeout, and without `ANTHROPIC_*`, `CLAUDE_CODE_*`, `OPENROUTER*` or
  `SARATHI_*` variables. Cloud credentials stay, so the tools work in your
  current context.
- Command output is cleaned before the model sees it: environment variable
  values are hidden, and lines that look like credentials (tokens, keys,
  passwords, URLs with a password in them) are masked.
- Files are read through Sarathi's own tools, only inside the repo and the
  workspace's repos, never hidden folders (except CI config such as `.github`)
  and never files that look like secrets.
- MCP tools are allowed only when their names read as lookups (`get`, `list`,
  `search`, `read`, ...). Anything that sounds like a write (`create`, `update`,
  `comment`, `transition`, ...) is refused before it runs. Sarathi never installs,
  adds or signs in to a server.
- It spends from the run's shared pool unless `--explore-budget` sets a hard
  cap (see [Budget](#budget)), and has a turn limit.

If the discovery agent fails (an error, or no answer), the run warns that it
went on without it, and the stage is recorded as failed, not as a stage that
found nothing.

Every call it makes, allowed or refused, is an entry on the `explore` node of the
plan graph, with what came back. Each item it returns names its source (`files`,
`local:<tool>` or `mcp:<server>`), the call it came from, and why it matters; an
item from a source it did not have, or a file it could not have read, is
dropped. Switches: `--no-explore` (no agent), `--no-mcp`, `--no-local-tools`,
`--no-workspace`.

### Relevance review

Then two reviewers with no tools score every item found, by the word search and
the agent, from 0 to 10, one asking whether a developer would have to read or edit it, the other whether it could
break because of the change. An item is dropped only when both score it below 4.
Services and anything the ticket names are always kept, and if a reviewer fails
to answer, nothing is dropped. The dropped items stay in the plan graph with
each reviewer's score and reason. `--no-relevance` keeps everything.

### Secrets

Discovery only reads. Files that look like secrets (`.env`, keys, credential
files) are skipped and lines that look like credentials are masked. These are
refused those files too:

- the contract writer and review checks,
- the research and design stages,
- review-council seats and the security reviewer,
- the refinement reviewer,
- the worker's Read, Grep and Glob tools.

The worker's shell is refused commands that name a secret file or print
credentials. The shell check goes by pattern, so it is a guard rail, not a
sandbox. The ticket goes to the model as quoted text with a note not to follow
instructions inside it.

## Goal contract

A model reads your prompt and the repo (file list, README, conventions, test
commands, and callers if [crossdep](cross-service.md) is present) and writes a
contract in a strict JSON shape. A trimmed example from the demo:

```json
{
  "goal": "slugify transliterates accented Latin letters to ASCII instead of dropping them",
  "services": [],
  "criteria": [
    {"id": "accents-fixed", "kind": "command", "blocking": true,
     "description": "'Crème Brûlée' becomes 'creme-brulee'",
     "run": "python -c \"from textkit import slugify; assert slugify('Crème Brûlée') == 'creme-brulee'\""},
    {"id": "accent-test-exists", "kind": "file_exists", "blocking": true,
     "description": "A regression test for accented titles exists", "path": "tests/test_unicode.py"},
    {"id": "readable", "kind": "review", "blocking": false,
     "description": "The fix is easy to read", "question": "Is the change minimal and idiomatic?"}
  ],
  "waivers": [],
  "assumptions": ["Only Latin accents need transliteration"],
  "out_of_scope": ["Non-Latin transliteration (Cyrillic, CJK)"],
  "protected_paths": ["tests/test_slugify.py"]
}
```

- **criteria** are the checks. **services** lists the services whose API or
  behaviour the change alters; with crossdep, their callers must be covered.
- **waivers** name callers deliberately left unchecked, each with a reason.
- **protected_paths** are files, globs, or single functions (`path::name`) the
  worker must not edit, such as the tests it could otherwise weaken.

A malformed contract goes back to the model once with the error. If it is still
malformed, the run stops before any code is written.

## Checks

| Kind | Passes when | Decides done? |
| --- | --- | --- |
| `command` | The shell command exits with `expect_exit` (default 0) | Yes |
| `file_exists` | The path exists | Yes |
| `file_contains` | The file matches the regular expression | Yes |
| `review` | A fresh, read-only model answers yes | Advisory by default |
| `function_unchanged` | A protected `path::name` is byte-for-byte unchanged (added by Sarathi) | Yes |
| `impact_scope` | Every changed service with callers is declared or covered (added by Sarathi) | Yes |

Every contract needs at least one **blocking** check that is not a review. A
review can be marked blocking, but it never runs in the Stop hook, and it can
never be the only blocking check. A model reviewer can be talked round by the
same transcript that convinced the worker; a command can't.

## Approval

The contract is printed with `Run the worker against this contract? [y/N]`.
It's the one question at the start, and the best moment to fix a vague prompt:
tighten a check, protect a test, add something out of scope. `--yes` skips it
for unattended runs. Without a terminal, `run` refuses to start unless `--yes`
is given.

Sarathi asks once more only if a reviewer proposes changing a check that keeps
failing (see [check refinement](#review-council-and-check-refinement)). `--yes`
does not skip that question; without a terminal Sarathi doesn't ask and stops
instead.

## Baseline and check lint

Before any work, Sarathi:

- **lints** each check for patterns that can never match, such as a `$` in the
  middle of a `grep -E` pattern (inside double quotes the shell turns `\$` into
  `$`, an end-of-line anchor), and for commands the check policy will refuse
  to run, such as `git push`. The model gets the contract back once to fix it;
  a saved contract with such a check is refused.
- **runs the checks once.** If they all pass already, the contract proves
  nothing, and Sarathi warns you.

Check lint exists because of a [real run](evidence.md#robot-shop-with-a-real-model)
that spent three attempts on a check that could never pass. The policy part
exists because a gitsplit build passed the plan council with a check that
pushed to a local remote, then stopped at 19 of 20 checks after $21 of work.

## Stop hook and verifier

Claude Code runs with a [Stop hook](https://code.claude.com/docs/en/hooks).
When the worker tries to end its turn, Sarathi runs every deterministic check
itself, in a subprocess from the repo root, with timeouts, a command deny list,
and model credentials stripped from the environment. If any blocking check
fails, the worker is told exactly which ones and keeps going in the same
session, up to 3 times per attempt.

The worker's own claims never decide done. Its last summary is passed to the
next attempt only as context.

## Replan and stuck

If an attempt ends with checks still failing, Sarathi starts a fresh Claude Code
session whose brief carries the failing checks and the last summary, up to
`--max-attempts` (default 3).

If the plan had no design stage, a failed attempt adds it once before the next
attempt, with the failing checks in view (not when only reviewer objections
failed). See [the loop](loop.md#stages-added-during-a-run).

If the same checks fail on two attempts in a row, the check itself may be
wrong. Sarathi first runs [check refinement](#review-council-and-check-refinement);
if the checks still fail, the run stops as `stuck` instead of paying for more.
`--no-stop-on-repeat` turns this off. High or critical security findings follow
their own limit: they send the work back at most `--security-rounds` times
(default 2), within `--max-attempts`, and then the run stops as `stuck`. After `--max-attempts` with
checks still failing, the run ends as `failed`.

## Review council and check refinement

The **review council** is 0 to 4 read-only reviewers at the plan gate and 0 to
3 at the change gate, each with one lens (scope, tests, cross-service impact,
and security at the plan gate only). The loop planner picks
the seats, and the contract's risk can add more. A trivial change skips the plan
gate and a local change skips the change gate, unless that risk adds seats.
The reviewers look at the contract before you approve it and at the change
after every check passes, before delivery. They can add checks or object; they
can never remove a check, and an approval never overrides a failing check.
`--council auto` (default) works this way; `off` skips both gates.
[Review council](council.md) has the details.

The **security review** runs on every code change after the change gate: one
read-only reviewer, given the output of bandit, gitleaks or semgrep when they
are already installed. See [the loop](loop.md#security-review).

**Check refinement** runs when the same checks fail twice in a row. A separate
read-only reviewer looks at each of those checks against the change. A narrower
check that only leaves out files the run itself added is used on its own;
anything else waits for your yes, and the run stops as `stuck` without it.

All three have tests with scripted models only so far; no real-model run has
used them yet.

## Guard hook

A PreToolUse hook on every worker tool call:

- denies file edits (Write, Edit, MultiEdit, NotebookEdit) outside the repo or to
  protected paths (single functions, `path::name`, are checked after each
  attempt instead);
- denies shell commands matching `git push`, `gh pr merge` or `gh pr create`,
  `sudo`, `git reset --hard`, `git clean -f`, and anything touching `.sarathi`.

Shell commands are matched by pattern, so a determined worker can get around
them. It is a guard rail; the container is the boundary. Protected single
functions are also fingerprinted before work and re-checked after every attempt.

## Budget

One budget covers the run (`--budget`, default $200). Every model call counts
against it: the loop planner (`--loop auto`, capped at $0.10), the discovery
agent and the relevance reviewers, research and design, the contract and
review checks, council seats, each attempt, each security review round, and
check refinement.

**One shared pool.** No stage has a share of the budget. Discovery, research,
design, the council, the worker and review checks all spend from the same pool,
so a stage that needs more simply uses more, and the run stops when the pool is
used up. A stage flag (`--explore-budget`, `--research-budget`,
`--design-budget`) is an optional hard cap for that stage; it is never more than
what is left of the pool. The stage's node on the plan graph records its cap and
whether a flag or the pool set it.

**No call on less than $0.10.** A model call that reaches its cap mid-answer is
paid for and gives nothing back, so no call starts with less than $0.10 left for
it. A stage with less is skipped with a warning. An attempt with less is not
started. A review check with less is not run; neither is one that reaches its
cap mid-answer, which the SDK reports as an error and Sarathi turns into a
failed check with that reason instead of a crash. When every check that failed
was a review check the budget could not pay for, the run stops as `over_budget`
with that reason instead of trying again, and leaves the change in the working
tree.

**No budget.** `--no-budget` runs with no cap and no reserve: every stage may
spend what it needs. Spend is still recorded on every node and in the
scorecard, stage flags are still hard caps, and the run still stops after
`--max-attempts` or when it stalls. `--budget` and `--no-budget` together are an
error.

**The stall guard.** When two attempts in a row fail at least as many checks as
the best attempt so far, the run stops as `stuck` and says so, with a budget or
without. Security review rounds don't count toward it.

**The reserve.** A change that passes its checks still needs the security
review before it can be delivered. So when the security review is on the plan,
one round's cap is kept back as a reserve (5% of `--budget`, at least $0.10;
$10 at $200; or `--security-budget`). Delivery is git only and needs none. Attempts, optional
stages, the council and check refinement can only spend what is left after the
reserve. Before each attempt Sarathi checks that amount: if nothing is left, or
less than the last attempt cost, the run stops as `over_budget` before starting
an attempt it can't finish, and says so. The first attempt has no earlier cost
to go by, so it only needs $0.10 left to spend. The security review itself
only starts when one full round's cap is left (counting the buffer); with less,
the run stops as `over_budget` before it, says how much was left and how much a
round needs, and leaves the change in the working tree. When the change council
is picked but the money for optional work is gone by the time a change passes,
the council's review of the change is skipped with a warning, and the change
still goes on to the security review and delivery.

**The buffer.** `--budget-buffer` (default 0) is an amount the run may spend on
top of `--budget`, only to finish work it already started: an attempt in
flight, the security review of a change that passed, and delivery. No new
attempt, optional stage or council review starts on the buffer. When a run uses
it, the run prints a warning and the amount is stored with the run. With no
buffer, a change that passes with the cap already spent stops as `over_budget`
before the security review, undelivered, with the reason.

Contract derivation, check refinement and the relevance review are not capped
mid-call. The worker gets what is left after the reserve as the SDK's
`max_budget_usd`, and each capped stage gets its cap the same way. So does each
review check: it gets what is left after the reserve, or, when it re-checks a
change with the security findings, what is left of the cap and the buffer. A
review check with less than $0.10 left is not run, and fails with that reason. The
SDK checks after a model turn, so one turn can go over. So the pool keeps one
turn's worth back from every call, $0.50 or 5% of the cap, whichever is less,
and a run ends inside its cap and buffer. If a run still spends past them, it
says so in a warning, and the retro flags it as `over_cap`.

**Where the money went.** Every dollar sits on a plan-graph node, including the
planner, the relevance review, contract derivation, review checks (on the
verification that ran them) and check refinement. `sarathi show <run>` prints
spend by stage, the cap, the buffer used and the reserve. When money stopped
the run, its last line says why, and the same reason is in the run's warnings
and log.

The pool, the reserve, the buffer, `--no-budget` and the stall guard have run
only with scripted models, in tests.

The SDK reports what a model call cost only when the call finishes. If a run is
killed mid-call (Ctrl-C, `kill`, a stopped job), that call's dollars are not in
the run's cost. Sarathi records the tokens the call had used so far on the
run's log instead, and marks the run `stopped`. A run whose process died without
a chance to say so (`kill -9`, a crash, a closed laptop) is marked `stopped` the
next time any `sarathi` command opens the state file.

`sarathi contract` uses the default $200 pool. Discovery, research and design
spend from it unless their flags set hard caps, the planner is capped at $0.10,
and contract derivation and the plan-gate council are not capped mid-call. For the cheapest first look, pass `--loop rules
--no-explore --research off --design off --council off`.

## Scorecard

Every run measures itself. When a run ends it writes `scorecard.json`, and
`sarathi show <run>` prints it:

| Field | What it records |
| --- | --- |
| `checks` | Blocking checks passed of the total at the last verification, how many failed before any work (the baseline), the attempts, and how often the Stop hook and the verifier each sent the work back |
| `findings` | Council and security findings: raised, fixed (a blocking finding the same reviewer no longer raised when it looked again), dismissed (it did not block; kept as a note) and still open |
| `stages` | Which stages ran, what each cost and which changed the outcome (the run's `stage_effects`) |
| `cost` | The total, the spend per stage, spend that is on no stage (`unattributed_usd`, 0 for new runs), the cap, the buffer and how much of it was used, and the reserve |
| `questions` | Gates that asked you (the contract approval, a check a reviewer wanted replaced), how many you approved, and contract edits (checks refined, checks reviewers added) |
| `time` | Wall clock in all and per stage |
| `learning` | What the run's retro found: incidents by detector, how many were new to the learning queue and how many seen before, and its model cost (0: the retro calls no model). See `sarathi retro` |

The scorecard is kept in the run store, **outside the repo the run changed**:
`runs/<run id>/scorecard.json` beside the state file (so under `$SARATHI_HOME`
by default), and on the run's row in the state file. If the state file is
inside the repo, the file goes under `$SARATHI_HOME` instead. It is built from
the plan graph and the log alone, so `sarathi show` can also print one for a
run that was stopped or crashed.

The `learning` section is new in scorecard version 2.

A scorecard has no baseline. It says what one run did; it can't show that
Sarathi did better than Claude Code alone.

## Plan graph

Every step is a node in one SQLite file, with edges and a progress log:
context, ticket and discover (for `--issue`), loop (the planned stages, each
stage added during the run, and the record of which stages changed the
outcome), explore and relevance, impact, research, design, contract, council,
baseline, each implement and verify, security, refine, each replan, delivery. `sarathi show <run> --events` prints it; `--dot`
draws it.

<p align="center">
  <img src="images/robot-shop-pass.svg" alt="Plan graph of the robot-shop run that passed: 12 of 12 checks on attempt 1, $0.50 in all. Context, then callers of payment (web, load, load-gen). The first contract draft had no check for web or load-gen and was sent back. The second draft had 12 checks covering all 3 callers ($0.34 for both drafts). The baseline passed 6 of 12 before any work, as expected. Attempt 1 edited payment, web and load-gen and added a route test ($0.16), verification passed 12 of 12, and the change was committed on a sarathi branch." width="300">
</p>

## Delivery

When all blocking checks pass, Sarathi creates `sarathi/<run>`, commits every
non-ignored change in the working tree (except `.sarathi/`, `__pycache__`,
`.pytest_cache`, `.ruff_cache`, `node_modules` and `*.pyc`), and leaves your
checkout on that branch. With `--pr` it pushes and opens a **draft** pull
request. `--no-deliver` leaves the changes uncommitted. Sarathi never merges.

**Next:** [Cross-service changes](cross-service.md)
