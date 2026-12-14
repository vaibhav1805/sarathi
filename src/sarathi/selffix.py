"""Learning mode, the self-improvement loop: get a Sarathi bug ready for a self-build run.

`sarathi learn fix` takes a repro test (a pytest test that shows the bug) and a clone of the sarathi
repo, and prepares a run of the installed Sarathi on that clone:

1. The clone must not hold the running copy: the commander never edits itself.
2. The repro test must fail there now, on an assertion. A test that errors (a typo, an import that
   does not exist) proves nothing, so the fix is refused.
3. The repro must not test protected code. Its pytest run records which of the clone's functions the
   test calls itself; when one is on the protected list, no self-fix can pass (the guard refuses the edit
   and learnguard fails the check), so nothing is prepared and the bug is written up for a person
   instead (`NeedsPerson`). Protected code reached only through unprotected code does not count: the fix
   may well belong in the caller.
4. The contract is seeded, not written by a model: the repro test passes, the whole suite passes,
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


class NeedsPerson(SelfFixError):
    """The repro tests protected code, so a self-fix cannot pass; a proposal for a person was written."""

    def __init__(self, message: str, proposal_path: str, protected: list[str]):
        super().__init__(message)
        self.proposal_path = proposal_path
        self.protected = protected


# A pytest plugin, written to a temporary folder for the repro run: it records each call the test file
# makes into the clone's src/ (file, first line, name), so prepare() can tell what the repro tests.
_TRACER = """
import json, os, sys
import pytest

_OUT, _TEST, _SRC = os.environ["SARATHI_TRACE_OUT"], os.environ["SARATHI_TRACE_TEST"], os.environ["SARATHI_TRACE_SRC"]
_seen = set()


def _profile(frame, event, arg):
    if event != "call" or frame.f_back is None:
        return
    if os.path.realpath(frame.f_back.f_code.co_filename) != _TEST:
        return
    code = frame.f_code
    path = os.path.realpath(code.co_filename)
    if path.startswith(_SRC + os.sep):
        _seen.add((os.path.relpath(path, os.path.dirname(_SRC)), code.co_firstlineno, code.co_name))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    sys.setprofile(_profile)
    try:
        yield
    finally:
        sys.setprofile(None)


def pytest_sessionfinish(session):
    with open(_OUT, "w") as f:
        json.dump(sorted(_seen), f)
"""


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


def prove_fails(
    clone: Path, test: str, python: str = sys.executable, timeout: float = 600, calls: list | None = None
) -> tuple[bool, str]:
    """Run the repro test on the clone as it is. True only when it fails on an assertion; an error while
    collecting or importing it is no repro. Returns (fails as a repro should, the end of pytest's output).

    With `calls` (a list), it is filled with what the test called in the clone's src/: (path, line, name)."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="sarathi-repro-") as tmp:
        env = {**os.environ, "PYTHONPATH": "src", "PYTHONDONTWRITEBYTECODE": "1"}  # the clone's code, as it is now
        cmd = [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", test]
        out = Path(tmp) / "calls.json"
        if calls is not None:
            (Path(tmp) / "sarathi_repro_trace.py").write_text(_TRACER)
            env["PYTHONPATH"] = os.pathsep.join(["src", tmp])
            env.update(
                SARATHI_TRACE_OUT=str(out),
                SARATHI_TRACE_TEST=os.path.realpath(clone / test),
                SARATHI_TRACE_SRC=os.path.realpath(clone / "src"),
            )
            cmd[3:3] = ["-p", "sarathi_repro_trace"]
        proc = subprocess.run(cmd, cwd=clone, env=env, capture_output=True, text=True, timeout=timeout)
        if calls is not None and out.is_file():
            calls.extend(tuple(c) for c in json.loads(out.read_text()))
    text = (proc.stdout + proc.stderr).strip()
    tail = "\n".join(text.splitlines()[-15:])
    if proc.returncode != 1:  # 0: it passes; 2: errors while collecting; 4, 5: usage or nothing collected
        return False, tail
    if re.search(r"^ERROR |\berror(s)? during collection\b", text, re.M | re.I):
        return False, tail
    return bool(re.search(r"^FAILED |\bAssertionError\b|\bassert\b", text, re.M)), tail


def _qualname(source: str, line: int, name: str) -> str:
    """`f` or `Class.m` for the function whose code starts at `line` (decorators included), as learnguard names it."""
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return name
    for node in tree.body:
        defs = [(None, node)] if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else []
        if isinstance(node, ast.ClassDef):
            defs = [(node.name, m) for m in node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for cls, fn in defs:
            starts = {fn.lineno, *(d.lineno for d in fn.decorator_list)}
            if line in starts and fn.name == name:
                return f"{cls}.{name}" if cls else name
    return name


def protected_calls(clone: Path, calls: list) -> list[str]:
    """The protected entries among the functions the repro test called itself, as `path::name` (or the path)."""
    hit: list[str] = []
    for path, line, name in calls:
        try:
            qual = _qualname((clone / path).read_text(errors="replace"), int(line), str(name))
        except OSError:
            continue
        for entry in learnguard.PROTECTED:
            epath, _, ename = entry.partition("::")
            if epath == path and (not ename or ename == qual or qual.startswith(ename + ".")):
                key = f"{path}::{qual}"
                if key not in hit:
                    hit.append(key)
    return hit


def write_proposal(out_dir: Path, test: str, base: str, summary: str, protected: list[str], tail: str) -> Path:
    """The bug, written up for a person: a self-fix may not change the code it needs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"needs-person-{Path(test).stem}-{base[:8]}.md"
    lines = [
        f"# Needs a person: the bug {test} reproduces",
        "",
        "The repro test calls protected code, so a self-fix run could not pass: the guard refuses edits to it and "
        "the learnguard check fails any change to it. Nothing was prepared and nothing was spent.",
        "",
        f"- Repro test: `{test}` (fails on an assertion at {base[:8]})",
        *([f"- The bug: {summary}"] if summary else []),
        "- Protected code it tests:",
        *[f"  - `{p}`" for p in protected],
        "",
        "Fix it in an ordinary pull request that a person reviews and merges. Keep the repro test with the fix.",
        "",
        "## The repro's output",
        "",
        "```",
        tail,
        "```",
        "",
    ]
    path.write_text("\n".join(lines))
    return path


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
    calls: list = []
    fails, tail = prove_fails(clone, rel, python, calls=calls)
    if not fails:
        raise SelfFixError(f"{rel} does not fail on an assertion on the clone as it is, so it reproduces nothing:\n{tail}")
    base = base_commit(clone)
    guarded = protected_calls(clone, calls)
    if guarded:
        proposal = write_proposal(out_dir, rel, base, summary, guarded, tail)
        raise NeedsPerson(
            f"{rel} tests protected code ({', '.join(guarded)}), which a self-fix may not change; "
            f"wrote the bug up for a person: {proposal}",
            str(proposal),
            guarded,
        )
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
