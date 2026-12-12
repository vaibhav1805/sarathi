"""The goal contract: what "done" means for one run, in checkable form.

The contract is a set of Pydantic models. The same models give the JSON schema handed to the model
(``CONTRACT_SCHEMA``) and validate what comes back, so the two cannot drift apart. When an answer does
not validate, ``ContractError`` carries every problem, one per line with its place in the contract, so
the commander can send it back to the model on the retry.
"""

from __future__ import annotations

import json
import re
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

CHECK_KINDS = ("command", "file_exists", "file_contains", "review")
# Added by Sarathi itself, never by the model.
AUTO_KINDS = ("function_unchanged", "impact_scope")
EDGE_RE = re.compile(r"^[\w.-]+->[\w.-]+$")
_EDGE_LEAD = re.compile(r"^\s*([\w.-]+)\s*->\s*([\w.-]+)(.*)$", re.S)


def split_edge(text: str) -> tuple[str, str]:
    """'web->payment (docker-compose.yaml:153)' -> ('web->payment', '(docker-compose.yaml:153)').

    Models sometimes put evidence after the edge. Keep the edge; hand back the rest.
    Text that does not start with an edge is returned unchanged, for validation to reject.
    """
    m = _EDGE_LEAD.match(text or "")
    if not m:
        return text, ""
    return f"{m.group(1)}->{m.group(2)}", m.group(3).strip()


class ContractError(ValueError):
    """Raised when a contract is malformed."""


def _known(info: ValidationInfo) -> set[str] | None:
    ctx = info.context or {}
    known = ctx.get("known_services")
    return set(known) if known else None


def _check_edge(edge: str, where: str, known: set[str] | None) -> None:
    if not EDGE_RE.match(edge):
        raise ValueError(f"{where} must look like 'caller->service', got {edge!r}")
    if known is not None:
        unknown = [s for s in edge.split("->") if s not in known]
        if unknown:
            names = ", ".join(sorted(known))
            raise ValueError(f"{where} {edge!r} names {', '.join(unknown)}, not in the dependency graph; use one of: {names}")


def _merge_evidence(data: Any, key: str) -> Any:
    """Move anything written after the edge in ``data[key]`` into ``data['evidence']``."""
    if not isinstance(data, dict) or not isinstance(data.get(key), str):
        return data
    edge, rest = split_edge(data[key])
    if not rest:
        return {**data, key: edge}
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1].strip()
    evidence = "; ".join(x for x in (data.get("evidence"), rest) if x)
    return {**data, key: edge, "evidence": evidence}


def _inside_repo(path: str) -> bool:
    return not (path.startswith("/") or ".." in path.split("/"))


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)
    # fields the model must always send; the schema marks them required even when Python has a default
    _required: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):  # type: ignore[override]
        schema = handler(core_schema)
        target = handler.resolve_ref_schema(schema)
        if cls._required:
            target["required"] = list(cls._required)
        return schema


