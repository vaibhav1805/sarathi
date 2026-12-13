"""Learning mode, the self-improvement loop: get a Sarathi bug ready for a self-build run.

`sarathi learn fix` takes a repro test (a pytest test that shows the bug) and a clone of the sarathi
repo, and prepares a run of the installed Sarathi on that clone:

1. The clone must not hold the running copy: the commander never edits itself.
2. The repro test must fail there now, on an assertion. A test that errors (a typo, an import that
   does not exist) proves nothing, so the fix is refused.
3. The contract is seeded, not written by a model: the repro test passes, the whole suite passes,
   ruff passes, and nothing on the protected list changed (checked by the *installed* learnguard, so
   the worker cannot rewrite the list it is checked against). The protected code and the repro test
   are also the contract's protected paths, so the guard hook refuses edits to them.

It writes the contract outside the clone and prints the `sarathi run` command to start the fix. That
command keeps the approval gate: there is no `--yes`, and the budget is capped. Nothing here calls a
model, opens a pull request or files an issue.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import learnguard
from .contract import GoalContract

FIX_BUDGET_USD = 20.0
MAX_CHANGED_LINES = 300


class SelfFixError(Exception):
    """The fix cannot be prepared; the message says why, for a person."""


def installed_package() -> Path:
    """The folder of the Sarathi that is running now."""
    import sarathi

    return Path(sarathi.__file__).resolve().parent


def check_clone(clone: Path) -> Path:
    clone = clone.expanduser().resolve()
    if not (clone / "src" / "sarathi" / "__init__.py").is_file() or not (clone / ".git").exists():
        raise SelfFixError(f"{clone} is not a clone of the sarathi repo (no src/sarathi, or not a git repo)")
    if installed_package().is_relative_to(clone):
        raise SelfFixError(
            f"{clone} holds the Sarathi that is running now; a self-fix edits a separate clone "
            "(for example sarathi-dev/), never the running copy"
        )
    return clone


def _relative_test(clone: Path, test: str) -> str:
    path = (clone / test).resolve() if not Path(test).is_absolute() else Path(test).resolve()
    if not path.is_relative_to(clone) or not path.is_file():
        raise SelfFixError(f"the repro test {test} is not a file inside {clone}")
    rel = path.relative_to(clone).as_posix()
    if not rel.startswith("tests/") or not rel.endswith(".py"):
        raise SelfFixError(f"the repro test must be a .py file under tests/ (got {rel})")
    return rel


def prove_fails(clone: Path, test: str, python: str = sys.executable, timeout: float = 600) -> tuple[bool, str]:
    """Run the repro test on the clone as it is. True only when it fails on an assertion; an error while
    collecting or importing it is no repro. Returns (fails as a repro should, the end of pytest's output)."""
    proc = subprocess.run(
        [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", test],
        cwd=clone,
        env={**os.environ, "PYTHONPATH": "src", "PYTHONDONTWRITEBYTECODE": "1"},  # the clone's code, as it is now
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    text = (proc.stdout + proc.stderr).strip()
    tail = "\n".join(text.splitlines()[-15:])
    if proc.returncode != 1:  # 0: it passes; 2: errors while collecting; 4, 5: usage or nothing collected
        return False, tail
    if re.search(r"^ERROR |\berror(s)? during collection\b", text, re.M | re.I):
        return False, tail
    return bool(re.search(r"^FAILED |\bAssertionError\b|\bassert\b", text, re.M)), tail


def base_commit(clone: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=clone, check=True, capture_output=True, text=True).stdout.strip()


def seeded_contract(test: str, base: str, summary: str = "", python: str = "python") -> dict[str, Any]:
    guard = Path(learnguard.__file__).resolve()  # the installed copy, never the clone's
    # PYTHONPATH=src: the checks test the clone's code. The installed Sarathi stays the one that judges.
    goal = f"Fix the Sarathi bug that {test} reproduces, without changing protected code or existing tests"
    contract = {
        "goal": goal,
        "criteria": [
            {
                "id": "repro-passes",
                "description": f"the repro test {test} passes",
                "kind": "command",
                "run": f"PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 {python} -m pytest -q -p no:cacheprovider {shlex.quote(test)}",
                "blocking": True,
            },
            {
                "id": "suite-passes",
                "description": "the whole test suite still passes",
                "kind": "command",
                "run": f"PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 {python} -m pytest -q -p no:cacheprovider",
                "blocking": True,
            },
            {
                "id": "lint",
                "description": "ruff finds nothing",
                "kind": "command",
                "run": "ruff check src tests",
                "blocking": True,
            },
            {
                "id": "protected-unchanged",
                "description": "no protected code and no existing test changed (installed learnguard)",
                "kind": "command",
                "run": f"{python} {shlex.quote(str(guard))} --base {base} --worktree",
                "blocking": True,
            },
        ],
        "services": [],
        "waivers": [],
        "assumptions": [f"the bug: {summary}"] if summary else [],
        "out_of_scope": [
            "changing protected code (budget, approval, check policy, hooks, verifier, reviewers, learning mode)",
            "editing or deleting an existing test, or the repro test",
            f"a change over about {MAX_CHANGED_LINES} lines: stop and leave it to a person",
        ],
        "protected_paths": [*learnguard.PROTECTED, test],
    }
    GoalContract.model_validate(contract)  # fails here, not at the gate, if the seed is wrong
    return contract


def prepare(
    clone: Path,
    test: str,
    out_dir: Path,
    summary: str = "",
    budget: float = FIX_BUDGET_USD,
    python: str = sys.executable,
) -> dict[str, Any]:
    """Check the clone and the repro, write the seeded contract to `out_dir`, and return the command
    that starts the fix. Raises SelfFixError when the fix cannot be prepared."""
    clone = check_clone(clone)
    rel = _relative_test(clone, test)
    if not rel.startswith(learnguard.LEARNED_TESTS):
        raise SelfFixError(f"repro tests live in {learnguard.LEARNED_TESTS} (got {rel}); existing tests are protected")
    fails, tail = prove_fails(clone, rel, python)
    if not fails:
        raise SelfFixError(f"{rel} does not fail on an assertion on the clone as it is, so it reproduces nothing:\n{tail}")
    base = base_commit(clone)
    contract = seeded_contract(rel, base, summary, python)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"fix-{Path(rel).stem}-{base[:8]}.json"
    path.write_text(json.dumps(contract, indent=2) + "\n")
    prompt = f"Fix the Sarathi bug that {rel} reproduces" + (f": {summary}" if summary else "")
    command = (
        f"cd {shlex.quote(str(clone))} && sarathi run {shlex.quote(prompt)} --contract {shlex.quote(str(path))} "
        f"--budget {budget:g}"
    )
    return {"contract_path": str(path), "base": base, "test": rel, "command": command, "repro_output": tail}
