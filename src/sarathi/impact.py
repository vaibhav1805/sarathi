"""Cross-service impact: who calls the code a change touches.

A single repo view sees the service being edited. It does not see the
frontend that calls it, or the load generator that calls the frontend's
gateway route that proxies to it. crossdep does: it holds the service graph
with evidence for each edge. Sarathi uses it three ways:

1. Before the contract: list the callers of services the request names, with
   the file and line of each piece of evidence, so the deriving model writes
   checks for them.
2. After the contract: every caller of a service the contract says it
   touches (up to `depth` hops) must have a blocking check marked
   `protects: "caller->service"`, or a waiver with a reason. Otherwise the
   contract is sent back once, then rejected.
3. After each attempt: the files actually changed are mapped to services. If
   the worker changed a service that has callers but the contract did not
   declare it, the `impact-scope` check fails.

crossdep is queried through its CLI (`--json`), so Sarathi needs no Go code
and no network. Anything that implements `DepGraph` works, which is how the
tests run without crossdep installed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .context import SKIP_DIRS

TEXT_EXT = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".java", ".kt", ".php", ".rb", ".rs", ".cs",
    ".conf", ".template", ".yaml", ".yml", ".json", ".toml", ".env", ".sh", ".html",
}  # fmt: skip
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".java", ".kt", ".php", ".rb", ".rs", ".cs"}


@dataclass
class Evidence:
    file: str
    line: int | None
    detail: str
    origin: str  # "crossdep:<reader>" or "call-site"

    def render(self) -> str:
        loc = f"{self.file}:{self.line}" if self.line else self.file
        return f"{loc} ({self.detail}; {self.origin})"


@dataclass
class Caller:
    caller: str
    service: str
    depth: int
    confidence: float
    via: str | None = None
    evidence: list[Evidence] = field(default_factory=list)

    @property
    def edge(self) -> str:
        return f"{self.caller}->{self.service}"


class DepGraph(Protocol):
    def services(self) -> list[str]: ...
    def owner(self, path: str) -> str | None: ...
    def dependents(self, service: str, depth: int) -> list[tuple[str, int, float]]: ...
    def evidence(self, frm: str, to: str) -> list[Evidence]: ...


class CrossdepGraph:
    """crossdep's database, read through its CLI."""

    def __init__(self, binary: str, db: str, repo: Path, min_confidence: float = 0.5, timeout: float = 60) -> None:
        self.binary, self.db, self.repo = binary, db, Path(repo).resolve()
        self.min_confidence, self.timeout = min_confidence, timeout
        self._owners: dict[str, str | None] = {}

    def _q(self, *args: str) -> dict | list | None:
        cmd = [self.binary, *args, "--db", self.db, "--json", "--min-confidence", str(self.min_confidence)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout)
        except ValueError:
            return None

    def services(self) -> list[str]:
        out = self._q("services", "--kind", "service")
        return [s["id"] for s in out] if isinstance(out, list) else []

    def owner(self, path: str) -> str | None:
        if path not in self._owners:
            out = self._q("owner", path)
            self._owners[path] = out.get("service") if isinstance(out, dict) else None
        return self._owners[path]

    def dependents(self, service: str, depth: int) -> list[tuple[str, int, float]]:
        out = self._q("dependents", service, "--depth", str(depth))
        if not isinstance(out, dict):
            return []
        return [
            (d["node"], int(d.get("depth", 1)), float(d.get("confidence", 0)))
            for d in out.get("dependents") or []
            if d.get("kind", "service") == "service"
        ]

    def evidence(self, frm: str, to: str) -> list[Evidence]:
        out = self._q("edge", frm, to)
        if not isinstance(out, dict):
            return []
        return [
            Evidence(
                repo_relative(self.repo, e.get("source", "")),
                e.get("line"),
                e.get("detail", ""),
                f"crossdep:{e.get('reader')}",
            )
            for e in out.get("evidence", [])
        ]


@dataclass
class StaticGraph:
    """In-memory graph: owners maps a path prefix to a service; edges maps 'a->b' to evidence."""

    owners: dict[str, str]
    edges: dict[str, list[Evidence]] = field(default_factory=dict)

    def services(self) -> list[str]:
        names = set(self.owners.values())
        for e in self.edges:
            names.update(e.split("->"))
        return sorted(names)

    def owner(self, path: str) -> str | None:
        best = max((p for p in self.owners if path == p or path.startswith(p.rstrip("/") + "/")), key=len, default=None)
        return self.owners[best] if best else None

    def dependents(self, service: str, depth: int) -> list[tuple[str, int, float]]:
        seen: dict[str, int] = {}
        frontier = [service]
        for d in range(1, depth + 1):
            nxt = []
            for s in frontier:
                for e in self.edges:
                    a, b = e.split("->")
                    if b == s and a != service and a not in seen:
                        seen[a] = d
                        nxt.append(a)
            frontier = nxt
        return [(a, d, 0.8) for a, d in seen.items()]

    def evidence(self, frm: str, to: str) -> list[Evidence]:
        return list(self.edges.get(f"{frm}->{to}", []))


