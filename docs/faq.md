# FAQ

**On this page:** [Is it really autonomous?](#is-it-really-autonomous) · [How is it different from /goal, Ralph loops or Aider?](#how-is-it-different-from-goal-ralph-loops-or-aider) · [Can it take a business request?](#can-it-take-a-business-request) · [Does it learn from past runs?](#does-it-learn-from-past-runs) · [Does it merge?](#does-it-merge) · [What runs on my machine?](#what-runs-on-my-machine) · [Why did my run stop as stuck?](#why-did-my-run-stop-as-stuck) · [What if I hit a usage limit?](#what-if-i-hit-a-usage-limit) · [Why did the baseline warn me?](#why-did-the-baseline-warn-me) · [Can a weak contract pass?](#can-a-weak-contract-pass) · [Does it work with other coding agents?](#does-it-work-with-other-coding-agents) · [Can I run it in CI?](#can-i-run-it-in-ci) · [What does a run cost?](#what-does-a-run-cost)

## Is it really autonomous?

After one approval, yes. You write a prompt (or point it at a ticket) and approve
the contract; from then on Sarathi asks nothing more of you, with one exception:
if a reviewer proposes changing a check that keeps failing, it asks before
using it. It drives Claude Code, checks the
result, sends the agent back, replans, and delivers or stops on its own.
`--yes` skips the approval too, for unattended runs. We recommend keeping it:
approval is where a vague prompt gets corrected, and it costs you one read.

## How is it different from `/goal`, Ralph loops or Aider?

They all keep an agent going. They differ in who decides it's done, and in
whether the loop changes with the request. As of December 2026 (`/goal` and the
Ralph plugin change fast):

| | Who writes "done" | Who checks it | Callers of the changed code | Sized to the request | Ends on |
| --- | --- | --- | --- | --- | --- |
| Claude Code alone | Nobody | The agent itself | Not covered | You steer it, prompt by prompt | Local edits |
| Claude Code `/goal` | You write the condition | A small model reads the transcript; it doesn't run commands or read files ([docs](https://code.claude.com/docs/en/goal)) | Not covered | Same loop every time | The session's edits |
| Ralph Loop plugin | You write the prompt | Stops when Claude prints a completion promise or hits the iteration limit ([page](https://claude.com/plugins/ralph-loop)) | Not covered | Same loop every time | The session's edits |
| Aider `--auto-test` | You give `--test-cmd` | Your test command, after each edit ([docs](https://aider.chat/docs/usage/lint-test.html)) | Not covered | Same loop every time | Edits in your repo |
| **Sarathi** | A model drafts a contract, you approve it | Sarathi runs every check in its own subprocess on every stop, then a security review | Every caller up to 2 hops is checked or waived, before any code ([how](cross-service.md)) | A planner picks the stages each request needs and says why ([the loop](loop.md)) | A branch or draft PR |

Aider runs a real command too, so "done" there isn't the agent's word either.
The difference is who writes the check: with Aider you bring a test command;
Sarathi writes the checks from your request, shows them to you before any code,
and covers the callers of the changed code in other services.

<p align="center"><img src="images/before-after.svg" alt="Two loops side by side. A coding agent alone: a vague prompt, 'done' is never written down, the agent writes code and decides it is done (the same model judges its own work), and you notice the tests still fail and push back yourself. With Sarathi: the same vague prompt becomes a goal contract you approve once, the agent writes code, independent checks (commands, files, patterns) decide done instead of the agent's word, a failure sends Sarathi's push-back to the agent, and a pass ends on a branch or draft PR that you review and merge." width="620"></p>

A Claude Code Stop hook can already run a script, so the hook alone isn't the
point. Sarathi adds what goes around it: deriving the checks from a vague prompt
and showing them to you, refusing checks that can never pass, protecting the
tests the agent could weaken, checking callers in other services, replanning,
a security review, running only the stages a request needs, and one budget for
the run.

## Can it take a business request?

Yes, within limits. A business request is one written in product terms that
names no code, like "let returning customers get 10% off their cart". The rules
planner spots one by its words ("customers", "KPI", "so that ..."); the model
planner (`--loop auto`) reads the whole request. Such a request adds discovery,
research and design before the contract, and a scope reviewer at both council
gates. Research turns it into requirements and the points it leaves open. The
contract must state assumptions about those points; one that states none is sent
back once.

Either way, the result is a change in this repo or an answer about it. Sarathi
doesn't do market research, write documents or change anything outside the
repo. `python examples/business_demo.py` shows one offline, with scripted
models.

## Does it learn from past runs?

Yes, with limits. See [learning mode](learning.md).

- **A free retro after every run.** Thirteen fixed detectors read the run's
  record, with no model call, for things that went wrong: a check that could not
  run, a crash, a stage that cost money and changed nothing, spend that doesn't
  add up. `sarathi retro <run>` shows them; `--no-retro` skips it.
- **A local queue.** Each incident lands in `$SARATHI_HOME/learning/queue.jsonl`;
  the same incident seen again adds a sighting. `sarathi learn list` shows it.
  Nothing is filed anywhere; that stays with you.
- **Lessons about the repo,** such as "checks here must not push" or "the design
  stage changed nothing here". They start as proposed. `sarathi lessons` lists
  them, and a lesson reaches later runs, as a quoted note for the contract writer
  and the worker, only after you accept it.
- **Self-fix for Sarathi's own bugs.** Given a failing repro test,
  `sarathi learn fix` prepares a fix run on a separate clone of Sarathi. It calls
  no model and starts nothing. It refuses when the repro reaches protected code
  (the budget, approval, check policy, hooks, verifier, reviewers, learning
  mode), and the contract it seeds checks that none of that changed. You start
  the run and approve its contract as usual.

The loop planner itself still picks stages without looking at earlier runs.
Learning mode has run only in scripted tests in CI so far.

## Does it merge?

No. The furthest it goes is a draft pull request with `--pr`. You review and
merge.

## What runs on my machine?

- **Claude Code**, with edits accepted inside the repo.
- **The contract's checks**: shell commands a model wrote, run with
  `shell=True`.
- **git.** `sarathi refresh` also runs `git fetch` in each workspace repo, with
  your git credentials; it never pulls, merges or checks out. Runs check whether
  the service map is current without fetching.
- **The discovery agent's read-only lookups**, when the planner picks discovery:
  your local tools (`kubectl`, `gh`, `aws` and others on an allowlist) and the
  MCP servers you already set up. `--no-explore` turns them off.
- **Read-only model sessions** for the planner, research, design, council
  reviewers and the security review. With `--research-web` (off by default),
  the research stage may also search and fetch web pages.
- **bandit, gitleaks and semgrep**, only if they are already installed, on the
  changed files before the security review. `--no-scanners` turns them off.
  Sarathi installs nothing.

Run Sarathi in a disposable container with only the repo mounted, start from a
clean checkout, and keep unrelated credentials out of the environment. See
[SECURITY.md](../SECURITY.md).

## Why did my run stop as stuck?

Two things stop a run as `stuck`:

- **The same checks failed on two attempts in a row.** A council objection
  counts as a failing check, so the same objection twice stops the run too.
- **The run stalled:** two attempts in a row failed at least as many checks as
  the best attempt so far.
- **The security review still finds high or critical problems** after
  `--security-rounds` rounds of fixes (default 2), within `--max-attempts`
  (default 3). The findings are in the warning.

When checks repeat, that usually means the check is wrong, not the code. Before
stopping, a separate reviewer looks at each failing check against the change. If the check only fails because it also reads a file
the run added (a new test that names the old value, for example), Sarathi runs it
again without that file and carries on. Any other change to a check needs your
yes: in a terminal Sarathi asks, unattended it stops and prints the proposal.

Read the failing check and any proposal in `sarathi show <run> --events`, fix it
in a saved contract, and rerun with `--contract`. `--no-refine` skips the
reviewer; `--no-stop-on-repeat` keeps going instead of stopping.

Keep Sarathi's state file outside the repo (the default). A repo-wide search
also reads it, and it holds the contract's own text.

If you ran the demo without `pip install -e ".[dev]"`, it's pytest missing.

## What if I hit a usage limit?

The run stops cleanly: it is marked `stopped`, not `failed`, and its stop
reason says a usage or rate limit was reached. What it spent is kept, the
work so far stays in the repo uncommitted, and the approved contract is saved
beside the scorecard (`runs/<run id>/contract.json`). Once the limit resets,
run again with `--contract` and that file; the stop reason gives the path.
This covers the 5-hour and weekly limits of a subscription, a rate limit the
SDK stopped retrying, and an API account out of credit.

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

The model's tokens, nothing else. Real runs so far (SDK estimates): $0.27 for a
small bug fix, $0.50 for the robot-shop rename that passed on its first attempt,
and $2.15 over all four robot-shop runs, failures included. See
[evidence](evidence.md).

Those runs came before the discovery agent, the review council and the
self-shaping loop, so a default run today makes more model calls. The real
cost of a default run today hasn't been measured.

`--budget` caps the whole run (default $200). It is one shared pool that every
model call spends from; the loop planner is capped at $0.10. When the plan has a
security review, one round's cap (5% of `--budget`, at least $0.10, or
`--security-budget`) is kept back for it, and each call holds back $0.50, or 5%
of the cap if that is less. The [budget](budget.md) page covers stage caps, the
buffer, `--no-budget` and the stall guard.
