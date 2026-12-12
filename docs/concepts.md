# Concepts

How Sarathi runs Claude Code from one prompt to a finished branch, part by part.

**On this page:** [The loop](#the-loop) · [Ticket input and discovery](#ticket-input-and-discovery) · [Goal contract](#goal-contract) · [Checks](#checks) · [Approval](#approval) · [Baseline and check lint](#baseline-and-check-lint) · [Stop hook and verifier](#stop-hook-and-verifier) · [Replan and stuck](#replan-and-stuck) · [Guard hook](#guard-hook) · [Budget](#budget) · [Plan graph](#plan-graph) · [Delivery](#delivery)

## The loop

<p align="center">
  <img src="images/loop.svg" alt="Sarathi's loop: prompt, repo context, goal contract, your approval, a baseline run of the checks, then Claude Code implements. When it tries to stop, the Stop hook runs the verifier. Failing checks send it back in the same session; passing checks end on a branch or draft PR. If it is still failing, Sarathi replans with a fresh session, and stops as stuck if the same checks fail twice, or when attempts or budget run out." width="760">
</p>

A developer working with a coding agent does three jobs the agent doesn't:
deciding what done means, checking whether it is done, and pushing back when it
isn't. Sarathi takes those three jobs, so the developer's part shrinks to one
prompt and one approval.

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
repo's `.mcp.json`, your user and local servers in `~/.claude.json`, so Jira,
Confluence, Datadog and the like), local command-line tools (`kubectl`, `helm`,
`docker`, `gh`, `git`, `aws`, `gcloud`, `az`, `terraform`), and the other repos of
the workspace `sarathi init` set up. It looks for related tickets and pages,
incidents and alerts, what is deployed and how, and callers in other repos.

It runs for a plain prompt too, not only with `--issue`, whenever there is
something beyond the repo to look at. What it may do is enforced in code, not by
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
  shell, with a timeout, and without Sarathi's model credentials.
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
files) are skipped, lines that look like credentials are masked, and the
contract writer and reviewers are refused reads of those files. The ticket goes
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
It's the only point where Sarathi waits for you, and the best moment to fix a
vague prompt: tighten a check, protect a test, add something out of scope.
`--yes` skips it for unattended runs. Without a terminal, `run` refuses to start
unless `--yes` is given.

## Baseline and check lint

Before any work, Sarathi:

- **lints** each check for patterns that can never match, such as a `$` in the
  middle of a `grep -E` pattern (inside double quotes the shell turns `\$` into
  `$`, an end-of-line anchor). The model gets the contract back once to fix it;
  a saved contract with such a check is refused.
- **runs the checks once.** If they all pass already, the contract proves
  nothing, and Sarathi warns you.

Both exist because of a [real run](evidence.md#robot-shop-with-a-real-model)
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

If the same checks fail on two attempts in a row, the run stops as `stuck`
instead of paying for more: the check itself may be wrong.
`--no-stop-on-repeat` turns this off.

## Guard hook

A PreToolUse hook on every worker tool call:

- denies file edits (Write, Edit, MultiEdit, NotebookEdit) outside the repo or to
  protected paths;
- denies shell commands matching `git push`, `gh pr merge` or `gh pr create`,
  `sudo`, `git reset --hard`, `git clean -f`, and anything touching `.sarathi`.

Shell commands are matched by pattern, so a determined worker can get around
them. It is a guard rail; the container is the boundary. Protected single
functions are also fingerprinted before work and re-checked after every attempt.

## Budget

One budget covers the run (`--budget`, default $5). Every model call counts
against it: the contract, each attempt, reviews. Sarathi checks the total before
each attempt, and passes what is left to the SDK as `max_budget_usd` for the
worker. Both are checked after a model turn, so one turn can go slightly over.
`sarathi contract` on its own runs without a cap.

## Plan graph

Every step is a node in one SQLite file, with edges and a progress log:
context, ticket and discover (for `--issue`), explore and relevance, impact, contract, baseline, each implement and verify, each replan,
delivery. `sarathi show <run> --events` prints it; `--dot` draws it.

<p align="center">
  <img src="images/robot-shop-run.svg" alt="Plan graph of a real robot-shop run: context, impact (callers web, load, load-gen), contract with 10 checks and 3 callers covered, baseline failing as expected, then three implement and verify rounds, each passing 9 of 10 checks with web-caller-updated failing, and a note that the check's regex could never match." width="420">
</p>

## Delivery

When all blocking checks pass, Sarathi creates `sarathi/<run>`, commits every
non-ignored change in the working tree (except `.sarathi/`), and leaves your
checkout on that branch. With `--pr` it pushes and opens a **draft** pull
request. `--no-deliver` leaves the changes uncommitted. Sarathi never merges.

**Next:** [Cross-service changes](cross-service.md)