class Criterion(_Model):
    """One thing that must hold for the work to count as done."""

    _required = ("id", "description", "kind", "blocking")

    id: str = Field(description="Short slug, e.g. tests-pass.")
    description: str = ""
    kind: str = Field(json_schema_extra={"enum": list(CHECK_KINDS)})
    blocking: bool = Field(True, description="If false the result is reported but never blocks done.")
    run: str | None = Field(None, description="kind=command: shell command run from the repo root.")
    expect_exit: int = Field(0, description="kind=command: expected exit code, default 0.")
    path: str | None = Field(None, description="kind=file_exists/file_contains: repo-relative path.")
    pattern: str | None = Field(None, description="kind=file_contains: regular expression.")
    question: str | None = Field(None, description="kind=review: a yes/no question for a fresh reviewer.")
    protects: str | None = Field(
        None,
        description="'caller->service' when this check proves a caller of a changed service still works."
        " Only the edge; file:line evidence goes in `evidence`.",
        json_schema_extra={"pattern": EDGE_RE.pattern},
    )
    evidence: str | None = Field(None, description="Optional: where the caller uses the service (file:line, ...).")
    expect: SkipJsonSchema[str | None] = None  # function_unchanged: fingerprint taken before work
    # Paths hidden from this check only, set by contract refinement (never by the first contract).
    ignore: SkipJsonSchema[list[str] | None] = None

    @model_validator(mode="before")
    @classmethod
    def _evidence_out_of_edge(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("expect_exit") is None and "expect_exit" in data:
            data = {**data, "expect_exit": 0}
        return _merge_evidence(data, "protects")

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("criterion id is empty")
        return v

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in CHECK_KINDS + AUTO_KINDS:
            raise ValueError(f"unknown kind {v!r}; use one of {', '.join(CHECK_KINDS)}")
        return v

    @model_validator(mode="after")
    def _fields_for_kind(self, info: ValidationInfo) -> Criterion:
        k, cid = self.kind, self.id
        if k == "command" and not (self.run and self.run.strip()):
            raise ValueError(f"criterion {cid}: kind=command needs 'run', a shell command")
        if k in ("file_exists", "file_contains") and not self.path:
            raise ValueError(f"criterion {cid}: kind={k} needs 'path'")
        if k == "file_contains" and not self.pattern:
            raise ValueError(f"criterion {cid}: kind=file_contains needs 'pattern'")
        if k == "file_contains" and self.pattern:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"criterion {cid}: pattern is not a valid regex ({exc})") from exc
        if k == "review" and not self.question:
            raise ValueError(f"criterion {cid}: kind=review needs 'question'")
        if k == "function_unchanged" and not (self.path and self.pattern and self.expect):
            raise ValueError(f"criterion {cid}: kind=function_unchanged needs path, pattern and expect")
        if self.path and not _inside_repo(self.path):
            raise ValueError(f"criterion {cid}: path must stay inside the repo")
        for rel in self.ignore or []:
            if not rel.strip() or not _inside_repo(rel) or rel.strip() in (".", "./"):
                raise ValueError(f"criterion {cid}: ignored path {rel!r} must be a file or folder inside the repo")
        if self.ignore and k != "command":
            raise ValueError(f"criterion {cid}: only kind=command checks can ignore paths")
        if self.protects:
            _check_edge(self.protects, f"criterion {cid}: protects", _known(info))
        return self

    @property
    def deterministic(self) -> bool:
        return self.kind != "review"

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


class Waiver(_Model):
    """A caller deliberately left unchecked, with the reason."""

    _required = ("edge", "reason")

    edge: str = Field(
        description="Only 'caller->service'; file:line evidence goes in `evidence`.",
        json_schema_extra={"pattern": EDGE_RE.pattern},
    )
    reason: str = Field(description="Why this caller cannot be affected.")
    evidence: str | None = Field(None, description="Optional: what shows it (file:line, ...).")

    @model_validator(mode="before")
    @classmethod
    def _evidence_out_of_edge(cls, data: Any) -> Any:
        return _merge_evidence(data, "edge")

    @model_validator(mode="after")
    def _edge(self, info: ValidationInfo) -> Waiver:
        _check_edge(self.edge, "waiver edge", _known(info))
        if not self.reason.strip():
            raise ValueError(f"waiver for {self.edge} needs a reason")
        return self


