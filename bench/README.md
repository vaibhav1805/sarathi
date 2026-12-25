# Sarathi benchmark runner

An A/B on public benchmark tasks: each task runs once with plain Claude Code and once with Sarathi, and each
benchmark's own hidden tests grade the result. The questions it answers:

- Does Sarathi solve more tasks than plain Claude Code, and at what cost per solved task?
- When Sarathi says a run is done, do the hidden tests agree? A "done" that the hidden tests fail is the
  number that matters most for trusting it.
- Optionally (`--plant-bugs`, off by default): do Sarathi's own contract checks catch small bugs planted in
  its finished code?

Every run goes through [Harbor](https://github.com/laude-institute/harbor) in Docker. SWE-Bench Pro V2,
Terminal-Bench 2.0, FeatureBench and SlopCodeBench all ship as Harbor tasks, so one runner covers them.
Plain Claude Code is Harbor's own `claude-code` agent. Sarathi is `sarathi_bench.harbor_agent:SarathiAgent`,
which installs Claude Code and Sarathi in the task container and runs `sarathi run --yes --no-deliver` on the
task's instruction.

## The pilot

`pilot.toml` holds 6 tasks, cheapest first, with a cap per run and $100 in all (worst case $90):

| Key | Benchmark | Task | Caps (plain / Sarathi) |
|---|---|---|---|
| T-2 | Terminal-Bench 2.0 | gRPC key-value store server | $3 / $8 |
| SBP-7 | SWE-Bench Pro V2 | ansible unarchive crash (Python bug) | $3 / $8 |
| SBP-1 | SWE-Bench Pro V2 | flipt env-var config bug (Go) | $3 / $8 |
| FB-1 | FeatureBench lite | seaborn bootstrap resampling (Python feature) | $3 / $8 |
| FB-5 | FeatureBench lite | metaflow type-stub generator (Python feature) | $3 / $8 |
| S-2 | SlopCodeBench | ETL pipeline CLI, 5 changing checkpoints | $10 / $25 |

The full 30-task list is in `docs/benchmarks/task-list-v1.csv`.

## Before a run

- Docker running, with at least 8 GB of memory for containers. The SWE-Bench Pro images are linux/amd64
  only, so on Apple Silicon turn on x86/amd64 emulation (Rosetta) in Docker Desktop.
- Free disk: roughly 25 to 40 GB for the pilot's images.
- `uv` installed.
- A Claude subscription token: run `claude setup-token` yourself and save the token it prints in
  `~/.config/sarathi-bench/oauth-token` (then `chmod 600` it). The runner hands it to Harbor as
  `CLAUDE_CODE_OAUTH_TOKEN` with `CLAUDE_FORCE_OAUTH=1`, and drops `ANTHROPIC_API_KEY`,
  `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` from what Harbor sees, so no run bills an API key.

## Running it

From the repo root (paths like `--out` are then relative to `bench/`):

```bash
# Check the setup for free: a stub agent, no model calls (it scores 0; that's expected)
uv run --directory bench python -m sarathi_bench run --fake --only T-2 --out bench-results/smoke

# See the exact Harbor commands without running them
uv run --directory bench python -m sarathi_bench run --dry-run --model anthropic/<model id>

# The pilot
uv run --directory bench python -m sarathi_bench run --model anthropic/<model id> --total-cap 100
```

`--model` is required for real runs, and both arms use the same model. `--only T-2,SBP-7` runs a subset;
`--arms plain` runs one arm; `--sarathi-ref <branch>` installs another Sarathi branch in the containers.

## How the caps work

- Plain Claude Code gets `--max-budget-usd <cap>`; Sarathi gets `--budget <cap>`. Claude Code checks its
  budget between turns, so a run can end a little over its cap.
- Before each run the runner adds that run's cap to what is already spent. If that would pass
  `--total-cap`, it stops and starts nothing more.
- A run whose cost isn't reported is counted at its full cap.
- On a subscription the dollars are Claude Code's own cost estimates, not charges.

## Results

In `bench-results/pilot/` (or `--out`):

- `summary.md`: one row per run (solved, reward, cost, Sarathi's own verdict), totals per arm, cost per
  solved task, and how often Sarathi's "done" matched the hidden tests.
- `ledger.jsonl`: one line per finished run. Running the same command again skips runs already there, so
  a pilot stopped by a usage limit carries on where it stopped.
- `jobs/`: Harbor's job folders, with each trial's logs. The Sarathi arm adds `sarathi.txt`,
  `sarathi-result.json`, `sarathi.db` and, with `--plant-bugs`, `plant-bugs.json` to the agent logs.

## Tests

```bash
cd bench && uv run --python 3.12 --with pytest pytest -q
```

The tests replace Harbor with a stub and check the caps, the ledger, resuming and the summary. They need
no Docker and no model.
