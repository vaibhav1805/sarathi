"""The goal contract: what "done" means for one run, in checkable form."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

CHECK_KINDS = ("command", "file_exists", "file_contains", "review")

# JSON schema handed to the model when it derives a contract. Kept flat and
# strict so a model's answer either validates or is rejected, never guessed at.
CONTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["goal", "criteria", "assumptions", "out_of_scope", "protected_paths"],
    "properties": {
        "goal": {"type": "string", "description": "One sentence: the outcome the user wants."},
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
                },
            },
        },
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "out_of_scope": {"type": "array", "items": {"type": "string"}},
        "protected_paths": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Repo-relative paths or globs the worker must not edit (e.g. existing tests it could weaken).",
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

    def validate(self) -> None:
        if not self.id or not self.id.strip():
            raise ContractError("criterion id is empty")
        if self.kind not in CHECK_KINDS:
            raise ContractError(f"criterion {self.id}: unknown kind {self.kind!r}")
        if self.kind == "command" and not (self.run and self.run.strip()):
            raise ContractError(f"criterion {self.id}: kind=command needs 'run'")
        if self.kind in ("file_exists", "file_contains") and not self.path:
            raise ContractError(f"criterion {self.id}: kind={self.kind} needs 'path'")
        if self.kind == "file_contains" and not self.pattern:
            raise ContractError(f"criterion {self.id}: kind=file_contains needs 'pattern'")
        if self.kind == "review" and not self.question:
            raise ContractError(f"criterion {self.id}: kind=review needs 'question'")
        if self.path and (self.path.startswith("/") or ".." in self.path.split("/")):
            raise ContractError(f"criterion {self.id}: path must stay inside the repo")

    @property
    def deterministic(self) -> bool:
        return self.kind != "review"


@dataclass
class GoalContract:
    goal: str
    criteria: list[Criterion]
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
                )
                for c in data["criteria"]
            ]
            contract = cls(
                goal=str(data["goal"]),
                criteria=criteria,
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
        lines = [f"Goal: {self.goal}", "", "Done means:"]
        for c in self.criteria:
            tag = "" if c.blocking else " (advisory)"
            how = {
                "command": f"`{c.run}` exits {c.expect_exit}",
                "file_exists": f"{c.path} exists",
                "file_contains": f"{c.path} matches /{c.pattern}/",
                "review": f"reviewer answers yes: {c.question}",
            }[c.kind]
            lines.append(f"- [{c.id}]{tag} {c.description} -- checked by: {how}")
        if self.assumptions:
            lines += ["", "Assumptions:"] + [f"- {a}" for a in self.assumptions]
        if self.out_of_scope:
            lines += ["", "Out of scope:"] + [f"- {a}" for a in self.out_of_scope]
        if self.protected_paths:
            lines += ["", "Do not edit:"] + [f"- {p}" for p in self.protected_paths]
        return "\n".join(lines)
