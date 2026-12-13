"""Stage prompts, read from Sarathi's Claude Code plugin (issue #42).

The text every stage sends to the model lives in the plugin, as skills (``plugin/skills/<name>/SKILL.md``)
and agents (``plugin/agents/<name>.md``), so the same words drive Sarathi's harness and a person working in
Claude Code with the plugin installed. The harness reads each file itself and passes the body as the
system prompt of its own capped call. It does not ask the model to pick a skill: what a stage is told, which
tools it gets and what it may spend stay decided by the harness, not by the model.

A wheel carries the plugin as ``sarathi/plugin``; a source checkout reads ``plugin/`` at the repo root.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

SKILLS, AGENTS = "skills", "agents"


class PromptError(RuntimeError):
    pass


@dataclass(frozen=True)
class Prompt:
    name: str
    body: str
    meta: dict[str, str] = field(default_factory=dict)
    path: Path | None = None

    @property
    def tools(self) -> list[str]:
        """The agent's `tools:` front matter as a list (what Claude Code gives the subagent)."""
        return [t.strip() for t in self.meta.get("tools", "").split(",") if t.strip()]

    def section(self, heading: str) -> str:
        """The text under a markdown heading (any level), up to the next heading of the same or a higher level."""
        lines = self.body.split("\n")
        for i, line in enumerate(lines):
            level = len(line) - len(line.lstrip("#"))
            if level and line[level:].strip() == heading:
                out = []
                for nxt in lines[i + 1 :]:
                    n = len(nxt) - len(nxt.lstrip("#"))
                    if n and n <= level:
                        break
                    out.append(nxt)
                return "\n".join(out).strip("\n")
        raise PromptError(f"{self.path or self.name}: no section {heading!r}")

    def before(self, heading_prefix: str) -> str:
        """The body up to the first line that starts with ``heading_prefix`` (the whole body if none does)."""
        head, sep, _ = self.body.partition("\n\n" + heading_prefix)
        return head if sep else self.body


def plugin_root() -> Path:
    """Where the plugin is: inside the installed package, or at the root of a source checkout."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "plugin", here.parent.parent / "plugin"):
        if (candidate / ".claude-plugin" / "plugin.json").is_file():
            return candidate
    raise PromptError("Sarathi's plugin folder is missing; reinstall sarathi-agent")


def parse(text: str, path: Path | None = None) -> tuple[dict[str, str], str]:
    """Split simple YAML front matter (one ``key: value`` per line) from the body.

    The body keeps its exact text, minus the blank line after the front matter and the file's final newline."""
    if not text.startswith("---\n"):
        return {}, text.rstrip("\n")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise PromptError(f"{path}: front matter is not closed")
    meta: dict[str, str] = {}
    for line in text[4:end].split("\n"):
        if line.strip():
            key, sep, value = line.partition(":")
            if not sep:
                raise PromptError(f"{path}: bad front matter line {line!r}")
            meta[key.strip()] = value.strip()
    body = text[end + 5 :]
    if body.startswith("\n"):
        body = body[1:]
    return meta, body.rstrip("\n")


@cache
def _load(kind: str, name: str, file: str = "") -> Prompt:
    root = plugin_root()
    path = root / kind / name / (file or "SKILL.md") if kind == SKILLS else root / kind / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise PromptError(f"missing prompt file {path}") from exc
    meta, body = parse(text, path)
    if not body.strip():
        raise PromptError(f"{path} is empty")
    return Prompt(name=meta.get("name", name), body=body, meta=meta, path=path)


def skill(name: str) -> Prompt:
    return _load(SKILLS, name)


def skill_file(name: str, file: str) -> str:
    """A supporting file next to a skill's SKILL.md (no front matter)."""
    return _load(SKILLS, name, file).body


def agent(name: str) -> Prompt:
    return _load(AGENTS, name)


def fill(text: str, **values: object) -> str:
    """Put values into ``{name}`` placeholders. Not str.format: prompt text may hold other braces."""
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text
