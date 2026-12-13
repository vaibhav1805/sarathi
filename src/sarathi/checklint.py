"""Catch contract checks that can never pass, before any work is paid for.

A model writing shell checks makes the same few mistakes: a ``$`` or ``^`` in the middle of an
extended regex (an anchor there, so the pattern can never match), a regex that does not compile, or a
command the check policy refuses to run (``git push``, ``curl``...), which fails whatever the work does.
A check like that fails at baseline as it should, then fails after a correct change too, and the
worker is sent back until the budget runs out. ``lint`` finds these from the text of the contract.
"""

from __future__ import annotations

import re
import shlex

from .contract import GoalContract
from .policy import CommandPolicy, PolicyError

_SEPARATORS = {"&&", "||", ";", "|", "!", "(", ")", "{", "}", "then", "do", "if", "else", "elif"}
# grep options that take an argument in the next word
_GREP_ARG_OPTS = set("efmABCDd")


def _words(cmd: str) -> list[tuple[str, bool]]:
    """Split a shell command into words the way bash would quote them.

    Returns (word, quoted) pairs; separators such as ``&&`` come back as their own words. Only
    quoting is handled (no expansion), which is all a pattern check needs. Inside double quotes a
    backslash before ``$ ` " \\`` is dropped, as in bash.
    """
    out: list[tuple[str, bool]] = []
    i, n = 0, len(cmd)
    cur, quoted, have = [], False, False

    def flush():
        nonlocal cur, quoted, have
        if have:
            out.append(("".join(cur), quoted))
        cur, quoted, have = [], False, False

    while i < n:
        ch = cmd[i]
        if ch in " \t\n":
            flush()
            i += 1
        elif ch == "'":
            j = cmd.find("'", i + 1)
            j = n if j < 0 else j
            cur.append(cmd[i + 1 : j])
            quoted = have = True
            i = j + 1
        elif ch == '"':
            i += 1
            while i < n and cmd[i] != '"':
                if cmd[i] == "\\" and i + 1 < n and cmd[i + 1] in '$`"\\':
                    cur.append(cmd[i + 1])
                    i += 2
                else:
                    cur.append(cmd[i])
                    i += 1
            quoted = have = True
            i += 1
        elif ch == "\\" and i + 1 < n:
            cur.append(cmd[i + 1])
            have = True
            i += 2
        elif cmd.startswith(("&&", "||"), i):
            flush()
            out.append((cmd[i : i + 2], False))
            i += 2
        elif ch in ";|()":
            flush()
            out.append((ch, False))
            i += 1
        else:
            cur.append(ch)
            have = True
            i += 1
    flush()
    return out


def _segments(cmd: str) -> list[list[str]]:
    segs: list[list[str]] = [[]]
    for word, quoted in _words(cmd):
        if not quoted and word in _SEPARATORS:
            segs.append([])
        else:
            segs[-1].append(word)
    return [s for s in segs if s]


def _grep_patterns(argv: list[str]) -> tuple[str, list[str]]:
    """Return (dialect, patterns) for a grep command line; dialect is 'F', 'E', 'P' or 'G'."""
    dialect, patterns, positional = "G", [], []
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--":
            positional += argv[i + 1 :]
            break
        if a.startswith("--"):
            name, _, val = a[2:].partition("=")
            if name == "fixed-strings":
                dialect = "F"
            elif name == "extended-regexp":
                dialect = "E" if dialect != "F" else dialect
            elif name == "perl-regexp":
                dialect = "P"
            elif name == "regexp":
                if val:
                    patterns.append(val)
                elif i + 1 < len(argv):
                    patterns.append(argv[i + 1])
                    i += 1
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                f = a[j]
                if f == "F":
                    dialect = "F"
                elif f == "E" and dialect != "F":
                    dialect = "E"
                elif f == "P":
                    dialect = "P"
                if f in _GREP_ARG_OPTS:
                    val = a[j + 1 :] or (argv[i + 1] if i + 1 < len(argv) else "")
                    if not a[j + 1 :]:
                        i += 1
                    if f == "e":
                        patterns.append(val)
                    break
                j += 1
            i += 1
            continue
        positional.append(a)
        i += 1
    if not patterns and positional:
        patterns.append(positional[0])
    return dialect, patterns


def misplaced_anchors(pattern: str) -> list[str]:
    """Anchors in an extended or Perl regex that sit where they can never match.

    A ``$`` followed by more pattern, or a ``^`` after something, matches only at a line edge,
    so ``foo$bar`` never matches a single line. Escaped characters and bracket expressions are skipped.
    """
    found = []
    i, n, depth = 0, len(pattern), 0
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            # skip a bracket expression; ']' right after '[' or '[^' is literal
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "$":
            rest = pattern[i + 1 :]
            if rest and rest[0] not in "|)":
                found.append(f"'$' before {rest[:20]!r}")
        elif ch == "^":
            before = pattern[:i]
            if before and before[-1] not in "(|" and not before.endswith(("(?:", "(?m)")):
                found.append(f"'^' after {before[-20:]!r}")
        i += 1
    return found


def lint(contract: GoalContract) -> list[str]:
    """Problems that make a check impossible to pass, one line each, naming the check."""
    problems = []
    for c in contract.criteria:
        if c.kind == "file_contains" and c.pattern:
            try:
                re.compile(c.pattern)
            except re.error as exc:
                problems.append(f"{c.id}: pattern /{c.pattern}/ is not a valid regex ({exc})")
                continue
            for a in misplaced_anchors(c.pattern):
                problems.append(f"{c.id}: pattern /{c.pattern}/ can never match: {a} is an anchor there")
        if c.kind == "command" and c.run:
            try:
                CommandPolicy().check(c.run)
            except PolicyError as exc:
                problems.append(
                    f"{c.id}: the check policy will refuse to run it ({exc}), so it can never pass;"
                    " test the same thing without that command"
                )
                continue
            for seg in _segments(c.run):
                if not seg or seg[0].rsplit("/", 1)[-1] not in ("grep", "egrep"):
                    continue
                dialect, patterns = _grep_patterns(seg if seg[0] != "egrep" else ["grep", "-E", *seg[1:]])
                if dialect not in ("E", "P"):
                    continue
                for p in patterns:
                    for a in misplaced_anchors(p):
                        problems.append(
                            f"{c.id}: grep pattern {shlex.quote(p)} can never match: {a} is an anchor there"
                            " (inside double quotes the shell turns \\$ into $); use grep -F for literal code"
                        )
    return problems