def repo_relative(repo: Path, source: str) -> str:
    """crossdep paths are relative to its scan root; find the suffix that exists in this repo."""
    parts = Path(source).parts
    for i in range(len(parts)):
        cand = Path(*parts[i:])
        if (repo / cand).exists():
            return str(cand)
    return source


def graph_for(repo: Path, crossdep_db: str | None, crossdep_bin: str | None) -> CrossdepGraph | None:
    if crossdep_db and crossdep_bin:
        return CrossdepGraph(crossdep_bin, crossdep_db, repo)
    return None


def services_named(prompt: str, services: list[str]) -> list[str]:
    """Services the request mentions by name (word match, case-insensitive)."""
    low = prompt.lower()
    return [s for s in services if re.search(rf"(?<![\w-]){re.escape(s.lower())}(?![\w-])", low)]


def _route_patterns(service: str) -> list[re.Pattern[str]]:
    s = re.escape(service)
    return [
        re.compile(rf"/api/{s}/"),  # gateway route, e.g. nginx /api/payment/
        re.compile(rf"https?://{s}[:/]"),  # direct URL
        re.compile(rf"\b{s.upper()}_(HOST|URL|ADDR|ENDPOINT)\b"),  # env-configured host
    ]


def call_sites(repo: Path, service: str, limit: int = 40) -> list[tuple[str, int, str]]:
    """Lines anywhere in the repo that address SERVICE over the network."""
    pats = _route_patterns(service)
    hits: list[tuple[str, int, str]] = []
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for f in sorted(filenames):
            p = Path(dirpath) / f
            if p.suffix not in TEXT_EXT and "Dockerfile" not in f:
                continue
            try:
                if p.stat().st_size > 1_000_000:
                    continue
                lines = p.read_text(errors="replace").splitlines()
            except OSError:
                continue
            rel = str(p.relative_to(repo))
            for i, line in enumerate(lines, 1):
                if any(pt.search(line) for pt in pats):
                    hits.append((rel, i, line.strip()[:160]))
                    if len(hits) >= limit:
                        return hits
    return hits


def callers_of(graph: DepGraph, repo: Path, services: list[str], depth: int = 2) -> list[Caller]:
    """Every service that calls one of SERVICES, directly or through another caller, with evidence."""
    repo = Path(repo).resolve()
    out: list[Caller] = []
    for svc in services:
        deps = graph.dependents(svc, depth)
        direct = {name for name, d, _ in deps if d == 1}
        sites = call_sites(repo, svc)
        for name, d, conf in deps:
            if name == svc:
                continue
            c = Caller(caller=name, service=svc, depth=d, confidence=conf)
            if d == 1:
                c.evidence = graph.evidence(name, svc)
            else:
                via = next((m for m in direct if graph.evidence(name, m)), None)
                c.via = via
                if via:
                    c.evidence = graph.evidence(name, via)
            for rel, line, text in sites:
                if graph.owner(rel) == name:
                    c.evidence.append(Evidence(rel, line, text, "call-site"))
            out.append(c)
    return out


def render(callers: list[Caller]) -> str:
    if not callers:
        return ""
    lines = ["Callers of the services this request touches (from crossdep; check each one still works):"]
    for c in callers:
        hop = "" if c.depth == 1 else f", {c.depth} hops via {c.via or '?'}"
        lines.append(f"- {c.edge} (confidence {c.confidence:.2f}{hop})")
        declared = [e for e in c.evidence if e.origin != "call-site"][:3]
        sites = sorted((e for e in c.evidence if e.origin == "call-site"), key=lambda e: Path(e.file).suffix not in CODE_EXT)
        for e in declared + sites[:6]:
            lines.append(f"    {e.render()}")
    return "\n".join(lines)


def coverage_gaps(contract, callers: list[Caller]) -> list[str]:
    """Edges into the contract's services with no blocking deterministic check and no waiver."""
    covered = {c.protects for c in contract.criteria if c.protects and c.blocking and c.deterministic}
    waived = {w.edge for w in contract.waivers}
    gaps = []
    for c in callers:
        if c.service in contract.services and c.edge not in covered and c.edge not in waived and c.edge not in gaps:
            gaps.append(c.edge)
    return gaps


