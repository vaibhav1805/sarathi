"""Review council: independent reviewers at two gates of a run.

    plan gate    after the contract is derived and checked against callers,
                 before the person approves it and before any code changes
    change gate  after every deterministic check passes, before delivery

Each seat is a fresh, read-only model session with one lens (see ``LENSES``).
It never wrote the contract or the code. A seat can do three things:

- approve;
- add checks. The council can only make the contract stricter: an added check
  is validated, linted and policy-checked like any other, and a seat can never
  change or remove an existing one. An added kind=review check is always
  advisory, so a model's opinion never decides done;
- object, with the findings that block. At the plan gate the contract goes back
  to be derived again, once, with the objections; if the seats still object the
  run stops as ``council_blocked`` before any code changes. At the change gate
  each objection becomes a failing line in the verification report, so the
  commander re-plans exactly as it does for a failing check (and stops as
  ``stuck`` if the same objection comes back).

The council never marks work done: deterministic checks still decide that. Its
size follows risk: one seat for a small local change, three when the change
touches services that have callers. Every seat's answer, cost and added checks
are recorded as a ``council`` node in the plan graph.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from . import checklint
from .contract import AUTO_KINDS, CHECK_KINDS, EDGE_RE, Criterion, GoalContract, explain, split_edge
from .policy import CommandPolicy, PolicyError
from .verifier import CheckResult, Report

PLAN, CHANGE = "plan", "change"
SIZES = ("auto", "off", "1", "2", "3")
MAX_ADDED_PER_SEAT = 3
DIFF_LIMIT = 12000


@dataclass(frozen=True)
class Lens:
    name: str
    title: str
    plan: str  # what the seat looks for in a contract
    change: str  # what the seat looks for in a finished change


LENSES: dict[str, Lens] = {
    "scope": Lens(
        "scope",
        "correctness and scope",
        plan=(
            "Do the checks, taken together, prove the request and only the request? Name anything the request needs"
            " that no check proves, any check that proves something else, and anything the contract asks for that"
            " the request did not."
        ),
        change=(
            "Does the change do what the request asks and nothing else? Look for edits nobody asked for (renamed"
            " functions, changed user-facing text, refactors, formatting churn, debug leftovers) and for parts of"
            " the request the change skips even though every check passes."
        ),
    ),
    "tests": Lens(
        "tests",
        "tests and safety",
        plan=(
            "Could a wrong change still pass these checks? Look for checks that only match text (a comment or a"
            " string somewhere else would satisfy them), checks that look at the wrong function or file, existing"
            " tests the worker could weaken that are not protected, and commands that are unsafe to run."
        ),
        change=(
            "Did the change weaken, skip or delete tests, game a check (for example by adding the text a grep looks"
            " for in a comment), or swallow errors so a failure goes unseen? Security problems belong to the security"
            " seat."
        ),
    ),
    "impact": Lens(
        "impact",
        "cross-service impact",
        plan=(
            "Who else depends on what this request changes? Start from the callers in the repo facts, then look for"
            " ones a dependency graph misses: deploy and gateway config, docs that show the API, client libraries,"
            " tests in other services. Name any that no check covers and no waiver explains."
        ),
        change=(
            "Does the change break anything outside the files it touched: callers, deploy or gateway config,"
            " documented APIs, shared message formats? Name the file and line."
        ),
    ),
    "security": Lens(
        "security",
        "security",
        plan=(
            "Does the contract miss a security property the request needs? For a new or changed endpoint: who may"
            " call it (authentication, authorization), input validation, size or rate limits. For data: secrets,"
            " personal data, what gets logged. Add a deterministic check where one can prove the property."
        ),
        change=(
            "Is the change unsafe? Injection (SQL, shell, template), missing authentication or authorization on a"
            " new or changed route, secrets or keys in code or config, sensitive data in logs, disabled TLS or"
            " certificate checks, unsafe deserialization, path traversal, weak crypto, risky new dependencies."
            " Give every finding a level. Object only for critical or high findings an attacker could use, with"
            " file:line; medium and low findings are notes that go into the pull request. Scanner output, when"
            " listed below, can be wrong: judge it."
        ),
    ),
}
ORDER = ("scope", "tests", "impact")  # the seats --council sizes from; security is added by the loop (stages.py)
BLOCKING_LEVELS = ("critical", "high")

SEAT_SYSTEM = """You sit on the review council of Sarathi, a commander of coding agents. You did not write the
goal contract and you did not write the code. You review through one lens only, named below; other seats
cover the rest, so stay inside yours.

