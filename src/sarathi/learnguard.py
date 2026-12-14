"""The protected list: the code a self-fix may never change (learning mode).

Learning mode lets Sarathi fix bugs in Sarathi. It must not be able to weaken what judges it: the
budget, the approval gate, the check policy, the hooks and guards, the verifier, the reviewers and
the security review, the secret and tool allowlists, and learning mode itself. Those parts are
listed here. A change from a `learned` pull request that touches one fails, and the fix goes to a
person instead (`needs-human`).

An entry is a file (`src/sarathi/budget.py`), or one function or method in a file
(`src/sarathi/jobs.py::decide`, `src/sarathi/gatesteps.py::GateSteps._security`). For a function,
only a change to that function's code counts (compared as parsed code, so a comment or a blank line
elsewhere in the file does not). Existing test functions are protected the same way: a self-fix may
add tests, never edit or delete one that is already there (`tests/learned/` excepted, since those are
the repro tests the fix exists to make pass).

This file uses the standard library only, so CI can run the copy from the base branch against the
pull request's head:

    python learnguard.py --base origin/main --head HEAD

Exit 0: nothing protected changed. Exit 1: the list of what changed, one per line. `--worktree`
compares the working tree, uncommitted edits included, with --base: a self-fix run's contract uses it.
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys

PROTECTED: tuple[str, ...] = (
    # money
    "src/sarathi/budget.py",
    # the approval gate: a person approves the exact contract before any work
    "src/sarathi/jobs.py::decide",
    "src/sarathi/jobs.py::wait_for_decision",
    "src/sarathi/cli.py::_approve_interactive",
    "src/sarathi/cli.py::_approve_refinement",
    # what a check may run, and what the worker may touch
    "src/sarathi/policy.py",
    "src/sarathi/hooks.py",
    "src/sarathi/guard.py",
    "src/sarathi/protect.py",
    # the judge: checks, reviewers, the security review and its scanners
    "src/sarathi/verifier.py",
    "src/sarathi/council.py",
    "src/sarathi/gatesteps.py::GateSteps._security",
    "src/sarathi/scan.py",
    # what stays secret, and which tools discovery may run
    "src/sarathi/secretfiles.py",
    "src/sarathi/localtools.py",
    # learning mode itself
    "src/sarathi/retro.py",
    "src/sarathi/learnguard.py",
    ".github/workflows/learned-guard.yml",
)
TESTS = "tests/"
LEARNED_TESTS = "tests/learned/"


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _show(ref: str, path: str) -> str | None:
    try:
        return _git("show", f"{ref}:{path}")
    except subprocess.CalledProcessError:
        return None  # not in that revision


def functions(source: str | None) -> dict[str, str]:
    """Each top-level function and class method, by name (`f`, `Class.m`), as its parsed code."""
    if source is None:
        return {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {"<unparsable>": source}
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = ast.dump(node)
        elif isinstance(node, ast.ClassDef):
            out[node.name] = ast.dump(node)  # the class as a whole (for test classes)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out[f"{node.name}.{item.name}"] = ast.dump(item)
    return out


def violations(changed: dict[str, tuple[str | None, str | None]]) -> list[str]:
    """What protected code a change touches. `changed` maps a path to its (base, head) text,
    None where the file does not exist on that side."""
    bad: list[str] = []
    for entry in PROTECTED:
        path, _, name = entry.partition("::")
        if path not in changed:
            continue
        base, head = changed[path]
        if not name:
            if base != head:
                bad.append(f"{path}: protected file changed")
            continue
        before, after = functions(base).get(name), functions(head).get(name)
        if before != after:
            bad.append(f"{entry}: protected function " + ("removed" if after is None else "changed"))
    for path, (base, head) in sorted(changed.items()):
        if not path.startswith(TESTS) or path.startswith(LEARNED_TESTS) or not path.endswith(".py") or base is None:
            continue
        before, after = functions(base), functions(head)
        for name, code in before.items():
            if not name.split(".")[-1].startswith("test"):  # test functions and test methods; a class may gain tests
                continue
            if after.get(name) != code:
                bad.append(f"{path}::{name}: existing test " + ("removed" if name not in after else "changed"))
    return bad


def changed_between(base: str, head: str) -> dict[str, tuple[str | None, str | None]]:
    paths = [p for p in _git("diff", "--name-only", f"{base}...{head}").splitlines() if p.strip()]
    merge_base = _git("merge-base", base, head).strip()
    return {p: (_show(merge_base, p), _show(head, p)) for p in paths}


def worktree_changes(base: str) -> dict[str, tuple[str | None, str | None]]:
    """What the working tree changed since `base`, committed or not, new files included: the view a
    self-fix run's contract check needs, since the worker's edits are not committed yet."""
    paths = {p for p in _git("diff", "--name-only", base).splitlines() if p.strip()}
    paths |= {p for p in _git("ls-files", "--others", "--exclude-standard").splitlines() if p.strip()}
    out: dict[str, tuple[str | None, str | None]] = {}
    for p in sorted(paths):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                head: str | None = f.read()
        except OSError:
            head = None  # deleted
        out[p] = (_show(base, p), head)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="fail when a change touches code a self-fix may not change")
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--worktree", action="store_true", help="compare the working tree (uncommitted edits too) with --base")
    ap.add_argument("--list", action="store_true", help="print the protected list and exit")
    args = ap.parse_args(argv)
    if args.list:
        print("\n".join(PROTECTED))
        return 0
    bad = violations(worktree_changes(args.base) if args.worktree else changed_between(args.base, args.head))
    if bad:
        print("this change touches code a self-fix may not change; a person has to make it (needs-human):")
        print("\n".join("  " + b for b in bad))
        return 1
    print("no protected code changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
