import json

import pytest
from demo import FAKE_CONTRACT

from sarathi.contract import CONTRACT_SCHEMA, ContractError, GoalContract


def test_round_trip():
    c = GoalContract.from_dict(FAKE_CONTRACT, prompt="p")
    again = GoalContract.from_dict(json.loads(c.to_json()))
    assert again.goal == c.goal and len(again.criteria) == 5 and again.prompt == "p"
    assert "Done means:" in c.render() and "(advisory)" in c.render()


def _base(**over):
    d = {"goal": "g", "criteria": [{"id": "t", "description": "d", "kind": "command", "run": "true", "blocking": True}]}
    d.update(over)
    return d


@pytest.mark.parametrize(
    "crit,msg",
    [
        ({"id": "x", "kind": "nope", "blocking": True}, "unknown kind"),
        ({"id": "x", "kind": "command", "blocking": True}, "needs 'run'"),
        ({"id": "x", "kind": "file_contains", "path": "a", "blocking": True}, "needs 'pattern'"),
        ({"id": "x", "kind": "file_exists", "path": "../etc/passwd", "blocking": True}, "inside the repo"),
        ({"id": "x", "kind": "file_exists", "path": "/etc/passwd", "blocking": True}, "inside the repo"),
        ({"id": "x", "kind": "review", "blocking": True}, "needs 'question'"),
    ],
)
def test_bad_criteria(crit, msg):
    with pytest.raises(ContractError, match=msg):
        GoalContract.from_dict(_base(criteria=[crit]))


def test_review_alone_cannot_decide_done():
    with pytest.raises(ContractError, match="deterministic"):
        GoalContract.from_dict(_base(criteria=[{"id": "r", "kind": "review", "question": "ok?", "blocking": True}]))


def test_duplicate_ids_and_empty():
    crit = _base()["criteria"][0]
    with pytest.raises(ContractError, match="duplicate"):
        GoalContract.from_dict(_base(criteria=[crit, crit]))
    with pytest.raises(ContractError, match="at least one"):
        GoalContract.from_dict(_base(criteria=[]))
    with pytest.raises(ContractError, match="malformed"):
        GoalContract.from_dict({"criteria": []})


def test_protected_path_must_be_relative():
    with pytest.raises(ContractError, match="protected"):
        GoalContract.from_dict(_base(protected_paths=["/etc"]))


def test_schema_is_strict():
    assert CONTRACT_SCHEMA["additionalProperties"] is False
    assert set(CONTRACT_SCHEMA["required"]) >= {"goal", "criteria", "protected_paths"}


def test_evidence_after_an_edge_is_moved_out_of_it():
    from sarathi.contract import GoalContract, split_edge

    assert split_edge("web->payment (compose.yaml:153)") == ("web->payment", "(compose.yaml:153)")
    assert split_edge(" load -> payment ") == ("load->payment", "")
    assert split_edge("payment") == ("payment", "")
    c = GoalContract.from_dict(
        {
            "goal": "g",
            "services": ["payment"],
            "criteria": [
                {"id": "t", "kind": "command", "run": "true", "protects": "web->payment (web/app.js:3)"},
            ],
            "waivers": [{"edge": "web->payment (docker-compose.yaml:153, web/entrypoint.sh:42)", "reason": "proxy only"}],
        }
    )
    assert c.criteria[0].protects == "web->payment"
    assert c.waivers[0].edge == "web->payment"
    assert c.waivers[0].reason == "proxy only"
    assert c.waivers[0].evidence == "docker-compose.yaml:153, web/entrypoint.sh:42"
    assert c.criteria[0].evidence == "web/app.js:3"


def test_schema_comes_from_the_models():
    crit = CONTRACT_SCHEMA["properties"]["criteria"]["items"]
    assert "$defs" not in json.dumps(CONTRACT_SCHEMA) and "$ref" not in json.dumps(CONTRACT_SCHEMA)
    assert crit["additionalProperties"] is False
    assert crit["properties"]["kind"]["enum"] == ["command", "file_exists", "file_contains", "review"]
    assert crit["properties"]["protects"]["pattern"] and "evidence" in crit["properties"]
    assert "expect" not in crit["properties"] and "prompt" not in CONTRACT_SCHEMA["properties"]  # Sarathi's own fields
    assert crit["properties"]["run"] == {"type": "string", "description": crit["properties"]["run"]["description"]}
    waiver = CONTRACT_SCHEMA["properties"]["waivers"]["items"]
    assert waiver["required"] == ["edge", "reason"] and "evidence" in waiver["properties"]


def test_every_problem_is_reported_with_its_place():
    bad = {
        "goal": "g",
        "criteria": [
            {"id": "ok", "kind": "command", "run": "true"},
            {"id": "no-run", "kind": "command"},
            {"id": "bad-kind", "kind": "shell", "run": "true"},
        ],
        "waivers": [{"edge": "web", "reason": "x"}],
        "surprise": 1,
    }
    with pytest.raises(ContractError) as err:
        GoalContract.from_dict(bad)
    msg = str(err.value)
    assert "criteria[1] (no-run)" in msg and "needs 'run'" in msg
    assert "criteria[2].kind (bad-kind)" in msg and "unknown kind" in msg
    assert "waivers[0] (web)" in msg and "caller->service" in msg
    assert "surprise" in msg


def test_known_services_bound_callers_and_services():
    data = {
        "goal": "g",
        "services": ["payment"],
        "criteria": [{"id": "t", "kind": "command", "run": "true", "protects": "web->payment"}],
    }
    assert GoalContract.from_dict(data, known_services={"web", "payment"}).criteria[0].protects == "web->payment"
    with pytest.raises(ContractError, match="webb"):
        typo = {**data, "criteria": [{**data["criteria"][0], "protects": "webb->payment"}]}
        GoalContract.from_dict(typo, known_services={"web", "payment"})
    with pytest.raises(ContractError, match="not in the dependency graph"):
        GoalContract.from_dict({**data, "services": ["billing"]}, known_services={"web", "payment"})
