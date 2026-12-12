"""The goal contract: what "done" means for one run, in checkable form."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

CHECK_KINDS = ("command", "file_exists", "file_contains", "review")
# Added by Sarathi itself, never by the model.
AUTO_KINDS = ("function_unchanged", "impact_scope")
EDGE_RE = re.compile(r"^[\w.-]+->[\w.-]+$")
_EDGE_LEAD = re.compile(r"^\s*([\w.-]+)\s*->\s*([\w.-]+)(.*)$", re.S)


def split_edge(text: str) -> tuple[str, str]:
    """'web->payment (docker-compose.yaml:153)' -> ('web->payment', '(docker-compose.yaml:153)').

    Models sometimes put evidence after the edge. Keep the edge; hand back the rest.
    Text that does not start with an edge is returned unchanged, for validate() to reject.
    """
    m = _EDGE_LEAD.match(text or "")
    if not m:
        return text, ""
    return f"{m.group(1)}->{m.group(2)}", m.group(3).strip()


# JSON schema handed to the model when it derives a contract. Kept flat and
# strict so a model's answer either validates or is rejected, never guessed at.
CONTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["goal", "services", "criteria", "waivers", "assumptions", "out_of_scope", "protected_paths"],
    "properties": {
        "goal": {"type": "string", "description": "One sentence: the outcome the user wants."},
        "services": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Services (crossdep names) whose behaviour or API this change alters. Empty if none.",
        },
        "criteria": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "description", "kind", "blocking"],
                "properties": {
                    "id": {"type": "string", "description": "Short slug, e.g. tests-pass."},
                    "description": {"type": "string"},
                    "kind": {"type": "string", "enum": list(CHECK_KINDS)},
                    "run": {"type": "string", "description": "kind=command: shell command run from the repo root."},
                    "expect_exit": {"type": "integer", "description": "kind=command: expected exit code, default 0."},
                    "path": {"type": "string", "description": "kind=file_exists/file_contains: repo-relative path."},
                    "pattern": {"type": "string", "description": "kind=file_contains: regular expression."},
                    "question": {"type": "string", "description": "kind=review: a yes/no question for a fresh reviewer."},
                    "blocking": {"type": "boolean", "description": "If false the result is reported but never blocks done."},
                    "protects": {
                        "type": "string",
                        "pattern": EDGE_RE.pattern,
                        "description": "'caller->service' when this check proves a caller of a changed service still works."
                        " Only the edge, nothing after it.",
                    },
                },
            },
        },
        "waivers": {
            "type": "array",
            "description": "Callers you deliberately do not check, each with the reason.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["edge", "reason"],
                "properties": {
                    "edge": {
                        "type": "string",
                        "pattern": EDGE_RE.pattern,
                        "description": "Only 'caller->service'; put evidence in the reason.",
                    },
                    "reason": {"type": "string"},
                },
            },
        },
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "out_of_scope": {"type": "array", "items": {"type": "string"}},
        "protected_paths": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Repo-relative paths or globs the worker must not edit (e.g. existing tests it could weaken), "
                "or one function/test as path::name (pytest node ids, Class::method, Go TestX, a JS it() title)."
            ),
        },
    },
}


class ContractError(ValueError):
    """Raised when a contract is malformed."""


@dataclass
class Criterion:
    id: str
    description: str
    kind: str
    blocking: bool = True
    run: str | None = None
    expect_exit: int = 0
    path: str | None = None
    pattern: str | None = None
    question: str | None = None
    protects: str | None = None
    expect: str | None = None  # function_unchanged: fingerprint taken before work

    def validate(self) -> None:
        if not self.id or not self.id.strip():
            raise ContractError("criterion id is empty")
        if self.kind not in CHECK_KINDS + AUTO_KINDS:
            raise ContractError(f"criterion {self.id}: unknown kind {self.kind!r}")
        if self.kind == "command" and not (self.run and self.run.strip()):
            raise ContractError(f"criterion {self.id}: kind=command needs 'run'")
        if self.kind in ("file_exists", "file_contains") and not self.path:
            raise ContractError(f"criterion {self.id}: kind={self.kind} needs 'path'")
        if self.kind == "file_contains" and not self.pattern:
            raise ContractError(f"criterion {self.id}: kind=file_contains needs 'pattern'")
        if self.kind == "review" and not self.question:
            raise ContractError(f"criterion {self.id}: kind=review needs 'question'")
        if self.kind == "function_unchanged" and not (self.path and self.pattern and self.expect):
            raise ContractError(f"criterion {self.id}: kind=function_unchanged needs path, pattern and expect")
        if self.protects and not EDGE_RE.match(self.protects):
            raise ContractError(f"criterion {self.id}: protects must look like 'caller->service', got {self.protects!r}")
        if self.path and (self.path.startswith("/") or ".." in self.path.split("/")):
            raise ContractError(f"criterion {self.id}: path must stay inside the repo")

    @property
    def deterministic(self) -> bool:
        return self.kind != "review"


@dataclass
class Waiver:
    edge: str
    reason: str


def _waiver(w: dict[str, Any]) -> Waiver:
    edge, rest = split_edge(str(w["edge"]))
    reason = str(w.get("reason", ""))
    return Waiver(edge, f"{reason} {rest}".strip() if rest else reason)


@dataclass
class GoalContract:
    goal: str
    criteria: list[Criterion]
    services: list[str] = field(default_factory=list)
    waivers: list[Waiver] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    out_of_scope: list[str] = field(default_factory=list)
    protected_paths: list[str] = field(default_factory=list)
    prompt: str = ""

    def validate(self) -> None:
        if not self.goal.strip():
            raise ContractError("goal is empty")
        if not self.criteria:
            raise ContractError("a contract needs at least one criterion")
        seen: set[str] = set()
        for c in self.criteria:
            c.validate()
            if c.id in seen:
                raise ContractError(f"duplicate criterion id {c.id!r}")
            seen.add(c.id)
        if not any(c.blocking and c.deterministic for c in self.criteria):
            # Done must be decided by something that can be re-run, never by
            # a model's opinion alone.
            raise ContractError("at least one blocking criterion must be deterministic (not kind=review)")
        for w in self.waivers:
            if not EDGE_RE.match(w.edge):
                raise ContractError(f"waiver edge must look like 'caller->service', got {w.edge!r}")
            if not w.reason.strip():
                raise ContractError(f"waiver for {w.edge} needs a reason")
        for p in self.protected_paths:
            if p.startswith("/") or ".." in p.split("/"):
                raise ContractError(f"protected path {p!r} must stay inside the repo")

    @classmethod
    def from_dict(cls, data: dict[str, Any], prompt: str = "") -> GoalContract:
        try:
            criteria = [
                Criterion(
                    id=str(c["id"]),
                    description=str(c.get("description", "")),
                    kind=str(c["kind"]),
                    blocking=bool(c.get("blocking", True)),
                    run=c.get("run"),
                    expect_exit=int(c.get("expect_exit", 0) or 0),
                    path=c.get("path"),
                    pattern=c.get("pattern"),
                    question=c.get("question"),
                    protects=split_edge(c["protects"])[0] if c.get("protects") else None,
                    expect=c.get("expect"),
                )
                for c in data["criteria"]
            ]
            contract = cls(
                goal=str(data["goal"]),
                criteria=criteria,
                services=[str(a) for a in data.get("services", [])],
                waivers=[_waiver(w) for w in data.get("waivers", [])],
                assumptions=[str(a) for a in data.get("assumptions", [])],
                out_of_scope=[str(a) for a in data.get("out_of_scope", [])],
                protected_paths=[str(a) for a in data.get("protected_paths", [])],
                prompt=prompt or str(data.get("prompt", "")),
            )
        except (KeyError, TypeError) as exc:
            raise ContractError(f"malformed contract: {exc}") from exc
        contract.validate()
        return contract

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["criteria"] = [{k: v for k, v in asdict(c).items() if v is not None} for c in self.criteria]
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    def render(self) -> str:
        """Human-readable contract, also used as the worker's brief."""
        lines = [f"Goal: {self.goal}"]
        if self.services:
            lines.append("Services changed: " + ", ".join(self.services))
        lines += ["", "Done means:"]
        for c in self.criteria:
            tag = "" if c.blocking else " (advisory)"
            how = {
                "command": f"`{c.run}` exits {c.expect_exit}",
                "file_exists": f"{c.path} exists",
                "file_contains": f"{c.path} matches /{c.pattern}/",
                "review": f"reviewer answers yes: {c.question}",
                "function_unchanged": f"{c.path}::{c.pattern} is unchanged",
                "impact_scope": "every changed service with callers is covered by this contract",
            }[c.kind]
            guard = f" [protects {c.protects}]" if c.protects else ""
            lines.append(f"- [{c.id}]{tag}{guard} {c.description} -- checked by: {how}")
        if self.waivers:
            lines += ["", "Callers not checked, on purpose:"] + [f"- {w.edge}: {w.reason}" for w in self.waivers]
        if self.assumptions:
            lines += ["", "Assumptions:"] + [f"- {a}" for a in self.assumptions]
        if self.out_of_scope:
            lines += ["", "Out of scope:"] + [f"- {a}" for a in self.out_of_scope]
        if self.protected_paths:
            lines += ["", "Do not edit:"] + [f"- {p}" for p in self.protected_paths]
        return "\n".join(lines)
