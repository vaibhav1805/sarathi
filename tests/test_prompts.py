"""The stage prompts live in Sarathi's Claude Code plugin (issue #42). These tests pin their text."""

import hashlib
import json

import pytest

from sarathi import backends, council, explore, prompts, relevance, stages


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# sha256 of each prompt as it stood in the Python source before the move. A change to a prompt file
# changes what the harness sends to the model: update the hash on purpose, in the same commit.
PINNED = {
    "LOOP_SYSTEM": "aa992fdc503428377abefa3692de8c9f787141735e6bf7aff0bccdcce9292c93",
    "EXPLORE_SYSTEM": "0f0225696351dbeb5724e67821f0028026907737b77d4c699f3131e569d0ccb6",
    "RESEARCH_SYSTEM": "e2323622a66c5e0a66d2914ea80dcdaf94d4d758f696a2c15c39bdee7b913043",
    "PRIOR_ART_ASK": "b2f7739e78387df916b9379f72a8164c0b1cd9148566d1aa9a1fcc6cf8a07985",
    "DESIGN_SYSTEM": "ed9761a001f70ddac3916d53579dad6379ead3ab978628af830622ba32fe8cb6",
    "DERIVE_SYSTEM": "b246732e19c65531ccfc6c81cbaf08130cee02e5bff9a1eb8a1be4605eac787a",
    "WORKER_SYSTEM_APPEND": "1026cef00b7dca66e2a3f3e33eb36bc0d22cacae0100f9d639d3a8a8ca7c5c10",
    "REFINE_SYSTEM": "b6de1c3fbe11a07588917d10efe081a9c4b409b8980a6de0a907e24dd10ac65d",
    "REVIEW_SYSTEM": "8688a15a1eda4366e8af38c9935f63098080cfd1d7f9fd4b0d5737a9f7811d30",
    "RELEVANCE_SYSTEM": "b0b89450b8cb16fbb119953bc6d7f22ef4f2ff7eabc7a71d8be4ee604149998e",
    "SEAT_SYSTEM": "86df943f66c134e07e8f1f88decb40e1d1bae414ad457e955481181a09e611a8",
    "LENSES": "fc5f5fce0490c881d7e1152c753d92eef1274165dad55bf5ccb85fe59b9cf621",
}

LOADED = {
    "LOOP_SYSTEM": stages.LOOP_SYSTEM,
    "EXPLORE_SYSTEM": explore.EXPLORE_SYSTEM,
    "RESEARCH_SYSTEM": stages.RESEARCH_SYSTEM,
    "PRIOR_ART_ASK": stages.PRIOR_ART_ASK,
    "DESIGN_SYSTEM": stages.DESIGN_SYSTEM,
    "DERIVE_SYSTEM": backends.DERIVE_SYSTEM,
    "WORKER_SYSTEM_APPEND": backends.WORKER_SYSTEM_APPEND,
    "REFINE_SYSTEM": backends.REFINE_SYSTEM,
    "REVIEW_SYSTEM": backends.REVIEW_SYSTEM,
    "RELEVANCE_SYSTEM": relevance.RELEVANCE_SYSTEM,
    "SEAT_SYSTEM": council.SEAT_SYSTEM,
    "LENSES": json.dumps({k: [v.name, v.title, v.plan, v.change] for k, v in council.LENSES.items()}, sort_keys=True),
}


@pytest.mark.parametrize("name", sorted(PINNED))
def test_prompt_text_did_not_change_in_the_move(name):
    assert _h(LOADED[name]) == PINNED[name]


def test_every_seat_shares_the_same_instructions():
    heads = {lens: p.before("## Your lens") for lens, p in council.SEAT_PROMPTS.items()}
    assert set(heads.values()) == {council.SEAT_SYSTEM}


def test_placeholders_are_filled_and_other_braces_left_alone():
    text = prompts.fill(explore.EXPLORE_SYSTEM, max_items=7)
    assert "at most 7 items" in text and "{max_items}" not in text
    assert "{question}" in relevance.RELEVANCE_SYSTEM
    assert prompts.fill("a {x} {y}", x=1) == "a 1 {y}"


def test_front_matter_is_split_from_an_exact_body():
    meta, body = prompts.parse("---\nname: a\ntools: Read, Grep\n---\n\nline one\n\n  line two\n")
    assert meta == {"name": "a", "tools": "Read, Grep"}
    assert body == "line one\n\n  line two"
    assert prompts.Prompt("a", body, meta).tools == ["Read", "Grep"]


def test_reviewer_agents_are_read_only_for_claude_code_too():
    for name in ("check-reviewer", "check-refiner", *council.SEAT_AGENTS.values()):
        tools = set(prompts.agent(name).tools)
        assert tools and tools <= {"Read", "Grep", "Glob"}, name


def test_plugin_is_found_from_a_source_checkout():
    root = prompts.plugin_root()
    assert (root / ".claude-plugin" / "plugin.json").is_file()
    assert (root / "skills" / "goal-contract" / "SKILL.md").is_file()


def test_missing_prompt_says_which_file(tmp_path, monkeypatch):
    with pytest.raises(prompts.PromptError, match="nope"):
        prompts.agent("nope")
