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
