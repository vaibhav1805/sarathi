"""Repo context for contract derivation: cheap facts gathered without a model.

The deriving agent can read the repo itself; this gives it a head start and
tells it which richer sources exist (crossdep for cross-service dependencies,
Graphify for the code graph).
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".sarathi",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "target",
    "vendor",
    "graphify-out",
}


@dataclass
class RepoContext:
    root: Path
    files: list[str] = field(default_factory=list)
    truncated: bool = False
    readme: str = ""
    conventions: list[str] = field(default_factory=list)  # CLAUDE.md, AGENTS.md, CONTRIBUTING.md found
    test_commands: list[str] = field(default_factory=list)
    crossdep_db: str | None = None
    crossdep_bin: str | None = None
    graphify_graph: str | None = None
    impact: str = ""  # callers of the services the request names, from crossdep
    discovery: str = ""  # what Sarathi found for a ticket (see discover.py)
    gaps: list[str] = field(default_factory=list)  # what the ticket leaves open; the contract must state assumptions
    research: str = ""  # the research stage's requirements (stages.py)
    design: str = ""  # the design stage's approach for this repo (stages.py)
    lessons: str = ""  # accepted lessons from earlier runs in this repo, as quoted notes (lessons.py)

    def render(self) -> str:
        parts = [f"Repo root: {self.root}"]
        if self.test_commands:
            parts.append("Likely test/lint commands: " + "; ".join(self.test_commands))
        if self.conventions:
            parts.append("Convention files (read them): " + ", ".join(self.conventions))
        if self.crossdep_db:
            parts.append(
                f"crossdep dependency database: {self.crossdep_db} (MCP tools available: get_dependencies, "
                "get_dependents, get_edge_evidence, get_edge_code, find_services, get_owner)"
            )
        if self.impact:
            parts.append(self.impact)
        if self.discovery:
            parts.append(self.discovery)
        if self.research:
            parts.append(self.research)
        if self.design:
            parts.append(self.design)
        if self.lessons:
            parts.append(self.lessons)
        more = [g for g in self.gaps if g not in self.discovery]  # a ticket's gaps are already in its discovery
        if more:
            parts.append("Points left open (state an assumption for each in the contract):\n" + "\n".join(f"- {g}" for g in more))
        if self.graphify_graph:
            parts.append(f"Graphify code graph: {self.graphify_graph}")
        listing = "\n".join(self.files) + ("\n... (truncated)" if self.truncated else "")
        parts.append("Files:\n" + listing)
        if self.readme:
            parts.append("README (start):\n" + self.readme)
        return "\n\n".join(parts)


def _detect_tests(root: Path) -> list[str]:
    cmds: list[str] = []
    if (
        (root / "pyproject.toml").exists()
        or (root / "pytest.ini").exists()
        or (root / "setup.cfg").exists()
        or (root / "tests").is_dir()
    ):
        cmds.append("python -m pytest -q")
    pkg = root / "package.json"
    if pkg.exists():
        try:
            scripts = json.loads(pkg.read_text()).get("scripts", {})
            for name in ("test", "lint", "typecheck"):
                if name in scripts:
                    cmds.append(f"npm run {name}")
        except (ValueError, OSError):
            pass
    if (root / "go.mod").exists():
        cmds += ["go build ./...", "go test ./..."]
    if (root / "Cargo.toml").exists():
        cmds.append("cargo test")
    mk = root / "Makefile"
    if mk.exists():
        text = mk.read_text(errors="replace")
        for target in ("test", "check", "lint"):
            if f"\n{target}:" in "\n" + text:
                cmds.append(f"make {target}")
    return cmds


def gather(root: str | Path, max_files: int = 300, crossdep_db: str | None = None) -> RepoContext:
    root = Path(root).resolve()
    ctx = RepoContext(root=root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".tox"))
        for f in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, f), root)
            if len(ctx.files) >= max_files:
                ctx.truncated = True
                break
            ctx.files.append(rel)
        if ctx.truncated:
            break
    for name in ("README.md", "README.rst", "README"):
        p = root / name
        if p.exists():
            ctx.readme = p.read_text(errors="replace")[:3000]
            break
    ctx.conventions = [n for n in ("CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md", ".claude/CLAUDE.md") if (root / n).exists()]
    ctx.test_commands = _detect_tests(root)
    db = crossdep_db or os.environ.get("CROSSDEP_DB")
    if not db and (root / "crossdep.db").exists():
        db = str(root / "crossdep.db")
    if db and Path(db).exists():
        ctx.crossdep_db = str(Path(db).resolve())
        ctx.crossdep_bin = os.environ.get("SARATHI_CROSSDEP_BIN") or shutil.which("crossdep")
    g = root / "graphify-out" / "graph.json"
    if g.exists():
        ctx.graphify_graph = str(g)
    return ctx
