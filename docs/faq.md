# FAQ

**On this page:** [Is it really autonomous?](#is-it-really-autonomous) · [How is it different from /goal, Ralph loops or Aider?](#how-is-it-different-from-goal-ralph-loops-or-aider) · [Does it merge?](#does-it-merge) · [What runs on my machine?](#what-runs-on-my-machine) · [Why did my run stop as stuck?](#why-did-my-run-stop-as-stuck) · [Why did the baseline warn me?](#why-did-the-baseline-warn-me) · [Can a weak contract pass?](#can-a-weak-contract-pass) · [Does it work with other coding agents?](#does-it-work-with-other-coding-agents) · [Can I run it in CI?](#can-i-run-it-in-ci) · [What does a run cost?](#what-does-a-run-cost)

## Is it really autonomous?

After one approval, yes. You write a prompt (or point it at a ticket) and approve
the contract; from then on Sarathi asks nothing more of you, with one exception:
if a reviewer proposes changing a check that keeps failing, it asks before
using it. It drives Claude Code, checks the
result, sends the agent back, replans, and delivers or stops on its own.
`--yes` skips the approval too, for unattended runs. We recommend keeping it:
approval is where a vague prompt gets corrected, and it costs you one read.

## How is it different from `/goal`, Ralph loops or Aider?

They all keep an agent going. They differ in who decides it's done.

| | Who writes "done" | Who checks it | Callers of the changed code | Ends on |
| --- | --- | --- | --- | --- |
| Claude Code alone | Nobody | The agent ([docs](https://code.claude.com/docs/en/goal)) | Not covered | Local edits |
| Claude Code `/goal` | You write the condition | A small model reads the transcript; it doesn't run commands or read files ([docs](https://code.claude.com/docs/en/goal)) | Not covered | The session's edits |
| Ralph Loop plugin | You write the prompt | Stops when Claude prints a completion promise or hits the iteration limit ([page](https://claude.com/plugins/ralph-loop)) | Not covered | The session's edits |
| Aider `--auto-test` | You give `--test-cmd` | Your test command, after each edit ([docs](https://aider.chat/docs/usage/lint-test.html)) | Not covered | Edits in your repo |
| **Sarathi** | A model drafts a contract, you approve it | Sarathi runs the checks in its own subprocess on every stop | Every caller up to 2 hops is checked or waived, before any code ([how](cross-service.md)) | A branch or draft PR |

A Claude Code Stop hook can already run a script, so the hook alone isn't the
point. Sarathi adds what goes around it: deriving the checks from a vague prompt
and showing them to you, refusing checks that can never pass, protecting the
tests the agent could weaken, checking callers in other services, replanning,
and one budget for the run.

## Does it merge?

No. The furthest it goes is a draft pull request with `--pr`. You review and
merge.

## What runs on my machine?

Claude Code (with edits accepted inside the repo), the contract's checks (shell
commands a model wrote, run with `shell=True`), git, and the discovery agent's
read-only lookups with your local tools (`kubectl`, `gh`, `aws` and others on an
allowlist) and the MCP servers you already set up. `--no-explore` turns the
lookups off. Run Sarathi in a
disposable container with only the repo mounted, start from a clean checkout,
and keep unrelated credentials out of the environment. See
[SECURITY.md](../SECURITY.md).

## Why did my run stop as stuck?

The same checks failed on two attempts in a row. That usually means the check is
wrong, not the code. Before stopping, a separate reviewer looks at each failing
check against the change. If the check only fails because it also reads a file
the run added (a new test that names the old value, for example), Sarathi runs it
again without that file and carries on. Any other change to a check needs your
yes: in a terminal Sarathi asks, unattended it stops and prints the proposal.

Read the failing check and any proposal in `sarathi show <run> --events`, fix it
in a saved contract, and rerun with `--contract`. `--no-refine` skips the
reviewer; `--no-stop-on-repeat` keeps going instead of stopping.

Keep Sarathi's state file outside the repo (the default). A repo-wide search
also reads it, and it holds the contract's own text.

If you ran the demo without `pip install -e ".[dev]"`, it's pytest missing.

## Why did the baseline warn me?

Every blocking check already passed before any work. The contract can't tell a
finished change from an untouched repo, so it proves nothing. Tighten it.

## Can a weak contract pass?

Yes. The baseline catches checks that already pass, and check lint catches
checks that can never pass, but a check can still be too loose. That's what
your approval is for. For callers, Sarathi enforces that each one has a check,
not that the check is strong.

## Does it work with other coding agents?

Not yet. Sarathi drives Claude Code through the Claude Agent SDK and its hooks.

## Can I run it in CI?

Yes, with `--yes` (there is no terminal to approve in) and an API key, gateway,
Bedrock or Vertex credentials as repository secrets. See
[model access](model-access.md). This repo's own "Real model demo" workflow is
an example.

## What does a run cost?

The model's tokens, nothing else. Real runs so far: $0.27 for a small bug fix,
$0.50 for the robot-shop rename that passed on its first attempt, and $2.15 over
all four robot-shop runs, failures included. See [evidence](evidence.md). Those
runs had no discovery agent or review council, which are now on by default and
add model calls. `--budget` caps the whole run (default $5).
