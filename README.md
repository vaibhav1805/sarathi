# Sarathi

**A commander for coding agents.** You give Sarathi one prompt, even a vague one.
It plays your role between turns: it works out what "done" means, hands the work
to Claude Code, checks the result itself, and sends the worker back until the
checks pass or the budget runs out. The end state is a commit on a branch, or a
draft pull request. Sarathi never merges.

> Sarathi (सारथी) is the charioteer: the one who steers so the warrior can fight.

Status: early (v0.1). The first slice works end to end with a mocked model and
is wired to the real Claude Agent SDK. Expect breaking changes.

## Why

Coding agents are good at the work and weak at the parts a developer does
between prompts:

1. **Nobody writes down what done means.** A vague prompt goes straight to the
   worker, and the worker decides when it is finished.
2. **Done is judged by the worker.** The same model that wrote the code says the
   code works.
3. **Nobody pushes back.** When the agent stops early, a human has to notice and
   type "the tests still fail".

Sarathi fixes these three with a **goal contract** and an **independent
verifier** that sits on Claude Code's Stop hook.

## How it works

```
prompt ──► context ──► goal contract ──► (you approve) ──► baseline check
                                                              │
        ┌─────────────────────────────────────────────────────┘
        ▼
   implement ──Stop hook──► verifier ──fail──► worker is sent back (same session)
        │                       │
        │                     pass
        ▼                       ▼
   still failing?          commit on branch sarathi/<run> (or draft PR)
        │
        ▼
   replan: fresh attempt with the failures in the brief  (until max attempts or budget)
```

- **Goal contract.** A small JSON document derived from your prompt and the repo:
  the goal, a list of criteria ("done means…"), assumptions, what is out of scope,
  and files or single functions the worker must not edit (for example existing
  tests it could weaken). With a crossdep database it also covers the callers of
  the services it changes (see below).
  Every contract needs at least one *blocking deterministic* check: a command
  that must exit 0, a file that must exist, or a file that must match a pattern.
  Review questions for a fresh model are allowed but are advisory only.
- **Independent verifier.** Runs the checks itself, in a subprocess, with model
  credentials stripped from the environment and a deny list for dangerous
  commands. The worker's own claims are never read.
- **Stop hook.** When Claude Code tries to stop, the hook runs the checks. If any
  blocking check fails the worker is told exactly which ones and keeps going, up
  to a limit. Then Sarathi starts a fresh attempt with the failures in the brief.
- **Guard hook.** Blocks edits outside the repo, edits to protected paths, and
  commands like `git push`, `gh pr merge` or `sudo` from the worker. Only Sarathi
  delivers.
- **Check lint.** Before any work, Sarathi reads each check for patterns that can
  never match, such as a `$` in the middle of a `grep -E` pattern (inside double
  quotes the shell turns `\$` into `$`, an end-of-line anchor). The model gets the
  contract back once to fix it; a saved contract with such a check is refused.
- **Stuck check.** If the same checks fail on two attempts in a row, Sarathi stops
  with status `stuck` instead of paying for more attempts: the check may be wrong.
  `--no-stop-on-repeat` turns this off.
- **Baseline check.** Before any work, the checks run once. If they all pass
  already, the contract proves nothing and Sarathi warns you.
- **Plan graph.** Every step is a node in one SQLite file, with edges between
  them and a progress log, so a run can be inspected after the fact
  (`sarathi show <run>`).
- **Cost cap.** One budget covers the whole run: contract, every attempt and
  reviews. It is passed to the SDK as `max_budget_usd` and checked between steps.
  Like the SDK's own cap, it is checked after a model turn, so one turn can go
  slightly over.

## Quickstart

```bash
pip install -e ".[dev]"      # PyPI name will be sarathi-agent
python examples/demo.py       # mocked model, no key needed
```

The demo copies `examples/sample-repo` (a tiny slugify library with an accent
bug) into a temp folder and runs the whole loop with a fake worker: the first
try only half fixes the bug, the Stop hook sends it back, the second try passes,
and Sarathi commits on a branch. `--stop-blocks 0` shows the replan path instead.

With a real model (uses your Claude Code sign-in, or the env vars below):

```bash
sarathi run "slugs break for accented titles, fix it" --repo path/to/repo --budget 2
sarathi show                             # list runs
sarathi show <run-id> --events           # plan graph and progress log
sarathi show <run-id> --dot | dot -Tsvg > plan.svg   # plan graph as a picture (needs Graphviz)
```

Other commands: `sarathi contract "<prompt>" --repo .` prints the contract only;
`sarathi verify contract.json --repo .` runs a contract's checks.

To read the contract before any code changes, split the run in two:

```bash
sarathi contract "<prompt>" --repo . --out contract.json   # read it, edit it if you like
sarathi run "<prompt>" --repo . --contract contract.json    # no new contract; callers are still checked
```

## Model access

**Locally you don't need any secrets.** Sarathi runs Claude Code through the
Claude Agent SDK, so it uses whatever that Claude Code already uses: your
existing sign-in, or the environment variables below if you have set them
(they take precedence). Repo secrets are only for the CI workflow that runs
the demo against a real model.

