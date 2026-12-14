# Contributing to Sarathi

Thanks for helping. Sarathi is small on purpose, so please open an issue to talk
about a bigger change before you build it.

## Setup

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest -q                          # about 530 tests, no model
python examples/demo.py            # a bug fix, scripted
python examples/business_demo.py   # a business request, scripted
```

CI runs the lint, the tests and `demo.py` on Python 3.10 to 3.13, and on one
Python version the business demo, the scripted robot-shop demo with crossdep
v0.2.4, and a setup job (`sarathi init`, `refresh` and an MCP handshake). A
separate learned-guard workflow runs on pull requests labelled `learned` (fixes
Sarathi made with `sarathi learn fix`): it runs the base branch's
`learnguard.py` and fails if the change touches protected code. See
[evidence](docs/evidence.md#ci).

Tests never call a model. Use `FakeBackend` (see `tests/test_commander.py`) and
`FakeCouncil` (see `tests/test_council.py`), or replace `ClaudeBackend._run` as
`tests/test_cli_backend.py` does. A change that needs a real model to test goes
through the manual "Real model demo" workflow, which only maintainers can run.

## Rules of thumb

- Keep "done" deterministic. New check kinds must run without a model.
- Never read, print or store credentials. Checks run with model credentials stripped.
- The worker must not be able to deliver, merge, or edit protected paths. If you
  touch `hooks.py`, `policy.py` or `secretfiles.py`, add a test for the case you
  are closing. These files, and the rest of the protected list in
  `learnguard.py`, are off-limits to `learned` pull requests; changing the list
  itself is a person's change.
- Every code change keeps the floor: contract, work, independent verify,
  security review and a cost cap. Optional stages are picked by the loop planner
  (`stages.py`), each with its reason. See [the loop](docs/loop.md).
- Docs say what ran with a real model and what ran only with scripted models.
  Caps are caps, not measured costs.
- All spend goes on a plan-graph node (`store.add_cost(run_id, node, usd)`, never
  `None`), so the run's scorecard can say where the money went. Run records stay
  outside the repo a run changes.
- Docs: diagrams are Graphviz `.dot` files in `docs/images/`, drawn to SVG with
  `bash docs/images/render.sh`. Commit both, and don't use Mermaid (GitHub's
  mobile app shows it as raw text).
- Pull requests only; `main` is protected. Use
  [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`,
  `docs:`) so release notes can be generated.