Answer with:
- verdict=approve when you find nothing in your lens that blocks. Notes are fine.
- verdict=object only for a blocker: something that would make the result wrong, unsafe or out of scope,
  with the file and line (or the check id) that shows it. Style preferences are never blockers.
- add_checks: deterministic checks that would catch the problem you found (same JSON shape as a contract
  criterion; prefer kind=command with grep -F for literal code, or a small python -c script). Add a check
  instead of objecting when a check is enough. You can only add checks; you cannot change or remove any.
Every check runs from the repo root under bash on a clean machine with no network and no secrets.
Read the files you need with your tools. Do not modify any files."""

_CRITERION_PROPS = {
    "id": {"type": "string"},
    "description": {"type": "string"},
    "kind": {"type": "string", "enum": list(CHECK_KINDS)},
    "blocking": {"type": "boolean"},
    "run": {"type": "string"},
    "expect_exit": {"type": "integer"},
    "path": {"type": "string"},
    "pattern": {"type": "string"},
    "question": {"type": "string"},
    "protects": {
        "type": "string",
        "description": "Only when the check proves a caller of a changed service still works: the edge as"
        " caller->service, with names from the dependency graph. Leave it out otherwise.",
    },
    "evidence": {"type": "string"},
}

COUNCIL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "reason", "findings", "add_checks"],
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "object"]},
        "reason": {"type": "string", "description": "One or two sentences: why this verdict."},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "issue"],
                "properties": {
                    "severity": {"type": "string", "enum": ["blocker", "note"]},
                    "level": {
                        "type": "string",
                        "enum": ["critical", "high", "medium", "low"],
                        "description": "security seat only: how bad the finding is",
                    },
                    "issue": {"type": "string"},
                    "evidence": {"type": "string", "description": "file:line or check id"},
                },
            },
        },
        "add_checks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "description", "kind", "blocking"],
                "properties": _CRITERION_PROPS,
            },
        },
    },
}


class CouncilBackend(Protocol):
    def council_review(
        self, lens: Lens, stage: str, brief: str, repo: Path, budget_usd: float | None
    ) -> tuple[dict[str, Any], float]: ...


# --------------------------------------------------------------------------- answers


@dataclass
class Seat:
    """One reviewer's answer, after Sarathi has checked what it proposes."""

    lens: str
    stage: str
    verdict: str  # approve | object | error
    reason: str = ""
    findings: list[dict[str, str]] = field(default_factory=list)
    added: list[Criterion] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)  # proposed checks Sarathi refused, with the reason
    adjusted: list[str] = field(default_factory=list)  # proposed checks kept after Sarathi changed them, and how
    cost_usd: float = 0.0

    @property
    def objects(self) -> bool:
        return self.verdict == "object"

    def blockers(self) -> list[dict[str, str]]:
        found = [f for f in self.findings if f.get("severity") == "blocker"]
        return found or ([{"severity": "blocker", "issue": self.reason}] if self.objects else [])

    def objection(self) -> str:
        parts = []
        for f in self.blockers():
            ev = f" ({f['evidence']})" if f.get("evidence") else ""
            parts.append(f"{f.get('issue', '').strip()}{ev}")
        return "; ".join(p for p in parts if p) or self.reason

    def to_dict(self) -> dict[str, Any]:
        return {
            "lens": self.lens,
            "verdict": self.verdict,
            "reason": self.reason,
            "findings": self.findings,
            "added": [c.id for c in self.added],
            "rejected": self.rejected,
            **({"adjusted": self.adjusted} if self.adjusted else {}),
            "cost_usd": round(self.cost_usd, 6),
        }


