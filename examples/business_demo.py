"""A business-style request and a question, offline (scripted model, no cost).

    python examples/business_demo.py             # both runs
    python examples/business_demo.py --loop full # every stage, to compare with what the planner picked

The request names no file, function or route: "Let returning customers get 10% off their cart".
The loop planner reads that and picks research (turn the ask into requirements and the points it
leaves open), design (how this repo should do it: money in integer cents, where the rule goes), the
discovery agent, and a scope reviewer at both gates. Research leaves points open, so the contract
must state assumptions about them; one that states none is sent back once. The floor (contract, independent
verifier, security review, cost cap) stays as for any code change.

The second run asks a question. The planner keeps only discovery and research, and the run ends
with an answer and no change to the repo.

The shop is a tiny Python package written into a temporary folder; nothing is fetched.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.council import Council, FakeCouncil
from sarathi.store import Store

REQUEST = "Let returning customers get 10% off their cart"
QUESTION = "Which code decides what a customer pays for their cart?"

FILES = {
    "shop/__init__.py": "",
    "shop/orders.py": '''"""Past orders per customer."""

ORDERS = {"ana": ["o-1001", "o-1002"], "ben": []}


def orders_for(customer_id: str) -> list[str]:
    return list(ORDERS.get(customer_id, []))
''',
    "shop/cart.py": '''"""Cart totals. Money is always in integer cents."""


def cart_total(customer_id: str, items: list[tuple[int, int]]) -> int:
    """items: (unit price in cents, quantity)."""
    return sum(price * qty for price, qty in items)
''',
    "tests/__init__.py": "",
    "tests/test_cart.py": """import unittest

from shop.cart import cart_total


class CartTest(unittest.TestCase):
    def test_total(self):
        self.assertEqual(cart_total("ben", [(1000, 2), (250, 1)]), 2250)


if __name__ == "__main__":
    unittest.main()
""",
}

PY = sys.executable


def total_is(customer: str, items: str, cents: int) -> str:
    return f"{PY} -c \"from shop.cart import cart_total; assert cart_total('{customer}', {items}) == {cents}\""


CONTRACT = {
    "goal": "Customers with at least one past order pay 10% less for their cart; everyone else pays full price",
    "services": [],
    "criteria": [
        {
            "id": "tests-pass",
            "description": "The shop's tests pass",
            "kind": "command",
            "run": f"{PY} -m unittest discover -s tests -t . -q",
            "blocking": True,
        },
        {
            "id": "returning-pays-90",
            "description": "ana (two past orders) pays 1800 cents for 2 x 1000",
            "kind": "command",
            "run": total_is("ana", "[(1000, 2)]", 1800),
            "blocking": True,
        },
        {
            "id": "new-pays-full",
            "description": "ben (no past orders) pays 2000 cents for 2 x 1000",
            "kind": "command",
            "run": total_is("ben", "[(1000, 2)]", 2000),
            "blocking": True,
        },
        {
            "id": "rounds-in-customers-favour",
            "description": "10% of 999 cents rounds so the customer pays 899 (the discount rounds up to whole cents)",
            "kind": "command",
            "run": total_is("ana", "[(999, 1)]", 899),
            "blocking": True,
        },
        {
            "id": "discount-tested",
            "description": "a test covers the returning-customer discount",
            "kind": "file_contains",
            "path": "tests/test_cart.py",
            "pattern": r"def test_returning_customer",
            "blocking": True,
        },
    ],
    "waivers": [],
    "assumptions": [],
    "out_of_scope": ["Showing the discount in any UI", "Coupons"],
    "protected_paths": ["shop/orders.py"],
}
# Research leaves two points open. The first contract states no assumptions, so Sarathi sends it back.
WITH_ASSUMPTIONS = {
    **CONTRACT,
    "assumptions": [
        "A returning customer is anyone with at least one order in shop.orders",
        "The discount does not stack with coupons; this shop has no coupons yet",
    ],
}

RESEARCH = {
    "summary": "Customers who have bought before pay 10% less for their whole cart. First-time customers pay full price.",
    "requirements": [
        "Only customers with a past order get the discount",
        "The discount is 10% of the cart total",
        "A customer never pays more than before",
    ],
    "open_questions": [
        "Who counts as returning: one past order, or more?",
        "Does the discount stack with coupons?",
    ],
    "answer": "",
    "evidence": ["shop/cart.py:4", "shop/orders.py:3"],
}
DESIGN = {
    "approach": "Apply the discount inside cart_total after summing, using shop.orders.orders_for to decide who is"
    " returning. Keep integer cents throughout.",
    "files": ["shop/cart.py", "tests/test_cart.py"],
    "conventions": ["money is integer cents, never floats (shop/cart.py docstring)", "unittest tests under tests/"],
    "alternatives": [
        {"option": "a pricing module with a rule engine", "why_not": "one rule does not need a framework yet"},
        {"option": "store the discount on the customer", "why_not": "it would go stale when a customer orders"},
    ],
    "risks": ["float rounding on odd cent amounts"],
    "decision": {
        "question": "How should 10% of an odd cent amount round?",
        "chosen": "round the discount up to whole cents",
        "why": "the customer never pays more than 90%",
    },
}
ANSWER = {
    "summary": "",
    "requirements": [],
    "open_questions": [],
    "answer": "shop.cart.cart_total decides the price: it sums unit price times quantity in integer cents."
    " Nothing else changes the total today; shop.orders only lists past orders and is not used for pricing.",
    "evidence": ["shop/cart.py:4", "shop/orders.py:6"],
}

SCOPE_OK = {"verdict": "approve", "reason": "The checks prove the rule and nothing more.", "findings": [], "add_checks": []}
SECURITY_OK = {
    "verdict": "approve",
    "reason": "Pure arithmetic over values the caller already passes; no new input, storage or logging.",
    "findings": [],
    "add_checks": [],
}


def write_discount(repo: Path, _turn: int) -> None:
    (repo / "shop/cart.py").write_text(
        '''"""Cart totals. Money is always in integer cents."""

from shop.orders import orders_for

RETURNING_DISCOUNT_PERCENT = 10


def cart_total(customer_id: str, items: list[tuple[int, int]]) -> int:
    """items: (unit price in cents, quantity). Returning customers pay 10% less."""
    total = sum(price * qty for price, qty in items)
    if orders_for(customer_id):
        discount = -(-total * RETURNING_DISCOUNT_PERCENT // 100)  # round up, in the customer's favour
        total -= discount
    return total
'''
    )
    test = repo / "tests/test_cart.py"
    test.write_text(
        test.read_text().replace(
            '\n\nif __name__ == "__main__":',
            """
    def test_returning_customer_pays_10_percent_less(self):
        self.assertEqual(cart_total("ana", [(1000, 2)]), 1800)
        self.assertEqual(cart_total("ana", [(999, 1)]), 899)


