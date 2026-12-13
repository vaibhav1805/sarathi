"""Every agent against the Claude Code CLI's real tool-call shape, with no model and no CLI.

The scripted FakeBackend hands answers straight back, so it never meets how the Agent SDK
really delivers a json_schema answer (output_format): the agent calls the built-in
`StructuredOutput` tool, and PreToolUse hooks run on that call like on any other. A guard
that refuses every tool but its own therefore refuses the answer itself, and the agent ends
with "no structured output" on every real run while every scripted test passes.

`cli_like_query` stands in for `claude_agent_sdk.query`: it makes the tool calls a script
names, runs the options' PreToolUse hooks on each one the way the CLI does, and ends with the
ResultMessage the CLI sends: the answer when StructuredOutput got through, an error otherwise.
"""

from __future__ import annotations

import re
from typing import Any

import claude_agent_sdk
import pytest
from claude_agent_sdk import ResultMessage

from sarathi import council as council_mod
from sarathi import explore, mcpctx
from sarathi.backends import ClaudeBackend
from sarathi.context import gather

ANSWER = "StructuredOutput"


def cli_like_query(script: list[tuple[str, dict[str, Any]]], denied: list[str]):
    """A stand-in for claude_agent_sdk.query that runs the hooks as the CLI would."""

    async def query(*, prompt: str, options: Any):
        answer = None
        for name, tool_input in script:
            if _denied(options, name, tool_input):
                denied.append(name)
                continue
            if name == ANSWER:
                answer = tool_input
        if answer is None:  # the CLI retries the answer a few times, then gives up like this
            yield ResultMessage(
                subtype="error_max_structured_output_retries",
                duration_ms=1,
                duration_api_ms=1,
                is_error=True,
                num_turns=len(script),
                session_id="s",
                total_cost_usd=0.17,
                errors=["Failed to provide valid structured output"],
            )
            return
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=len(script),
            session_id="s",
            total_cost_usd=0.02,
            structured_output=answer,
        )

    return query


def _denied(options: Any, name: str, tool_input: dict[str, Any]) -> bool:
    for matcher in (options.hooks or {}).get("PreToolUse", []):
        if matcher.matcher is not None and not re.fullmatch(matcher.matcher, name):
            continue
        for hook in matcher.hooks:
            coro = hook({"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": tool_input}, "t1", {})
            out = _await(coro)
            decision = (out or {}).get("hookSpecificOutput", {}).get("permissionDecision")
            if decision == "deny":
                return True
    return False


def _await(coro):
    """Hooks are coroutines; the fake query is already inside anyio.run, so drive the coroutine by hand."""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("a hook awaited something; this stand-in only runs hooks that return at once")


@pytest.fixture
def run_cli(monkeypatch):
    denied: list[str] = []

    def use(script):
        monkeypatch.setattr(claude_agent_sdk, "query", cli_like_query(script, denied))
        return denied

    return use


# --------------------------------------------------------------------------- explore


def _box(tmp_path):
    src = explore.Sources(repo=tmp_path, roots=[tmp_path], servers=[mcpctx.Server("atlassian", "x", {"command": "a"})])
    return explore.Toolbox(src, [])


ITEM = {"source": "mcp:atlassian", "via": "jira_get_issue", "ref": "SHOP-9", "summary": "s", "why": "w"}


def test_explore_hands_in_its_findings_through_the_cli(tmp_path, run_cli):
    """The bug from the first real explore run: the guard refused StructuredOutput, so no answer came back."""
    box = _box(tmp_path)
    denied = run_cli(
        [
            (f"mcp__{explore.LOCAL_SERVER}__list_sources", {}),
            ("mcp__atlassian__jira_get_issue", {"issue_key": "SHOP-9"}),
            (ANSWER, {"items": [ITEM]}),
        ]
    )
    items, cost, err = ClaudeBackend(model="m").explore("ask", box, budget_usd=0.3)
    assert denied == [] and err == ""
    assert items == [ITEM] and cost == 0.02
    assert ANSWER not in [c["tool"] for c in box.calls]  # handing in the answer is not a lookup


def test_explore_guard_still_refuses_everything_else(tmp_path, run_cli):
    box = _box(tmp_path)
    denied = run_cli(
        [
            ("Bash", {"command": "cat ~/.aws/credentials"}),
            ("WebFetch", {"url": "https://example.com"}),
            ("mcp__atlassian__jira_create_issue", {"summary": "x"}),
            (ANSWER, {"items": []}),
        ]
    )
    items, _, err = ClaudeBackend(model="m").explore("ask", box)
    assert denied == ["Bash", "WebFetch", "mcp__atlassian__jira_create_issue"]
    assert items == [] and err == ""
    assert [c["allowed"] for c in box.calls] == [False, False, False]


