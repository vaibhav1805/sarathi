# Learning mode

Every run teaches the next one, and you decide what sticks.

When a run finishes, or crashes, Sarathi looks back at it for free: a set of
fixed rules reads the run's record and lists what went wrong. What it finds
goes two ways. Hints about your repo become **lessons** that later runs use,
but only once you accept them. Bugs in Sarathi itself go on a local **learning
queue**, and `sarathi learn fix` can prepare a guarded run that fixes one,
which you approve like any other.

Nothing here calls a model, files an issue, or changes a plan on its own.

**On this page:** [The retro](#the-retro) · [The learning queue](#the-learning-queue) · [Lessons](#lessons) · [Fixing Sarathi itself](#fixing-sarathi-itself) · [In Claude Code](#in-claude-code) · [Limits](#limits)

<p align="center">
  <img src="images/learning.svg" alt="Learning mode. Every finished run (passed, failed or stuck, from sarathi run or from /sarathi:here), and every crash, gets a retro: fixed detectors read the run's record for refused checks, crashes, cost mismatches, stalls and stages that cost money and changed nothing. The retro is free, calls no model and never changes the run's outcome. Its findings go two ways. On the left, hints for this repo become proposed lessons, kept outside the repo. You accept a lesson with sarathi lessons accept and its id; the agent cannot, and you can retire one at any time. Accepted lessons reach the next runs in this repo as notes for the contract writer and the worker. They never change a check, at most 20 are used, and one not seen for 30 days stops being used. On the right, every incident goes to the local learning queue, listed by sarathi learn list; nothing is filed unless you file it. For a Sarathi bug, a repro test in tests/learned/ that fails on an assertion goes to sarathi learn fix. It calls no model and works on a separate clone. If the repro tests protected code, it stops with a write-up for a person and nothing spent. Otherwise it seeds a contract: the repro and the whole suite pass, ruff passes, and the protected list is unchanged. You approve that contract through the sarathi run command it prints, with a $20 budget cap by default. The self-build run ends on a branch or a draft pull request; labelled learned, CI reruns the base branch's protected-code check, and you review and merge." width="760">
</p>

## The retro

Every finished or crashed run ends with a retro, unless you pass `--no-retro`.
So does every `/sarathi:here` task in Claude Code. A run you interrupt, or one
stopped by a usage limit, gets none; run `sarathi retro <run id>` on it. It costs nothing: thirteen rule-based
detectors read the run's plan graph, event log, job record and stage effects.

| Detector | Looks for |
| --- | --- |
| `policy_refusal` | a contract or reviewer check the check policy refused |
| `contract_rejected` | a run that failed at the contract step, or a contract sent back two or more times before it got through |
| `check_cannot_run` | a check that errored for an environment reason (missing command, network, port, timeout) |
| `late_check_failure` | a check that passed the contract step and the gate, then could not run during the work |
| `crash` | the run, or one stage, ended with an exception (a usage or rate limit is its own class, not a bug) |
| `stage_bloat` | research with more than 30 requirements or 20 open points, or a contract with more than 45 checks |
| `cost_mismatch` | the job record, the run, its nodes and its cost log disagree on spend |
| `promise_not_kept` | a reviewer's checks never reached the contract (the one detector that needs a judgment call) |
| `flag_ignored` | `--research-web` was on but no prior-art search, or no research stage, ran |
| `stall_or_repeat` | the stall guard fired, the same checks failed twice, or check refinement ran |
| `stage_no_effect` | an optional stage cost $0.10 or more and changed nothing |
| `over_cap` | the run spent more than its cap and its buffer |
| `check_unpaid` | a check never ran because its review hit its own cap first |

The run prints one line with the count, for example
`retro: 2 incident(s) ...; see sarathi retro <run id>`. The retro writes
`retro.json` beside the run's scorecard and fills the scorecard's `learning`
section ([scorecard](budget.md#scorecard)). It never changes how the run ended.

```bash
sarathi retro <run-id>          # run it again, or on an older run
sarathi retro <run-id> --json
```

## The learning queue

Every incident lands on a local queue at `$SARATHI_HOME/learning/queue.jsonl`
(by default `~/.local/state/sarathi/learning/`). The same incident seen in
another run adds a sighting instead of a new entry, so the list sorts by what
keeps happening.

```bash
sarathi learn list              # most-seen first
sarathi learn list --all --json
```

Nothing on the queue is filed anywhere. Filing an issue from it is your call.
For the one detector that needs judgment (`promise_not_kept`), the plugin's
read-only `retro-reviewer` subagent records a verdict, `confirmed` or
`unconfirmed`, with `sarathi learn judge`. No command dismisses an incident
yet.

## Lessons

Some incidents say something about your repo rather than about Sarathi: a
check pattern the policy refuses here, a tool that is missing here, a stage
that keeps costing money and changing nothing. For those the retro proposes a
**lesson**.

A proposed lesson is never used. You review it and accept it:

```bash
sarathi lessons                 # what this repo's runs proposed
sarathi lessons accept <id>     # use it in later runs
sarathi lessons retire <id>     # stop using it
```

An accepted lesson reaches the next runs in this repo as a quoted note for the
contract writer and the worker. It never changes a plan, a contract or a check
by itself. At most 20 are used per run, and one not seen again for 30 days
stops being used. `--no-lessons` turns them off for a run.

Lessons live outside your repo, under
`$SARATHI_HOME/projects/<repo>-<hash>/lessons.jsonl`. Only you accept or retire
one: the plugin's guard refuses both commands from Claude Code, and refuses
edits to the lessons and queue files.

## Fixing Sarathi itself

When the bug is in Sarathi, `sarathi learn fix` prepares a self-build run from
a failing repro test. It calls no model and starts nothing.

```bash
sarathi learn fix --test tests/learned/test_my_bug.py --clone ~/src/sarathi-fix
```

It first checks that:

- `--clone` is a separate clone of the sarathi repo, never the copy that is
  running;
- the repro test is under `tests/learned/` and fails on the clone now, on an
  assertion;
- the repro test doesn't call protected code itself. If it does, no self-fix
  can pass, so it prepares nothing, writes the bug up for a person
  (`needs-person-*.md`) and exits with 3.

Then it writes a seeded contract with four blocking checks:

| Check | Passes when |
| --- | --- |
| `repro-passes` | the repro test passes |
| `suite-passes` | the whole test suite passes |
| `lint` | `ruff check src tests` passes |
| `protected-unchanged` | nothing on the protected list changed, checked by the installed `learnguard` |

It prints the `sarathi run ... --contract ... --budget 20` command that starts
the fix. That command has no `--yes`, so you still approve the contract before
any work. Add `--pr` for a draft pull request and label it `learned`; CI's
learned-guard workflow then reruns the **base branch's** protected-code check
against it.

**Protected code** is what a self-fix may never touch: the budget, the
approval gate, the check policy, the hooks and guard, the verifier and the
reviewers, the security review and scanners, the secret and tool allowlists,
and learning mode itself. Existing test functions are protected too.

## In Claude Code

With the [plugin](claude-code.md):

| Command | What it does |
| --- | --- |
| `/sarathi:retro [run id]` | Runs the retro and asks the read-only `retro-reviewer` subagent about judgment calls |
| `/sarathi:lessons` | Lists this repo's lessons. Accepting one stays yours: `! sarathi lessons accept <id>` |

`/sarathi:here` tasks are recorded as runs, so the retro reads them the same
way, and `sarathi here begin` prints the repo's accepted lessons before
planning.

## Limits

- Learning mode has run only in scripted tests in CI. No real-model CI run
  covers it yet ([evidence](evidence.md)).
- The loop planner doesn't learn from history. Lessons reach the contract
  writer and the worker, not the choice of stages.
- Only three detectors propose lessons today: `policy_refusal`,
  `check_cannot_run` and `stage_no_effect`.
- The step that writes a repro test, filing from the queue, and a
  model-checked second pass of the retro are not built.