@dataclass
class Verdict:
    stage: str
    seats: list[Seat] = field(default_factory=list)

    @property
    def objections(self) -> list[Seat]:
        return [s for s in self.seats if s.objects]

    @property
    def added(self) -> list[Criterion]:
        return [c for s in self.seats for c in s.added]

    @property
    def cost_usd(self) -> float:
        return sum(s.cost_usd for s in self.seats)

    def feedback(self) -> str:
        """The objections as text a model can act on: one line per seat."""
        return "\n".join(f"- {LENSES[s.lens].title} reviewer objects: {s.objection()}" for s in self.objections)

    def failures(self) -> list[CheckResult]:
        """Change-gate objections as failing report lines, so the commander re-plans on them."""
        return [
            CheckResult(f"council-{s.lens}", False, True, f"{LENSES[s.lens].title} reviewer objects: {s.objection()}")
            for s in self.objections
        ]

    def summary(self) -> str:
        lines = [f"council ({self.stage} gate, {len(self.seats)} seat{'s' if len(self.seats) != 1 else ''}):"]
        for s in self.seats:
            what = {"approve": "approves", "object": "objects", "error": "gave no answer"}.get(s.verdict, s.verdict)
            extra = f", adds {', '.join(c.id for c in s.added)}" if s.added else ""
            why = s.objection() if s.objects else s.reason
            lines.append(f"  {s.lens}: {what}{extra}. {why}".rstrip())
            lines += [f"    refused check: {r}" for r in s.rejected]
            lines += [f"    kept check: {a}" for a in s.adjusted]
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "seats": [s.to_dict() for s in self.seats],
            "objections": [s.lens for s in self.objections],
            "added": [c.to_dict() for c in self.added],
        }


# --------------------------------------------------------------------------- sizing


def seats_for(size: str | int, contract: GoalContract, changed_files: int = 0) -> list[str]:
    """Which lenses sit. ``auto`` scales with risk; a number picks that many, in ORDER."""
    size = str(size)
    if size in ("off", "0"):
        return []
    if size != "auto":
        return list(ORDER[: max(1, min(len(ORDER), int(size)))])
    crosses_services = bool(contract.services or contract.waivers or any(c.protects for c in contract.criteria))
    if crosses_services:
        return list(ORDER)
    if changed_files > 5 or contract.protected_paths or len(contract.criteria) >= 4:
        return list(ORDER[:2])
    return list(ORDER[:1])


# --------------------------------------------------------------------------- the council


class Council:
    def __init__(self, backend: CouncilBackend, size: str | int = "auto", policy: CommandPolicy | None = None) -> None:
        if str(size) not in SIZES:
            raise ValueError(f"council size must be one of {', '.join(SIZES)}")
        self.backend = backend
        self.size = str(size)
        self.policy = policy or CommandPolicy()

    def review(
        self,
        stage: str,
        contract: GoalContract,
        repo: Path,
        *,
        facts: str = "",
        change: str = "",
        report: Report | None = None,
        changed_files: int = 0,
        lenses: list[str] | None = None,
        budget_usd: float | None = None,
        known_services: set[str] | None = None,
    ) -> Verdict:
        names = lenses if lenses is not None else seats_for(self.size, contract, changed_files)
        verdict = Verdict(stage)
        ids = {c.id for c in contract.criteria}
        for i, name in enumerate(names):
            lens = LENSES[name]
            share = None if budget_usd is None else max(0.0, budget_usd - verdict.cost_usd) / (len(names) - i)
            brief = _brief(lens, stage, contract, facts, change, report)
            try:
                answer, cost = self.backend.council_review(lens, stage, brief, repo, share)
            except Exception as exc:  # a seat that cannot answer must not take the run down with it
                verdict.seats.append(Seat(name, stage, "error", f"no answer: {exc}"))
                continue
            seat = self._seat(name, stage, answer, cost, contract, ids, known_services)
            ids |= {c.id for c in seat.added}
            verdict.seats.append(seat)
        return verdict

    # -- checking what a seat proposes -------------------------------------------
    def _seat(
        self,
        name: str,
        stage: str,
        answer: dict[str, Any],
        cost: float,
        contract: GoalContract,
        ids: set[str],
        known: set[str] | None,
    ) -> Seat:
        if not isinstance(answer, dict) or answer.get("verdict") not in ("approve", "object"):
            reason = answer.get("reason", "no structured answer") if isinstance(answer, dict) else "no structured answer"
            return Seat(name, stage, "error", str(reason), cost_usd=cost)
        findings = [
            {k: str(f.get(k, "")) for k in ("severity", "level", "issue", "evidence") if f.get(k)}
            for f in answer.get("findings") or []
            if isinstance(f, dict)
        ]
        verdict = answer["verdict"]
        if name == "security":
            findings, verdict = _security_levels(findings, verdict)
        seat = Seat(name, stage, verdict, str(answer.get("reason", "")).strip(), findings, cost_usd=cost)
        taken = set(ids)
        for raw in (answer.get("add_checks") or [])[:MAX_ADDED_PER_SEAT]:
            crit, why = self._accept(name, raw, contract, taken, known)
            if crit is None:
                seat.rejected.append(why)
            else:
                taken.add(crit.id)
                seat.added.append(crit)
                if why:
                    seat.adjusted.append(why)
        return seat

    def _accept(
        self, lens: str, raw: Any, contract: GoalContract, ids: set[str], known: set[str] | None
    ) -> tuple[Criterion | None, str]:
        if not isinstance(raw, dict):
            return None, "not a check object"
        label = str(raw.get("id") or "check")
        if raw.get("kind") in AUTO_KINDS:
            return None, f"{label}: kind={raw['kind']} is added by Sarathi itself"
        data = {k: v for k, v in raw.items() if k not in ("ignore", "expect")}
        data["id"] = _unique(f"council-{lens}-" + _slug(label).removeprefix(f"council-{lens}-"), ids)
        if data.get("kind") == "review":
            data["blocking"] = False  # a model's opinion never decides done
        note = ""
        link = _bad_link(data.get("protects"), known)
        if link:  # a good check with a bad label: keep the check, move the label into its evidence
            data["evidence"] = "; ".join(x for x in (f"protects {data['protects']}", str(data.get("evidence") or "")) if x)
            data.pop("protects")
            note = f"{label}: kept without its `protects` link ({link}); that link is only for a caller->service edge"
        try:
            crit = Criterion.model_validate(data, context={"known_services": known})
        except ValidationError as exc:
            why = "; ".join(line.removeprefix("- ") for line in explain(exc).splitlines())
            return None, f"{label}: not a valid check ({why})"
        bad = checklint.lint(GoalContract.model_construct(goal=contract.goal, criteria=[crit]))
        if bad:
            return None, f"{label}: can never pass ({'; '.join(bad)})"
        if crit.kind == "command":
            try:
                self.policy.check(crit.run or "")
            except PolicyError as exc:
                return None, f"{label}: {exc}"
        if any(_same(crit, c) for c in contract.criteria):
            return None, f"{label}: the contract already has this check"
        return crit, note