def changed_files(repo: Path) -> list[str] | None:
    """Files changed since HEAD (tracked and new). None if REPO is not in a git work tree."""
    try:
        diff = subprocess.run(
            ["git", "diff", "--name-only", "--relative", "HEAD"], cwd=repo, capture_output=True, text=True, timeout=60
        )
        new = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"], cwd=repo, capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if diff.returncode != 0 or new.returncode != 0:
        return None
    files = {f for f in (diff.stdout + new.stdout).splitlines() if f and not f.startswith(".sarathi")}
    return sorted(files)


def scope_violations(graph: DepGraph, repo: Path, contract, depth: int = 1) -> tuple[list[str], str]:
    """Services the worker changed that have callers but that the contract did not declare.

    A caller named in a `protects` edge may change (updating a caller to follow
    the new API is expected); any other changed service with callers must be
    listed in the contract's `services`.
    """
    files = changed_files(repo)
    if files is None:
        return [], "not a git work tree; scope not checked"
    touched: dict[str, list[str]] = {}
    for f in files:
        s = graph.owner(f)
        if s:
            touched.setdefault(s, []).append(f)
    allowed = set(contract.services) | {c.protects.split("->")[0] for c in contract.criteria if c.protects}
    bad = []
    for s, fs in sorted(touched.items()):
        if s in allowed:
            continue
        callers = [n for n, _, _ in graph.dependents(s, depth)]
        if callers:
            bad.append(f"{s} changed ({', '.join(fs[:3])}) but the contract does not cover it; {', '.join(callers)} call it")
    summary = "changed services: " + (", ".join(sorted(touched)) or "none")
    return bad, summary


def coverage_dot(contract, callers: list[Caller]) -> str:
    """Graphviz DOT of the changed services, their callers (from crossdep) and what covers each edge.

    Green edge: a blocking check protects it (labelled with the check ids). Grey dashed: waived
    (labelled with the reason). Red: neither, so the contract would be sent back.
    """

    def q(text: str) -> str:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'

    def wrap(text: str, width: int = 38) -> str:
        words, lines, cur = text.split(), [], ""
        for w in words:
            if cur and len(cur) + len(w) + 1 > width:
                lines.append(cur)
                cur = w
            else:
                cur = f"{cur} {w}".strip()
        return "\n".join(lines + [cur] if cur else lines)

    checks: dict[str, list[str]] = {}
    for c in contract.criteria:
        if c.protects and c.blocking and c.deterministic:
            checks.setdefault(c.protects, []).append(c.id)
    waived = {w.edge: w.reason for w in contract.waivers}
    out = [
        "digraph impact {",
        '  graph [rankdir=LR, fontname="Helvetica", fontsize=12, labelloc=t, bgcolor="white", pad=0.3, nodesep=0.4, ranksep=1.0,'
        ' label="Callers of the changed services, and what in the contract covers each"];',
        '  node [fontname="Helvetica", fontsize=11, shape=box, style="filled,rounded", color="#3367d6", fillcolor="#e8f0fe"];',
        '  edge [fontname="Helvetica", fontsize=9, arrowsize=0.7];',
    ]
    for s in contract.services:
        out.append(f'  {q(s)} [label={q(s + chr(10) + "changed")}, color="#b06000", fillcolor="#fef7e0", penwidth=1.6];')
    seen: set[str] = set()
    for c in sorted(callers, key=lambda c: (c.depth, c.caller)):
        if c.service not in contract.services or c.edge in seen:
            continue
        seen.add(c.edge)
        hop = f"{c.depth} hop" + ("" if c.depth == 1 else "s") + (f" via {c.via}" if c.via else "")
        if c.caller not in contract.services:
            out.append(f"  {q(c.caller)} [label={q(c.caller + chr(10) + hop)}];")
        if c.edge in checks:
            label, style = "checked: " + ", ".join(checks[c.edge]), 'color="#137333", fontcolor="#137333", penwidth=1.6'
        elif c.edge in waived:
            label, style = "waived: " + waived[c.edge], 'color="#5f6368", fontcolor="#5f6368", style=dashed'
        else:
            label, style = "not covered", 'color="#c5221f", fontcolor="#c5221f", penwidth=1.6'
        out.append(f"  {q(c.caller)} -> {q(c.service)} [label={q(wrap(label))}, {style}];")
    out.append("}")
    return "\n".join(out) + "\n"