class GoalContract(_Model):
    """What "done" means for one run."""

    _required = ("goal", "services", "criteria", "waivers", "assumptions", "out_of_scope", "protected_paths")

    goal: str = Field(description="One sentence: the outcome the user wants.")
    criteria: list[Criterion] = Field(json_schema_extra={"minItems": 1})
    services: list[str] = Field(
        default_factory=list,
        description="Services (crossdep names) whose behaviour or API this change alters. Empty if none.",
    )
    waivers: list[Waiver] = Field(
        default_factory=list, description="Callers you deliberately do not check, each with the reason."
    )
    assumptions: list[str] = Field(default_factory=list)
    out_of_scope: list[str] = Field(default_factory=list)
    protected_paths: list[str] = Field(
        default_factory=list,
        description=(
            "Repo-relative paths or globs the worker must not edit (e.g. existing tests it could weaken), "
            "or one function/test as path::name (pytest node ids, Class::method, Go TestX, a JS it() title)."
        ),
    )
    prompt: SkipJsonSchema[str] = ""

    @model_validator(mode="after")
    def _whole(self, info: ValidationInfo) -> GoalContract:
        if not self.goal.strip():
            raise ValueError("goal is empty")
        if not self.criteria:
            raise ValueError("a contract needs at least one criterion")
        seen: set[str] = set()
        for c in self.criteria:
            if c.id in seen:
                raise ValueError(f"duplicate criterion id {c.id!r}")
            seen.add(c.id)
        if not any(c.blocking and c.deterministic for c in self.criteria):
            # Done must be decided by something that can be re-run, never by a model's opinion alone.
            raise ValueError("at least one blocking criterion must be deterministic (not kind=review)")
        for p in self.protected_paths:
            if not _inside_repo(p):
                raise ValueError(f"protected path {p!r} must stay inside the repo")
        known = _known(info)
        if known is not None:
            unknown = [s for s in self.services if s not in known]
            if unknown:
                raise ValueError(
                    f"services {', '.join(unknown)} are not in the dependency graph; use these names: {', '.join(sorted(known))}"
                )
        return self

    @classmethod
    def from_dict(cls, data: dict[str, Any], prompt: str = "", known_services: Any = None) -> GoalContract:
        """Validate a contract. With ``known_services``, every service and caller must be one of them."""
        if not isinstance(data, dict):
            raise ContractError("malformed contract: expected a JSON object")
        if prompt:
            data = {**data, "prompt": prompt}
        try:
            return cls.model_validate(data, context={"known_services": known_services})
        except ValidationError as exc:
            raise ContractError("malformed contract:\n" + explain(exc, data)) from None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)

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
            if c.ignore:
                how += " (run without: " + ", ".join(c.ignore) + ")"
            lines.append(f"- [{c.id}]{tag}{guard} {c.description} -- checked by: {how}")
        if self.waivers:
            lines += ["", "Callers not checked, on purpose:"]
            lines += [f"- {w.edge}: {w.reason}" + (f" ({w.evidence})" if w.evidence else "") for w in self.waivers]
        if self.assumptions:
            lines += ["", "Assumptions:"] + [f"- {a}" for a in self.assumptions]
        if self.out_of_scope:
            lines += ["", "Out of scope:"] + [f"- {a}" for a in self.out_of_scope]
        if self.protected_paths:
            lines += ["", "Do not edit:"] + [f"- {p}" for p in self.protected_paths]
        return "\n".join(lines)


def explain(exc: ValidationError, data: Any = None) -> str:
    """Pydantic's errors as lines a model can act on: where, which check, what is wrong."""
    lines = []
    for err in exc.errors(include_url=False):
        loc = err.get("loc", ())
        where = ""
        for part in loc:
            where += f"[{part}]" if isinstance(part, int) else (f".{part}" if where else str(part))
        # name the criterion or waiver by its id/edge, not only its index
        if len(loc) >= 2 and isinstance(loc[1], int) and isinstance(data, dict):
            items = data.get(loc[0])
            if isinstance(items, list) and loc[1] < len(items) and isinstance(items[loc[1]], dict):
                name = items[loc[1]].get("id") or items[loc[1]].get("edge")
                if name:
                    where += f" ({name})"
        msg = str(err.get("msg", "")).removeprefix("Value error, ")
        lines.append(f"- {where or 'contract'}: {msg}")
    return "\n".join(lines)


def _clean_schema(node: Any, defs: dict[str, Any]) -> Any:
    """Inline $refs, drop titles and defaults, and turn Optional[X] into plain X.

    The schema the model sees stays flat: every object closed, no nullable unions.
    """
    if isinstance(node, list):
        return [_clean_schema(n, defs) for n in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        target = defs[node["$ref"].rsplit("/", 1)[-1]]
        return _clean_schema({**target, **{k: v for k, v in node.items() if k != "$ref"}}, defs)
    out = {k: _clean_schema(v, defs) for k, v in node.items() if k not in ("title", "$defs")}
    if "anyOf" in out:
        branches = [b for b in out["anyOf"] if b != {"type": "null"}]
        if len(branches) == 1:
            out.pop("anyOf")
            out = {**branches[0], **out}
    out.pop("default", None)  # defaults are Python's business; the model sends what `required` asks for
    return out


def _contract_schema() -> dict[str, Any]:
    raw = GoalContract.model_json_schema(mode="validation")
    return _clean_schema(raw, raw.get("$defs", {}))


# JSON schema handed to the model when it derives a contract, generated from the models above.
CONTRACT_SCHEMA: dict[str, Any] = _contract_schema()
