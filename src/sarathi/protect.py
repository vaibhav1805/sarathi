"""Function-level protection.

A protected path may name a single function or test instead of a whole file:

    tests/test_slugify.py::test_basic           pytest node id
    tests/test_api.py::TestCart::test_add        class::method
    src/app/gate.py::Gate._check                 class.method (Python, as learnguard.py names it)
    tests/test_api.py::test_sum[1-2]             parametrised id (params ignored)
    cart/cart_test.go::TestAddItem               Go test
    web/cart.spec.js::adds an item               JS it()/test() by its title
    src/test/java/CartTest.java::addsItem        Java/Kotlin method

The worker may still edit the rest of the file (for example to add a new
test). Sarathi snapshots each named function before work and adds a blocking
check that it is still there and unchanged.
"""

from __future__ import annotations

import ast
import hashlib
import re
from pathlib import Path

SEP = "::"


def split(entry: str) -> tuple[str, list[str]] | None:
    """'path::A::b' -> ('path', ['A', 'b']); None for a plain path."""
    if SEP not in entry:
        return None
    path, *names = entry.split(SEP)
    names = [re.sub(r"\[.*\]$", "", n).strip() for n in names]
    if path.endswith(".py"):  # `Class.method`, as learnguard names it, is `Class::method`
        names = [part for n in names for part in n.split(".")]
    names = [n for n in names if n]
    if not path or not names:
        return None
    return path, names


def _python(text: str, names: list[str]) -> str | None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    body: list[ast.stmt] = tree.body
    found: ast.stmt | None = None
    for name in names:
        found = next(
            (n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name),
            None,
        )
        if found is None:
            return None
        body = getattr(found, "body", [])
    if found is None:
        return None
    lines = text.splitlines()
    start = min([found.lineno] + [d.lineno for d in getattr(found, "decorator_list", [])])
    return "\n".join(lines[start - 1 : found.end_lineno])


def _block_from(text: str, pos: int) -> str | None:
    """From pos, take the line start to the end of the first balanced {...}."""
    open_at = text.find("{", pos)
    if open_at < 0:
        return None
    depth, i, quote = 0, open_at, None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'`":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                start = text.rfind("\n", 0, pos) + 1
                return text[start : i + 1]
        i += 1
    return None


def _braced(text: str, names: list[str]) -> str | None:
    name = names[-1]
    n = re.escape(name)
    patterns = [
        rf"\b(?:it|test|specify|describe)(?:\.\w+)?\(\s*(['\"`]){n}\1",  # JS/TS by title
        rf"\bfunc\s+(?:\([^)]*\)\s*)?{n}\s*\(",  # Go
        rf"\bfn\s+{n}\s*[<(]",  # Rust
        rf"\bfunction\s*\*?\s+{n}\s*\(",  # JS function
        rf"\b{n}\s*[:=]\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>)",  # JS arrow/assigned
        rf"\b(?:public|private|protected|internal|static|void|fun|override|async)\b[^\n;{{}}]*\b{n}\s*\(",  # Java/Kotlin/C#/PHP
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return _block_from(text, m.start())
    return None


def extract(text: str, path: str, names: list[str]) -> str | None:
    if path.endswith(".py"):
        return _python(text, names)
    return _braced(text, names)


def fingerprint(source: str) -> str:
    norm = "\n".join(line.rstrip() for line in source.strip().splitlines())
    return hashlib.sha256(norm.encode()).hexdigest()


def snapshot(repo: Path, entry: str) -> str | None:
    """Fingerprint of the named function now, or None if it can't be found."""
    parts = split(entry)
    if parts is None:
        return None
    path, names = parts
    p = (Path(repo) / path).resolve()
    if not p.is_file() or Path(repo).resolve() not in p.parents:
        return None
    src = extract(p.read_text(errors="replace"), path, names)
    return fingerprint(src) if src else None