def _bad_link(protects: Any, known: set[str] | None) -> str:
    """Why a proposed `protects` value is not a caller->service edge of the dependency graph ('' when it is)."""
    if protects is None or protects == "":
        return ""
    edge, _ = split_edge(str(protects)) if isinstance(protects, str) else ("", "")
    if not edge or not EDGE_RE.match(edge):
        return f"{str(protects)[:60]!r} is not caller->service"
    if known is not None:
        unknown = [s for s in edge.split("->") if s not in known]
        if unknown:
            return f"{', '.join(unknown)} not in the dependency graph"
    return ""


def _security_levels(findings: list[dict[str, str]], verdict: str) -> tuple[list[dict[str, str]], str]:
    """The security seat blocks only on critical or high findings; medium and low are notes for the PR.

    A finding with no level keeps what the seat said (blocker or note)."""
    out = []
    for f in findings:
        level = f.get("level", "")
        if level:
            f = {**f, "severity": "blocker" if level in BLOCKING_LEVELS else "note"}
        out.append(f)
    if verdict == "object" and out and not any(f.get("severity") == "blocker" for f in out):
        verdict = "approve"  # objected over medium or low findings only: recorded, not blocking
    return out, verdict


def security_notes(verdict: Verdict | None) -> list[dict[str, str]]:
    """Non-blocking security findings, for the pull request description."""
    if verdict is None:
        return []
    return [f for s in verdict.seats if s.lens == "security" for f in s.findings if f.get("severity") != "blocker"]


def merge(contract: GoalContract, added: list[Criterion]) -> GoalContract:
    """The contract with the council's checks appended. Nothing existing changes."""
    if not added:
        return contract
    ids = {c.id for c in contract.criteria}
    extra = []
    for c in added:
        if c.id in ids or any(_same(c, x) for x in contract.criteria):
            continue
        ids.add(c.id)
        extra.append(c)
    if not extra:
        return contract
    data = contract.model_dump(exclude_none=True)
    data["criteria"] = [c.model_dump(exclude_none=True) for c in [*contract.criteria, *extra]]
    return GoalContract.model_validate(data)


def reviewed_by_council(contract: dict[str, Any] | None) -> bool:
    """A contract that already carries council checks came out of a plan gate (for example `sarathi contract`)."""
    return bool(contract) and any(str(c.get("id", "")).startswith("council-") for c in contract.get("criteria", []))


