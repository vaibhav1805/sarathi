# Sarathi benchmark runner

An A/B on public benchmark tasks: each task runs once with plain Claude Code and once with Sarathi, and each
benchmark's own hidden tests grade the result. The questions it answers:

- Does Sarathi solve more tasks than plain Claude Code, and at what cost per solved task?
- When Sarathi says a run is done, do the hidden tests agree? A "done" that the hidden tests fail is the
  number that matters most for trusting it.
- Optionally (`--plant-bugs`, off by default): do Sarathi's own contract checks catch small bugs planted in
  its finished code?

## How a run works

Both arms run on this machine with your normal Claude Code sign-in. Docker holds each task's environment and
does the grading, through [Harbor](https://github.com/laude-institute/harbor) and a host agent
(`sarathi_bench/host_agent.py`):

1. Harbor starts the task's container. The agent copies the project's folder out of it into a fresh folder,
   `~/sarathi-bench-work/<trial>-<arm>/work`, leaves out `.git`, and starts a new repo there with one commit.
2. The arm runs in that folder: `claude -p` for plain, `sarathi run --yes --no-deliver` for Sarathi. Both
   arms use the same Claude Code binary and model, with project settings only (`--setting-sources project`,
   no MCP servers, no web tools).
3. Either arm can run `taskenv <command>` to run something in the task's container, where the project's
   dependencies are installed. taskenv first copies the files that changed on the host into the container.
   Both arms get the same note about it at the end of the task text.
4. When the arm stops, the changed files go into the container one last time, Harbor adds the hidden tests,
   and its verifier grades the result. The host folder is then deleted, so the next arm can't read it.

A multi-step task (SlopCodeBench) repeats steps 2 to 4 for each checkpoint, in the same folder.

### What the agents can't see

- The hidden tests and the reference fix: Harbor only adds them to the container after the agent stops. The
  agent refuses to start if `/tests` or `/solution` is already there.
- Git history: the copy starts with a new repo, so there's no history to look through.
- The benchmark checkouts, the results folder (which holds the other arm's patches and grading logs),
  Harbor's task cache and other Claude Code sessions' transcripts: the run's settings block reads of them.

### What is and isn't contained

A project settings file in each run's folder turns on Claude Code's sandbox:

- Shell commands can write only inside the run's folder and have no network. The only socket they may use
  is taskenv's.
- The file tools can edit only inside the folder.
- Reads of credentials (`~/.ssh`, `~/.aws`, `~/.config`, `~/.docker`, keychains and similar) and of the
  benchmark data are blocked.
- The settings file itself is read-only and its edits are denied.

Not contained:

- Reads of the rest of your home folder outside that list are allowed.
- Sarathi itself runs as a normal process. Its own verify step runs the contract's check commands on the
  host with your user's rights, outside the sandbox. Sarathi's guard still blocks its deny-listed commands.
- taskenv runs any command the agent asks for inside the task container, usually as root there, with the
  task's own network setting. That's contained to the container. Docker itself is not reachable from the
  agents.

`check-sandbox` (below) makes one small real call to confirm the sandbox holds before the pilot.

## The pilot

`pilot.toml` holds 6 tasks, with a cap per run and $100 in all (worst case $90):

| Key | Benchmark | Task | Caps (plain / Sarathi) |
|---|---|---|---|
| SBP-7 | SWE-Bench Pro V2 | ansible unarchive crash (Python bug) | $3 / $8 |
| SBP-1 | SWE-Bench Pro V2 | flipt env-var config bug (Go) | $3 / $8 |
| SBP-10 | SWE-Bench Pro V2 | NodeBB uploads left after a purge (JavaScript bug) | $3 / $8 |
| FB-1 | FeatureBench lite | seaborn bootstrap resampling (Python feature) | $3 / $8 |
| FB-5 | FeatureBench lite | metaflow type-stub generator (Python feature) | $3 / $8 |
| S-2 | SlopCodeBench | ETL pipeline CLI, 5 changing checkpoints | $10 / $25, split per checkpoint |

Terminal-Bench's kv-store-grpc was in the first list. Its grader checks a server left running in the
container, which fits badly when the agent works on the host, so SBP-10 took its place. The full 30-task
list is in `docs/benchmarks/task-list-v1.csv`.

## Before a run

- Docker running, with at least 8 GB of memory. The SWE-Bench Pro images are linux/amd64 only, so on Apple
  Silicon turn on x86/amd64 emulation (Rosetta) in Docker Desktop.
- Free disk: roughly 25 to 40 GB for the pilot's images.
- `uv`, `claude` (signed in) and `sarathi` on PATH, or pass `--claude-bin` and `--sarathi-bin`.

## Running it

From the repo root (paths like `--out` are then relative to `bench/`). The `env -u` drops any API key in
your shell, so the subscription you're signed in with is used:

```bash
# Free check of the plumbing: a stub agent, no model calls (it scores 0; that's expected)
env -u ANTHROPIC_API_KEY -u ANTHROPIC_BASE_URL -u ANTHROPIC_AUTH_TOKEN \
  uv run --directory bench python -m sarathi_bench run --fake --only SBP-7 --out bench-results/smoke

# One small real call (cap $0.25): the sandbox blocks writes outside the folder, a denied read and network
env -u ANTHROPIC_API_KEY -u ANTHROPIC_BASE_URL -u ANTHROPIC_AUTH_TOKEN \
  uv run --directory bench python -m sarathi_bench check-sandbox --model anthropic/<model id>

# The pilot
env -u ANTHROPIC_API_KEY -u ANTHROPIC_BASE_URL -u ANTHROPIC_AUTH_TOKEN \
  uv run --directory bench python -m sarathi_bench run --model anthropic/<model id> --total-cap 100
```

`--dry-run` prints the Harbor commands without running them. `--only SBP-7,SBP-1` runs a subset,
`--arms plain` runs one arm, and `--keep-work` keeps each run's host folder.

## How the caps work

- Each run gets its cap as `--max-budget-usd` for plain and `--budget` for Sarathi. Claude Code checks its
  budget between turns, so a run can end a little over its cap.
- Before each run the runner adds that run's cap to what is already spent. If that would pass `--total-cap`,
  it stops and starts nothing more.
- A run whose cost isn't reported is counted at its full cap.
- A multi-step task splits its cap evenly across its checkpoints.
- On a subscription the dollars are Claude Code's own cost estimates, not charges.

## Results

In `bench/bench-results/pilot/` (or `--out`):

- `summary.md`: one row per run (solved, reward, cost, Sarathi's own verdict), totals per arm, cost per
  solved task, and how often Sarathi's "done" matched the hidden tests.
- `ledger.jsonl`: one line per finished run. Running the same command again skips runs already there, so a
  pilot stopped by a usage limit carries on where it stopped.
- `jobs/`: Harbor's job folders. Each trial's `agent/` holds the arm's output, `host-step-N.patch` (what it
  changed) and `host-step-N.json` (exit code, cost, Sarathi's verdict, planted-bug results).

## Tests

```bash
cd bench && uv run --python 3.12 --with pytest pytest -q
```

The tests replace Harbor with a stub and check the caps, the ledger, resuming, folder cleanup and the
summary. They need no Docker and no model.
