import pytest

from sarathi.checklint import lint, misplaced_anchors
from sarathi.contract import ContractError, GoalContract


def _contract(*criteria):
    return GoalContract.from_dict({"goal": "g", "criteria": [{"blocking": True, **c} for c in criteria]})


# the check the model wrote in the robot-shop run: \$ inside double quotes reaches grep as $
ROBOT_SHOP_WEB = (
    r"""grep -qE "url: '/api/payment/checkout/' \+ \$scope\.data\.uniqueid" web/static/js/controller.js"""
    r""" && ! grep -nE "/api/payment/pay" web/static/js/controller.js"""
    r""" && grep -q 'proxy_pass http://${PAYMENT_HOST}:8080/;' web/default.conf.template"""
)


def test_robot_shop_web_check_is_caught():
    problems = lint(_contract({"id": "web-caller-updated", "kind": "command", "run": ROBOT_SHOP_WEB}))
    assert len(problems) == 1
    assert problems[0].startswith("web-caller-updated:") and "grep -F" in problems[0]


@pytest.mark.parametrize(
    "run",
    [
        r"""grep -qF "url: '/api/x/' + \$scope.data.id" f.js""",  # fixed string: $ is literal
        r"""grep -q 'a$b' f""",  # basic regex: $ mid-pattern is literal
        r"""! grep -rnE "/api/payment/pay|route\('/pay/" --include='*.py' .""",
        r"""grep -E '^foo$' f && grep -E '(a$|^b)' f""",
        r"""grep -E '[$^]x' f""",
        r"""grep -P '(?m)^x' f""",
        "python3 -I -m py_compile a.py",
    ],
)
def test_checks_that_can_pass_are_left_alone(run):
    assert lint(_contract({"id": "c", "kind": "command", "run": run})) == []


@pytest.mark.parametrize(
    "run",
    [
        r"""grep -E 'a^b' f""",
        r"""egrep 'x$y' f""",
        r"""grep -q -e "foo\$bar" -E f""",
        r"""grep --extended-regexp --regexp='a$b' f""",
        r"""cd sub && grep -nE "a$b" f""",
    ],
)
def test_impossible_grep_is_caught(run):
    assert lint(_contract({"id": "c", "kind": "command", "run": run}))


def test_file_contains_pattern():
    assert lint(_contract({"id": "c", "kind": "file_contains", "path": "f", "pattern": r"x$y"}))
    with pytest.raises(ContractError, match="not a valid regex"):  # the contract itself refuses it
        _contract({"id": "c", "kind": "file_contains", "path": "f", "pattern": "("})
    assert lint(_contract({"id": "c", "kind": "file_contains", "path": "f", "pattern": r"^x\$y$"})) == []


def test_misplaced_anchors_skip_escapes_and_brackets():
    assert misplaced_anchors(r"a\$b") == []
    assert misplaced_anchors(r"[^$]b") == []
    assert misplaced_anchors(r"a$b")


# --------------------------------------------------------------------------- checks that can't run here (bug 2, Dec 13)

# the Dec 13 gitsplit smoke check pushed to a local bare remote; the check policy refuses every `git push`,
# so the check could never pass. It got through the contract step and the plan council, and failed only
# once the work was done (19 of 20 checks passing, $21 spent).
GITSPLIT_SMOKE = "tmp=$(mktemp -d) && git init -q --bare $tmp/remote.git && git push $tmp/remote.git HEAD:main && ./gitsplit sync"


def test_a_check_the_policy_will_refuse_is_caught_before_the_gate():
    [problem] = lint(_contract({"id": "smoke-team-remote", "kind": "command", "run": GITSPLIT_SMOKE}))
    assert problem.startswith("smoke-team-remote:") and "policy" in problem and "git" in problem


def test_a_derived_contract_with_a_refused_check_is_sent_back(sample_repo, tmp_path):
    """The derivation loop sends a refused check back to the model with the reason, before any reviewer sees it."""
    import copy

    from demo import FAKE_CONTRACT

    from sarathi.backends import FakeBackend
    from sarathi.commander import Commander, RunConfig
    from sarathi.store import Store

    bad = copy.deepcopy(FAKE_CONTRACT)
    bad["criteria"].append({"id": "smoke", "description": "push works", "kind": "command", "run": "git push origin main"})
    store = Store(tmp_path / "s.db")
    out = Commander(FakeBackend(bad, steps=[]), store, RunConfig(explore=False), approve=lambda c: False).run("x", sample_repo)
    assert out.status == "failed" and "policy" in out.warnings[-1]  # the fake answers the same twice: rejected
    sent_back = [e["message"] for e in store.events(out.run_id) if "contract sent back" in e["message"]]
    assert sent_back and "smoke" in sent_back[0] and "refused by policy" in sent_back[0]
