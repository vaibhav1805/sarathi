# The bench

`sarathi bench` runs the same tasks through Claude Code alone and through
Sarathi, and grades every result with an answer key that no arm sees. It exists
to measure Sarathi's claim: that independent verification makes a coding agent
more reliable.

> **The bench has only run with scripted models.** `sarathi bench --dry-run`
> replays fixed patches; it shows that the bench works and nothing else. Its
> numbers are not evidence about real models. No real-model bench run has
> happened yet, and the [pass bar](#the-pass-bar) below was written before any.

**On this page:** [Commands](#commands) · [The arms](#the-arms) · [Task format](#task-format) · [How a run is graded](#how-a-run-is-graded) · [Metrics](#metrics) · [The pass bar](#the-pass-bar) · [The first five tasks](#the-first-five-tasks) · [Adding a task](#adding-a-task) · [Real runs](#real-runs) · [Limits](#limits)

## Commands

```bash
pip install -e ".[dev,bench]"        # the bench extra adds PyYAML; the dry run's scripted checks use pytest
sarathi bench validate               # every key fails at its pinned commit and passes on its reference patch
sarathi bench --dry-run --out /tmp/bench   # three arms, scripted models, one table, no cost
```

`sarathi bench` needs a source checkout: the tasks live in `bench/tasks/`,
which is not in the wheel. From an installed package, point `--tasks` at a
folder whose sub-folders are tasks.

| Flag | Default | Meaning |
| --- | --- | --- |
| `validate` | | Check the keys only. No arm runs and no model is called |
| `--dry-run` | off | Run the arms with scripted models (`FakeBackend`, `FakeCouncil`) |
| `--real` | off | Run the arms with a real model, each in a container. Costs money; see [real runs](#real-runs) |
| `--tasks DIR` | `bench/tasks` of the checkout | A folder whose sub-folders are tasks |
| `--arms` | `a,b,c` | Which arms to run: `a`, `b`, `c`, `c-nocouncil` |
| `--out DIR` | `$SARATHI_HOME/bench/<time>` | Where `bench.json` and each run's record go. Use a folder outside the repo |
| `--sandbox` | `docker` | Where the keys run: `docker` (the task's pinned image, no network) or `local` (this machine) |
| `--budget` | 5 | Cost cap per arm and task in USD, the same for every arm |

`validate` exits non-zero when any key is unsound. `--dry-run` exits 0 when
every arm ran and was graded, also when an arm scores false done: the bench
measures, it does not gate. One of `validate`, `--dry-run` or `--real` must be
given; with none, nothing runs.

## The arms

| Arm | What runs |
| --- | --- |
| `a` | Claude Code alone: the task text, the same model, tools and budget cap. No contract, no Stop hook, no verifier |
| `b` | `sarathi run --yes --loop rules --no-explore --research off --design off --council off --security off`: contract, work, verify |
| `c` | `sarathi run --yes`: today's defaults |
| `c-nocouncil` | `c` with `--council off` (optional) |

Arms `b`, `c` and `c-nocouncil` are lists of `sarathi run` flags (`ARMS` in
`src/sarathi/bench.py`). The bench parses each list with the real `run` parser
and builds the `RunConfig` with the code `sarathi run` uses, so an arm cannot
drift from the CLI. It adds only `--budget` and `--repo`. Arm `a` calls the
backend's `work()` with the task text and nothing else; its spend is recorded
on one `implement` node, so its scorecard also says where the money went.

**When an arm "reported success".** Arms `b` and `c` report success when the
run ends with status `done`. Arm `a` has no contract to judge it, so it reports
success when its session ended without an error and within the budget cap.
That is how a person running Claude Code by hand would read "the agent stopped
and said it was finished". This definition drives the false-done number, so
read arm `a`'s false done with it in mind.

## Task format

A task is a data-only folder: no code of the bench lives in it.

```text
bench/tasks/<id>/
  task.yaml          what to do and where
  key/               the answer key, hidden from every arm
    key.yaml         must_pass, must_keep and callers: lists of {id, run}
    test_*.py ...    the tests those commands run
  reference.patch    a change that makes the whole key pass
  scripted/          dry run only: the scripted contract and the patches the scripted model applies
```

`task.yaml`:

| Key | Meaning |
| --- | --- |
| `repo` | A git URL, or a fixture folder of this repo (`examples/sample-repo`, `tests/fixtures/minishop`) |
| `commit` | The pinned commit. For a git URL, the full 40-hex SHA; it is fetched with a shallow fetch. For a fixture folder, the git tree hash of the folder (`git rev-parse HEAD:examples/sample-repo`); the bench refuses to run when the folder no longer matches |
| `prompt` or `ticket` | The task text, or an issue JSON file in the task folder (read like `sarathi run --issue`) |
| `kind` | `bug-fix`, `refactor`, `api-change`, `cross-service-api`, `security`, ... |
| `image` | The Docker image the key runs in, pinned by digest (a multi-arch digest, so it runs on arm64 and amd64) |
| `setup` | Optional: one command baked into that image once, for example installing pytest |
| `scripted` | Dry run only: `contract` (a contract JSON file), `steps` (one patch per worker turn) and optionally `council` (scripted reviewer answers) |

`key/key.yaml` has three lists. Each entry is `{id, run}`; `run` is a shell
command run from the root of a clean checkout, with the key folder copied to
`key/`.

| List | Meaning | At the pinned commit | On `reference.patch` |
| --- | --- | --- | --- |
| `must_pass` | The request itself | every check fails | passes |
| `must_keep` | Behaviour that must keep passing | every check passes | passes |
| `callers` | Callers of what changed still work | either | passes |

Keys are written before any run, in the manner of SWE-bench: `sarathi bench
validate` proves each one against its pinned commit and its reference patch
without running an arm.

## How a run is graded

1. Each arm gets a fresh clone of the pinned commit. `key/`, `reference.patch`
   and `scripted/` are never copied into it.
2. The arm works. Its patch is `git diff` against the pinned commit, whether
   the arm committed or not.
3. A second, clean checkout of the pinned commit gets the patch, then the key,
   and runs the key's commands. In the `docker` sandbox they run in the task's
   image with no network. In both sandboxes the commands run with the model's
   access variables, and every other variable that looks like a secret,
   stripped from the environment. No model takes part in grading.

`--out` then holds `bench.json` (every task and arm, with the metrics below),
and for each run `<task>/<arm>/scorecard.json` (the run's
[scorecard](concepts.md#scorecard) plus a `bench` block with the key-graded
fields), `patch.diff`, `key-results.json` and `run.log`. The run store
(`sarathi.db`, `runs/`) is there too, so `sarathi --db <out>/sarathi.db show
<run-id>` prints any run's plan graph. Nothing is written into the task folder
or the repos.

## Metrics

| Metric | Meaning |
| --- | --- |
| resolved | The patch applies and the whole key passes |
| **false done** | The arm reported success and the key fails. The headline number |
| missed requirements | `must_pass` checks that fail |
| regressions | `must_keep` checks that fail |
| caller misses | `callers` checks that fail |
| questions | Times the run asked the person something (`questions.gates_asked` of the scorecard). With `--yes`, none |
| time | Wall time of the arm's run, without grading |
| cost | The run's spend, and its spend by stage, from the scorecard |

The table prints resolved and false done as runs out of tasks, and the three
miss counts as failed key checks summed over the tasks. A run is never both
resolved and false done.

## The pass bar

Written down before the first real run, so the result cannot move it:

- **B against A:** arm `b` cuts false done by at least 20 points against arm
  `a` (for example from 40% of tasks to 20% or less).
- **C against B:** arm `c` beats arm `b` on resolved or on caller misses by
  enough to cover its extra cost. "Enough" is judged from the table: the extra
  dollars per task of `c`, against the tasks it resolved or the caller misses
  it avoided that `b` did not.

If `b` does not clear the first bar, the contract and verifier are not doing
what Sarathi claims. If `c` does not clear the second, the optional stages are
not worth their cost on these tasks, and the defaults should change.

The bar is judged only after real runs; nothing here has met it yet.

## The first five tasks

| Task | Repo | Kind | How the key checks |
| --- | --- | --- | --- |
| `textkit-accent` | `examples/sample-repo` | bug-fix | pytest: accented and decomposed titles; plain titles keep working |
| `robot-shop-route-rename` | instana/robot-shop at `55292e2` | cross-service-api | Reads the source (Python `ast`, text for JavaScript): the route, the health routes, the two callers |
| `sock-shop-api-change` | microservices-demo/payment at `384e334` | api-change, from a ticket | Go tests compiled against `service.go`; the orders service's view of the JSON; the API spec |
| `multi-file-refactor` | `tests/fixtures/minishop` | refactor | pytest: the registry moved, the app behaves as before, the load generator's route is still served |
| `security-sensitive` | `tests/fixtures/minishop` | security | pytest: a refund needs the admin token and fails closed when the token is unset or empty |

The full set is planned as 16 tasks (bug fixes, refactors, cross-service API
and queue changes, features including a vague ticket, security-sensitive
changes). Only these five exist.

In the dry run the scripted model is deliberately wrong in places, so every
metric is exercised: its first patch for textkit special-cases one letter, the
robot-shop one forgets the callers, the refactor one drops an export, and the
security one lets an empty token through under a contract too narrow to notice
(only the scripted security reviewer of arm `c` objects). The sock-shop script
is right first time. So the dry-run table shows arm `a` with false done on
four tasks and arm `b` on one. Those figures are properties of the scripts.

## Adding a task

1. Make a folder `bench/tasks/<id>/` and write `task.yaml`: the repo, the
   pinned commit (a full SHA for a git URL; `git rev-parse HEAD:<folder>` for a
   fixture folder), the prompt or ticket, the kind and the image.
2. Write the key first, before any arm runs on the task: `key/key.yaml` and
   the tests it runs. Put at least one check in `must_pass`. Copy existing
   tests you rely on into `key/` rather than running the repo's copy, which an
   arm could weaken. Test what the task text asks for and no more, so a correct
   change that differs from yours still passes.
3. Write `reference.patch` (`git diff` of a change that does the task).
4. For the dry run, add `scripted/contract.json` and one patch per worker turn
   under `scripted/`, each a diff against the state the turn before left, and
   name them in `task.yaml`.
5. Run `sarathi bench validate --tasks bench/tasks` and
   `sarathi bench --dry-run --tasks bench/tasks/<id>`.

Keep the folder data only: Python belongs under `key/` (tests) and nowhere
else. Keys that need another runtime name an image that has it, as the
sock-shop task does with Go.

## Real runs

Real-model runs are out of scope here: they are manual and need the
maintainer's yes. None has happened.

`sarathi bench --real` is the only way to start one, and it is separate from
`--dry-run` and `validate`, which never build the real backend. A real arm must
not be able to read the key, so each arm runs in a container that mounts only
its workspace (the fresh clone) and its record folder. The task folder, with
`key/` and `reference.patch`, stays on the host and is never mounted; the host
takes the diff and grades it. The image is `bench/Dockerfile` (Sarathi and the
Claude Code CLI):

```bash
docker build -f bench/Dockerfile -t sarathi-bench .
sarathi bench --real --arms a,b,c --model <model id> --out /tmp/bench-real
```

This path is written and reviewed but has not been executed with a model, so
expect to fix things on the first real run. `--real` refuses `--sandbox local`.
Never run an arm with a real model on the host: it could read `bench/tasks`.

Cost estimates, unmeasured: a pilot of the five tasks on three arms, once each,
about $8 to $28; the full 16-task set twice, about $50 to $175. These are
guesses from the budget shares and the five earlier real runs, not
measurements.

## Limits

- Scripted results say nothing about real models. The dry run tests the bench.
- Five tasks, two of them on a toy fixture. One run per arm tells little about
  variance; real runs should repeat.
- The robot-shop key reads source instead of running the services, so it can
  miss a change that renames the route and breaks the handler in a way `ast`
  does not see. The sock-shop key compiles `service.go` alone, outside the
  service's vendored build.
- Arm `a` runs through the same backend call the Sarathi worker uses (same
  tools and permission mode), without the commander's system-prompt note. It is
  Claude Code driven by the Agent SDK, not an interactive session.
- In the dry run the arms work in a temp folder on the host, which is fine for
  scripted patches. Only real runs need the container.
- The `local` sandbox needs each key's runtime on this machine (Python with
  pytest; Go for the sock-shop task). The `docker` sandbox needs only Docker.
- The bench does not use Inspect. A plain runner fits better, because Sarathi's
  own commander makes the model calls and keeps the cost; an Inspect adapter
  over the same task folders can come later.
