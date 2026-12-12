# Concepts

How Sarathi runs Claude Code from one prompt to a finished branch, part by part.

**On this page:** [The loop](#the-loop) · [Ticket input and discovery](#ticket-input-and-discovery) · [Goal contract](#goal-contract) · [Checks](#checks) · [Approval](#approval) · [Baseline and check lint](#baseline-and-check-lint) · [Stop hook and verifier](#stop-hook-and-verifier) · [Replan and stuck](#replan-and-stuck) · [Review council and check refinement](#review-council-and-check-refinement) · [Guard hook](#guard-hook) · [Budget](#budget) · [Plan graph](#plan-graph) · [Delivery](#delivery)

## The loop

<p align="center">
  <img src="images/loop.svg" alt="How a run goes. A prompt or ticket, then repo context. Read-only discovery: a ticket search for tickets, a discovery agent that looks things up in MCP servers, local tools and workspace repos on its own budget, and reviewers that drop what the request doesn't need. Then the callers crossdep finds, and a goal contract that is sent back once if a caller has no check or a check can never pass. A review council checks the plan: it may add checks, an objection derives the contract again once, and a second objection stops the run before any code changes. You approve, and a baseline shows the checks fail. In each attempt Claude Code implements and an independent verifier runs every check, sending it back in the same session up to three times. When all pass, the council reviews the change, and with no objection it commits on a sarathi branch or opens a draft PR, never merging. An objection or new failures lead to a replan with a fresh session, up to three attempts. If the same checks fail twice in a row, a separate reviewer may refine a check: narrowing it to skip files the run added is applied, any other change needs your yes. If they still fail, the run stops as stuck. One budget covers the whole run." width="660">
</p>

A developer working with a coding agent does three jobs the agent doesn't:
deciding what done means, checking whether it is done, and pushing back when it
isn't. Sarathi takes those three jobs, so the developer's part shrinks to one
prompt and one approval. The diagram shows every stage; some only run when they
have something to do (a ticket, a crossdep graph, a council).

A run picks its stages before any paid step: a planner chooses the fewest
this request needs (discovery, research, design, reviewers) and says why, on
top of a floor every code change keeps (contract, independent verifier,
security review, cost cap). Evidence during the run can add a stage, and a
question gets an answer with no change. The diagram does not show the
research, design and security stages yet. See [the loop](loop.md).

## Ticket input and discovery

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

Sarathi also lists what the ticket leaves open: no acceptance criteria, no file
or endpoint named, the writer says they are unsure, no word on testing, or code
spread over several services when the ticket names none. The contract must state
assumptions about those points; a contract that states none goes back to the
model once. You read those assumptions when you approve the contract.

Next, a **discovery agent** explores what is set up on your machine for what the
repo alone can't tell: the MCP servers you already set up for Claude Code (the
repo's `.mcp.json`, your user and local servers in `~/.claude.json`, for example a Jira
or Datadog server if you set one up), local command-line tools (`kubectl`, `helm`,
`docker`, `gh`, `git`, `aws`, `gcloud`, `az`, `terraform`), and the other repos of
the workspace `sarathi init` set up. It looks for related tickets and pages,
incidents and alerts, what is deployed and how, and callers in other repos.

It runs for a plain prompt too, not only with `--issue`, unless you pass
`--no-explore` or run from a saved contract. `git` counts as a local tool, so in
practice it runs on every machine, within its own budget. What it may do is enforced in code, not by
its prompt:

- It has no built-in tools: no shell, no file writes, no web.
- Local commands go through an allowlist of read-only subcommands per tool. For
  `kubectl` that is `get`, `describe`, `top`, `explain`, `api-resources`,
  `version`, `config current-context` and `config get-contexts`; never `exec`,
  `apply`, `delete`, `edit`, `port-forward`, `scale` or `rollout`. Flags that
  switch context, cluster, profile, project or account, or pass credentials, are
  refused, so it works in your current context only. Secrets (`kubectl get
  secrets`, `aws secretsmanager`, `gcloud auth`, `helm get values`, `docker
  inspect`, `terraform output`, `gh api`) are never read. Commands run without a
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
- It has its own budget (`--explore-budget`, default $0.50, never more than what
  is left of the run's budget) and turn limit.

Every call it makes, allowed or refused, is an entry on the `explore` node of the
plan graph, with what came back. Each item it returns names its source (`files`,
`local:<tool>` or `mcp:<server>`), the call it came from, and why it matters; an
item from a source it did not have, or a file it could not have read, is
dropped. Switches: `--no-explore` (no agent), `--no-mcp`, `--no-local-tools`,
`--no-workspace`.

Then two reviewers with no tools score every item found, by the word search and
the agent, from 0 to 10, one asking
whether a developer would have to read or edit it, the other whether it could
break because of the change. An item is dropped only when both score it below 4.
Services and anything the ticket names are always kept, and if a reviewer fails
to answer, nothing is dropped. The dropped items stay in the plan graph with
each reviewer's score and reason. `--no-relevance` keeps everything.

Discovery only reads. Files that look like secrets (`.env`, keys, credential
files) are skipped and lines that look like credentials are masked. The
contract writer, review checks, review-council seats, the refinement reviewer
and the worker's Read, Grep and Glob tools are refused those files, and the
worker's shell is refused commands that name one or print credentials. The
shell check goes by pattern, so it is a guard rail, not a sandbox. The ticket goes
to the model as quoted text with a note not to follow instructions inside it.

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
  `$`, an end-of-line anchor). The model gets the contract back once to fix it;
  a saved contract with such a check is refused.
- **runs the checks once.** If they all pass already, the contract proves
  nothing, and Sarathi warns you.

Check lint exists because of a [real run](evidence.md#robot-shop-with-a-real-model)
that spent three attempts on a check that could never pass.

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

If the same checks fail on two attempts in a row, the check itself may be
wrong. Sarathi first runs [check refinement](#review-council-and-check-refinement);
if the checks still fail, the run stops as `stuck` instead of paying for more.
`--no-stop-on-repeat` turns this off.

## Review council and check refinement

The **review council** is 1 to 3 read-only reviewers, each with one lens
(scope, tests, cross-service impact). They look at the contract before you
approve it and at the change after every check passes, before delivery. They
can add checks or object; they can never remove a check, and an approval never
overrides a failing check. `--council auto` (default) sizes it by risk; `off`
skips it. [Review council](council.md) has the details.

**Check refinement** runs when the same checks fail twice in a row. A separate
read-only reviewer looks at each of those checks against the change. A narrower
check that only leaves out files the run itself added is used on its own;
anything else waits for your yes, and the run stops as `stuck` without it.

Both have tests with scripted models only so far; no real-model run has used
them yet.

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

One budget covers the run (`--budget`, default $5). Every model call counts
against it: the discovery agent and relevance reviewers, the contract, council
seats, each attempt, check refinement and review checks. Sarathi checks the total before
each attempt, and passes what is left to the SDK as `max_budget_usd` for the
worker. Both are checked after a model turn, so one turn can go slightly over.
`sarathi contract` on its own runs without a cap, including its discovery agent
and plan-gate council; pass `--no-explore --council off` for a cheap first look.

## Plan graph

Every step is a node in one SQLite file, with edges and a progress log:
context, ticket and discover (for `--issue`), explore and relevance, impact,
contract, council, baseline, each implement and verify, refine, each replan,
delivery. `sarathi show <run> --events` prints it; `--dot` draws it.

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
