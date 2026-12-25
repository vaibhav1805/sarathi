"""Guards around what the commander and the worker may do.

These are cheap, deterministic gates. They do not replace a sandbox: run
Sarathi inside a container (see README) because hooks and MCP servers run
outside Claude Code's own Bash sandbox.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field

# Commands a contract check must never run. Checks are read-and-test only.
_DENY_PATTERNS = [
    r"\brm\s+-[a-z]*r[a-z]*f?\s+(/|~|\$HOME)(\s|$)",
    r"\bsudo\b",
    r"\bgit\s+push\b",
    r"\bgit\s+reset\s+--hard\b",
    r"\bgh\s+(pr\s+merge|repo\s+delete|api)\b",
    r"\b(curl|wget)\b[^|]*\|\s*(sh|bash)\b",
    r"\bmkfs\b",
    r"\bdd\s+if=",
    r":\(\)\s*\{",
    r"\bchmod\s+-R\s+777\s+/",
]


class PolicyError(PermissionError):
    pass


@dataclass
class CommandPolicy:
    """The deny list for check commands. There is no length limit: a real end-to-end check can be a long
    script (the Dec 14 gitsplit v2 run needed one past 2,000 characters), and the patterns below search the
    whole command however long it is."""

    deny: list[str] = field(default_factory=lambda: list(_DENY_PATTERNS))

    def check(self, command: str) -> None:
        for pat in self.deny:
            if re.search(pat, command):
                raise PolicyError(f"check command refused by policy ({pat}): {command}")


def is_protected(rel_path: str, protected: list[str]) -> bool:
    """Whole-file protection. Entries naming one function (path::name) leave the file
    editable; Sarathi checks those functions separately (see protect.py)."""
    rel = rel_path.lstrip("./")
    for pat in protected:
        if "::" in pat:
            continue
        p = pat.lstrip("./")
        if rel == p or fnmatch.fnmatch(rel, p) or rel.startswith(p.rstrip("/") + "/"):
            return True
    return False
