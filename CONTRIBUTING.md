# Contributing to Sarathi

Thanks for helping. Sarathi is small on purpose, so please open an issue to talk
about a bigger change before you build it.

## Setup

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest -q
python examples/demo.py
```

Tests never call a model. Use `FakeBackend` (see `tests/test_commander.py`) or
replace `ClaudeBackend._run` as `tests/test_cli_backend.py` does. A change that
needs a real model to test goes through the manual "Real model" workflow, which
only maintainers can run.

## Rules of thumb

- Keep "done" deterministic. New check kinds must run without a model.
- Never read, print or store credentials. Checks run with model credentials stripped.
- The worker must not be able to deliver, merge, or edit protected paths. If you
  touch `hooks.py` or `policy.py`, add a test for the case you are closing.
- Docs: diagrams are Graphviz `.dot` files in `docs/images/`, drawn to SVG with
  `bash docs/images/render.sh`. Commit both, and don't use Mermaid (GitHub's
  mobile app shows it as raw text).
- Pull requests only; `main` is protected. Use
  [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`,
  `docs:`) so release notes can be generated.