By default the SDK starts the Claude Code CLI bundled with it. To use the
`claude` you already have installed and signed in, pass
`--claude-cli "$(which claude)"` or set `SARATHI_CLAUDE_CLI`.

Sarathi never stores, prints or logs credentials, and it strips them from the
environment of every check it runs.

| Option | Variables |
| --- | --- |
| Existing Claude Code sign-in | none |
| Anthropic API | `ANTHROPIC_API_KEY` |
| Gateway or proxy (OpenRouter works) | `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` |
| Amazon Bedrock | `CLAUDE_CODE_USE_BEDROCK=1` plus your AWS credentials |
| Google Vertex AI | `CLAUDE_CODE_USE_VERTEX=1` plus your Google credentials |

`SARATHI_MODEL` (or `--model`) picks the model; otherwise Claude Code's default
is used. `SARATHI_HOME` sets where the state database lives.

If you ship something built on Sarathi to other people, have them bring their
own API key or cloud credentials; Anthropic's terms don't let third-party
products offer claude.ai sign-in.

## Cross-service context

Seen from one service, an API change is often trivial. The callers are what
break. When Sarathi has a [crossdep](https://github.com/vaibhav1805/crossdep)
database (`--crossdep-db`, `$CROSSDEP_DB` or `crossdep.db` in the repo) and the
`crossdep` binary on `PATH`, the contract has to account for them:

1. **Before the contract.** Sarathi asks crossdep who calls the services your
   prompt names, up to two hops (`--impact-depth`), and finds the real call sites
   (gateway routes such as `/api/payment/`, `http://payment:` URLs, `PAYMENT_HOST`
   variables). The deriving model sees each caller with file-and-line evidence,
   and gets crossdep's MCP tools (`get_dependents`, `get_edge_evidence`,
   `get_edge_code`, ...).
2. **After the contract.** The contract lists the `services` it changes. Every
   caller of those services needs a blocking check marked
   `"protects": "caller->service"`, or a waiver with a reason. If one is missing,
   the contract goes back to the model once with the gaps and their evidence;
   if it is still missing, the run stops before any code is written.
3. **After each attempt.** The `impact-scope` check maps the changed files to
   services. Changing a service that has callers, when the contract neither
   declares it nor protects it as a caller, fails the run's checks.

`examples/robot_shop_demo.py` runs this on
[robot-shop](https://github.com/instana/robot-shop) at a pinned commit: renaming
payment's `/pay/<id>` route. crossdep shows that the web frontend calls it
through its nginx gateway, and that the load generator calls the gateway. A
payment-only contract would accept the first attempt, which leaves both callers
posting to the old route; with the callers in the contract, the worker is sent
back until they are updated. CI runs it with a scripted model.

### Protecting one test or function

A protected path can name a single function instead of a file, so the worker
can still add tests next to it:

```
tests/test_slugify.py::test_basic            # pytest node id (also Class::method, [params] ignored)
cart/cart_test.go::TestAddItem               # Go
web/cart.spec.js::adds an item               # a JS it()/test() title
src/test/java/CartTest.java::addsItem        # Java / Kotlin method
```

Sarathi fingerprints each one before work and adds a blocking check that it
still exists unchanged.

A Graphify `graph.json` in `graphify-out/` is mentioned in the context too.

## Important caveats

- **The Claude Agent SDK bundles the Claude Code CLI**, which is proprietary
  software under Anthropic's terms, not under this project's license. Sarathi
  itself is Apache-2.0.
- **Run it in a container.** Claude Code's Bash sandbox does not cover hooks or
  MCP servers, and Sarathi's checks run real commands from the contract. Run
  Sarathi inside a disposable container or VM with only the repo mounted.
- **The worker runs with `acceptEdits`** inside the repo. The guard hook and
  protected paths limit what it can touch, but they are guard rails, not a
  sandbox.
- **Never merges.** The most Sarathi does is push a branch and open a *draft*
  pull request with `--pr`.

## Layout

```
src/sarathi/
  contract.py   goal contract schema and validation
  checklint.py  finds checks that can never pass (misplaced regex anchors)
  verifier.py   independent checks (commands, files, advisory reviews)
  policy.py     command deny list and protected-path matching
  hooks.py      Stop hook (verifier) and PreToolUse guard
  backends.py   ClaudeBackend (Agent SDK) and FakeBackend (tests, demo)
  commander.py  the loop: context, contract, attempts, replan, delivery
  store.py      SQLite plan graph, costs and progress log
  context.py    repo context (files, README, conventions, test commands)
  impact.py     callers of changed services, via crossdep; coverage and scope checks
  protect.py    function-level protection (path::name)
  delivery.py   branch, commit, optional draft PR
  cli.py        `sarathi` command
```

See [docs/design.md](docs/design.md) for the design and what comes next.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports: [SECURITY.md](SECURITY.md).

## License

Apache-2.0. See [LICENSE](LICENSE).