def changed_files(repo: Path, added: set[str]) -> int:
    try:
        res = subprocess.run(["git", "diff", "--name-only", "HEAD"], cwd=repo, capture_output=True, text=True, timeout=60)
        tracked = {f for f in res.stdout.splitlines() if f} if res.returncode == 0 else set()
    except (OSError, subprocess.TimeoutExpired):
        tracked = set()
    return len(tracked | set(added))


# --------------------------------------------------------------------------- backends


class ClaudeCouncil:
    """Seats as read-only Claude Code sessions. ``SARATHI_COUNCIL_MODEL`` picks a cheaper model for reviewers."""

    def __init__(self, backend: Any, model: str | None = None, max_turns: int = 15) -> None:
        import os

        self.backend = backend
        self.model = model or os.environ.get("SARATHI_COUNCIL_MODEL") or getattr(backend, "model", None)
        self.max_turns = max_turns

    def council_review(
        self, lens: Lens, stage: str, brief: str, repo: Path, budget_usd: float | None
    ) -> tuple[dict[str, Any], float]:
        from claude_agent_sdk import ClaudeAgentOptions

        from .backends import _read_guard

        opts = ClaudeAgentOptions(
            cwd=str(repo),
            model=self.model,
            cli_path=getattr(self.backend, "cli_path", None),
            system_prompt=SEAT_SYSTEM,
            allowed_tools=["Read", "Grep", "Glob"],
            disallowed_tools=["Write", "Edit", "MultiEdit", "Bash", "NotebookEdit", "WebFetch", "WebSearch"],
            setting_sources=["project"],
            max_turns=self.max_turns,
            max_budget_usd=budget_usd,
            output_format={"type": "json_schema", "schema": COUNCIL_SCHEMA},
            hooks=_read_guard(),  # seats may not read files that look like secrets
        )
        res, cost, _ = self.backend._run(brief, opts)
        if not isinstance(res["structured"], dict):
            return {"verdict": "error", "reason": res["error"] or "no structured output"}, cost
        return dict(res["structured"]), cost


@dataclass
class FakeCouncil:
    """Scripted seats for tests and the offline demo.

    answers maps "stage:lens" (or "stage:*") to a list of answers, used in order;
    the last one repeats. A seat with no script approves.
    """

    answers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    cost_per_call: float = 0.01
    asked: list[dict[str, str]] = field(default_factory=list)

    def council_review(
        self, lens: Lens, stage: str, brief: str, repo: Path, budget_usd: float | None
    ) -> tuple[dict[str, Any], float]:
        key = f"{stage}:{lens.name}"
        n = sum(1 for a in self.asked if a["key"] == key)
        self.asked.append({"key": key, "brief": brief})
        script = self.answers.get(key) or self.answers.get(f"{stage}:*")
        if not script:
            return {"verdict": "approve", "reason": "nothing in this lens blocks", "findings": [], "add_checks": []}, (
                self.cost_per_call
            )
        return dict(script[min(n, len(script) - 1)]), self.cost_per_call


# --------------------------------------------------------------------------- text


def _brief(lens: Lens, stage: str, contract: GoalContract, facts: str, change: str, report: Report | None) -> str:
    when = (
        "the plan gate: the contract is written and no code has changed yet"
        if stage == PLAN
        else "the change gate: the worker finished and every check in the contract passes"
    )
    parts = [
        f"Your lens: {lens.title}.",
        f"This is {when}.",
        f"Look for: {lens.plan if stage == PLAN else lens.change}",
        "",
        f"Request: {contract.prompt or contract.goal}",
        "",
        "Goal contract:",
        contract.render(),
        "",
        "Check ids and kinds as JSON (do not repeat a check that is already here):",
        json.dumps([{"id": c.id, "kind": c.kind} for c in contract.criteria]),
    ]
    if facts:
        parts += ["", "Facts Sarathi gathered (callers from the dependency graph, the loop it chose, scanner output):", facts]
    if report is not None:
        parts += ["", "Verification run by Sarathi:", report.summary()]
    if change:
        cut = change[:DIFF_LIMIT] + ("\n[diff cut]" if len(change) > DIFF_LIMIT else "")
        parts += ["", "The change:", cut]
    return "\n".join(parts)


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-")[:48] or "check"


def _unique(base: str, ids: set[str]) -> str:
    n, out = 2, base
    while out in ids:
        out, n = f"{base}-{n}", n + 1
    return out


def _same(a: Criterion, b: Criterion) -> bool:
    key = ("kind", "run", "path", "pattern", "question", "expect_exit")
    return all(getattr(a, k) == getattr(b, k) for k in key)