if __name__ == "__main__":""",
        )
    )


def shop(root: Path) -> Path:
    repo = root / "shop"
    for rel, text in FILES.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "shop"]):
        subprocess.run(["git", "-c", "user.name=demo", "-c", "user.email=demo@example.invalid", *args], cwd=repo, check=True)
    return repo


def run(prompt: str, research: dict, loop: str, root: Path, steps) -> int:
    repo = shop(root / ("question" if research is ANSWER else "request"))
    explore_items = [
        {
            "source": "local:git",
            "via": "git log --oneline -- shop",
            "ref": "shop history",
            "summary": "pricing has never had a discount; cart_total is the only place a total is computed",
            "why": "the discount goes where the total is computed",
        }
    ]
    # The fake discovery agent runs one read-only git command; a real run asks a model to choose.
    own = "mcp__sarathi_discovery__"
    backend = FakeBackend(
        contract=CONTRACT,
        revisions=[WITH_ASSUMPTIONS],
        steps=steps,
        cost_per_call=0.02,
        stage_answers={"research": [research], "design": [DESIGN]},
        explore_items=explore_items,
        explore_calls=[(own + "run_command", {"tool": "git", "args": ["log", "--oneline", "--", "shop"]})],
    )
    council = Council(FakeCouncil({"plan:scope": [SCOPE_OK], "change:security": [SECURITY_OK]}, cost_per_call=0.02))
    store = Store(root / f"sarathi-{repo.parent.name}.db")
    cfg = RunConfig(budget_usd=2.0, loop=loop, deliver=True, mcp=False, workspace=False)  # local tools only
    out = Commander(backend, store, cfg, approve=None, echo=print, council=council).run(prompt, repo)
    print("\n--- plan graph ---")
    print(store.render(out.run_id))
    for w in out.warnings:
        print("warning:", w)
    if out.answer:
        print("\nAnswer:\n" + out.answer)
        print("Repo unchanged:", subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True,
                                                text=True).stdout.strip() == "")  # fmt: skip
    if out.contract is not None and out.contract.assumptions:
        print("\nAssumptions the contract states for what the request left open:")
        for a in out.contract.assumptions:
            print("  - " + a)
    if out.effects:
        print("\nWhich stages changed the outcome:")
        for e in out.effects:
            print("  " + e.line())
    return 0 if out.status in ("done", "answered") else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--loop", choices=["auto", "rules", "full"], default="auto")
    args = ap.parse_args()
    root = Path(tempfile.mkdtemp(prefix="sarathi-business-"))
    print(f"=== 1. A business request: {REQUEST!r}\n")
    rc = run(REQUEST, RESEARCH, args.loop, root, [write_discount])
    print(f"\n\n=== 2. A question: {QUESTION!r}\n")
    rc |= run(QUESTION, ANSWER, args.loop, root, [])
    return rc


if __name__ == "__main__":
    sys.exit(main())
