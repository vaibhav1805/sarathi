"""Independent verifier: runs the contract's checks itself.

The worker never grades its own work. The verifier reads the repo as it is on
disk, runs each deterministic check in a fresh subprocess, and asks a fresh,
read-only reviewer only for kind=review criteria (which are advisory unless
marked blocking, and can never be the only blocking check).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from . import protect
from .contract import Criterion, GoalContract
from .policy import CommandPolicy, PolicyError

OUTPUT_TAIL = 4000


class Reviewer(Protocol):
    def review(self, question: str, repo: Path, contract: GoalContract) -> tuple[bool, str]: ...


@dataclass
class CheckResult:
    id: str
    passed: bool
    blocking: bool
    detail: str = ""

    def line(self) -> str:
        mark = "PASS" if self.passed else "FAIL"
        tag = "" if self.blocking else " (advisory)"
        return f"[{mark}] {self.id}{tag}: {self.detail}".rstrip()


@dataclass
class Report:
    results: list[CheckResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results if r.blocking)

    @property
    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if r.blocking and not r.passed]

    def summary(self) -> str:
        return "\n".join(r.line() for r in self.results)

    def to_dict(self) -> dict:
        return {"passed": self.passed, "results": [r.__dict__ for r in self.results]}


class Verifier:
    def __init__(
        self,
        repo: Path,
        policy: CommandPolicy | None = None,
        reviewer: Reviewer | None = None,
        timeout: float = 600,
        env: dict[str, str] | None = None,
        graph=None,
    ) -> None:
        self.repo = Path(repo).resolve()
        self.policy = policy or CommandPolicy()
        self.reviewer = reviewer
        self.timeout = timeout
        self.env = env
        self.graph = graph  # impact.DepGraph, for kind=impact_scope

    def verify(self, contract: GoalContract, include_reviews: bool = True, only: set[str] | None = None) -> Report:
        """Run the contract's checks; `only` limits them to those ids (the rest are not in the report)."""
        report = Report()
        for c in contract.criteria:
            if c.kind == "review" and not include_reviews:
                continue
            if only is not None and c.id not in only:
                continue
            report.results.append(self._check(c, contract))
        return report

    def _safe_path(self, rel: str) -> Path:
        p = (self.repo / rel).resolve()
        if p != self.repo and self.repo not in p.parents:
            raise PolicyError(f"path {rel!r} escapes the repo")
        return p

    def _check(self, c: Criterion, contract: GoalContract) -> CheckResult:
        try:
            if c.kind == "command":
                return self._command(c)
            if c.kind == "file_exists":
                ok = self._safe_path(c.path or "").exists()
                return CheckResult(c.id, ok, c.blocking, "exists" if ok else f"{c.path} not found")
            if c.kind == "file_contains":
                p = self._safe_path(c.path or "")
                if not p.is_file():
                    return CheckResult(c.id, False, c.blocking, f"{c.path} not found")
                ok = re.search(c.pattern or "", p.read_text(errors="replace"), re.MULTILINE) is not None
                return CheckResult(c.id, ok, c.blocking, "pattern found" if ok else f"/{c.pattern}/ not in {c.path}")
            if c.kind == "function_unchanged":
                return self._function(c)
            if c.kind == "impact_scope":
                return self._scope(c, contract)
            if c.kind == "review":
                if self.reviewer is None:
                    return CheckResult(c.id, not c.blocking, c.blocking, "no reviewer configured")
                ok, why = self.reviewer.review(c.question or "", self.repo, contract)
                return CheckResult(c.id, ok, c.blocking, why[:OUTPUT_TAIL])
        except PolicyError as exc:
            return CheckResult(c.id, False, c.blocking, str(exc))
        return CheckResult(c.id, False, c.blocking, f"unknown kind {c.kind}")

    def _function(self, c: Criterion) -> CheckResult:
        entry = f"{c.path}::{c.pattern}"
        self._safe_path(c.path or "")
        now = protect.snapshot(self.repo, entry)
        if now is None:
            return CheckResult(c.id, False, c.blocking, f"{entry} was removed or can no longer be found")
        if now != c.expect:
            return CheckResult(c.id, False, c.blocking, f"{entry} was changed; it is protected")
        return CheckResult(c.id, True, c.blocking, "unchanged")

    def _scope(self, c: Criterion, contract: GoalContract) -> CheckResult:
        if self.graph is None:
            return CheckResult(c.id, True, c.blocking, "no dependency graph; scope not checked")
        from .impact import scope_violations

        bad, summary = scope_violations(self.graph, self.repo, contract)
        if bad:
            return CheckResult(c.id, False, c.blocking, "; ".join(bad))
        return CheckResult(c.id, True, c.blocking, summary)

    def _command(self, c: Criterion) -> CheckResult:
        cmd = c.run or ""
        self.policy.check(cmd)
        env = dict(os.environ if self.env is None else self.env)
        # Checks never see model credentials.
        for k in list(env):
            if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "AWS_SECRET", "OPENROUTER")):
                env.pop(k)
        # Checks must not leave files behind (python -m py_compile writes __pycache__).
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        with tempfile.TemporaryDirectory(prefix="sarathi-check-") as tmp:
            cwd = self._view(c.ignore, Path(tmp)) if c.ignore else self.repo
            try:
                proc = subprocess.run(
                    cmd,
                    shell=True,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                )
            except subprocess.TimeoutExpired:
                return CheckResult(c.id, False, c.blocking, f"`{cmd}` timed out after {self.timeout:.0f}s")
        ok = proc.returncode == c.expect_exit
        out = (proc.stdout + proc.stderr)[-OUTPUT_TAIL:].strip()
        hidden = f" without {', '.join(c.ignore)}" if c.ignore else ""
        detail = f"`{cmd}`{hidden} exit {proc.returncode}" + ("" if ok else f" (want {c.expect_exit})\n{out}")
        return CheckResult(c.id, ok, c.blocking, detail)

    def _view(self, ignore: list[str], tmp: Path) -> Path:
        """A copy of the repo without the ignored paths, so the check sees everything else unchanged."""
        for rel in ignore:
            self._safe_path(rel)
        view = tmp / self.repo.name
        shutil.copytree(self.repo, view, symlinks=True)
        for rel in ignore:
            p = view / rel
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            elif p.exists() or p.is_symlink():
                p.unlink()
        return view