def test_a_refused_answer_is_reported_as_an_error(tmp_path, run_cli, monkeypatch):
    """If the answer tool is ever refused again, explore says so instead of returning nothing quietly."""
    monkeypatch.setattr(explore, "ANSWER_TOOLS", frozenset())
    box = _box(tmp_path)
    run_cli([(ANSWER, {"items": [ITEM]})])
    items, cost, err = ClaudeBackend(model="m").explore("ask", box)
    assert items == [] and cost == 0.17 and "structured output" in err.lower()


# --------------------------------------------------------------------------- the other agents


def test_every_other_agent_gets_its_answer_through(tmp_path, run_cli):
    (tmp_path / "app.py").write_text("x = 1\n")
    ctx = gather(tmp_path)
    b = ClaudeBackend(model="m")

    run_cli([("Read", {"file_path": "app.py"}), (ANSWER, {"goal": "g", "criteria": []})])
    contract, _ = b.derive_contract("p", ctx)
    assert contract == {"goal": "g", "criteria": []}

    for stage in ("research", "design"):
        denied = run_cli([("Grep", {"pattern": "x"}), (ANSWER, {"summary": stage})])
        answer, _, err = b.stage_agent(stage, "ask", ctx, 0.5)
        assert answer == {"summary": stage} and err == "" and denied == []

    run_cli([(ANSWER, {"kind": "change", "stages": [], "skipped": [], "plan_seats": [], "change_seats": [], "note": ""})])
    plan, _ = b.plan_loop("ask")
    assert plan["kind"] == "change"

    seat = {"verdict": "approve", "reason": "ok", "findings": [], "add_checks": []}
    run_cli([("Read", {"file_path": "app.py"}), (ANSWER, seat)])
    answer, _ = council_mod.ClaudeCouncil(b).council_review(council_mod.LENSES["scope"], "plan", "brief", tmp_path, 0.5)
    assert answer == seat


def test_the_secret_guard_still_runs_for_the_read_only_agents(tmp_path, run_cli):
    (tmp_path / ".env").write_text("TOKEN=abc\n")
    ctx = gather(tmp_path)
    denied = run_cli([("Read", {"file_path": str(tmp_path / ".env")}), (ANSWER, {"summary": "s"})])
    answer, _, _ = ClaudeBackend(model="m").stage_agent("research", "ask", ctx, 0.5)
    assert denied == ["Read"] and answer == {"summary": "s"}


# --------------------------------------------------------------------------- plugin prompts and isolation (#42)


def _recording(monkeypatch, answer):
    seen: list[Any] = []

    async def query(*, prompt: str, options: Any):
        seen.append(options)
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
            total_cost_usd=0.01,
            structured_output=answer,
        )

    monkeypatch.setattr(claude_agent_sdk, "query", query)
    return seen


def test_reviewers_take_their_prompt_from_the_plugin_and_load_no_repo_settings(tmp_path, monkeypatch):
    from sarathi import prompts
    from sarathi.contract import Criterion, GoalContract

    contract = GoalContract.from_dict(
        {"goal": "g", "criteria": [{"id": "t", "description": "tests", "kind": "command", "run": "true"}]}
    )
    check = Criterion(id="a", description="d", kind="review", question="q")
    b = ClaudeBackend(model="m")

    seen = _recording(monkeypatch, {"verdict": True, "reason": "ok"})
    b.review("q", tmp_path, contract, budget_usd=0.4)
    b.refine_check(check, "failed", "diff", tmp_path, contract, budget_usd=0.3)
    council_mod.ClaudeCouncil(b).council_review(council_mod.LENSES["security"], "change", "brief", tmp_path, 0.2)
    review, refine, seat = seen
    assert review.system_prompt == prompts.agent("check-reviewer").body
    assert refine.system_prompt == prompts.agent("check-refiner").body
    assert seat.system_prompt == council_mod.SEAT_SYSTEM
    for o, agent, cap in ((review, "check-reviewer", 0.4), (refine, "check-refiner", 0.3), (seat, "security-reviewer", 0.2)):
        assert o.setting_sources == []  # the repo's .claude settings, hooks and CLAUDE.md don't reach a reviewer
        assert o.max_budget_usd == cap
        assert o.allowed_tools == prompts.agent(agent).tools  # Claude Code's subagent gets the same tools
        assert o.env["SARATHI_HARNESS"] == "1"


def test_every_harness_call_is_marked_for_the_mod(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("x = 1\n")
    ctx = gather(tmp_path)
    seen = _recording(monkeypatch, {"goal": "g", "criteria": []})
    b = ClaudeBackend(model="m")
    b.derive_contract("p", ctx)
    b.stage_agent("design", "ask", ctx, 0.5)
    b.plan_loop("ask")
    assert [o.env.get("SARATHI_HARNESS") for o in seen] == ["1", "1", "1"]
    assert seen[0].system_prompt.startswith("You are the commander of a coding agent.")
