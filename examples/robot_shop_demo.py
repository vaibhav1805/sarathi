"""Cross-service demo on robot-shop (instana/robot-shop), using crossdep's database.

    python examples/robot_shop_demo.py                  # offline: scripted model, no cost
    python examples/robot_shop_demo.py --real           # real Claude Code; needs model access
    python examples/robot_shop_demo.py --real --contract-only   # real model writes the contract, no code changes

    # The same run in two steps, so a person can read the contract before any code changes:
    python examples/robot_shop_demo.py --real --contract-only --out step1
    python examples/robot_shop_demo.py --real --contract step1/contract.json --out step2

    # Start from a vague ticket instead of the one-line request: Sarathi reads it, finds the
    # code, docs, history and services it touches, and turns what it leaves open into assumptions.
    python examples/robot_shop_demo.py --issue examples/issues/robot-shop-pay-to-checkout.json

--out writes contract.json, contract.txt, discovery.txt (with --issue), impact.dot (callers and what covers them),
crossdep.dot (crossdep's own graph around the changed services), plan.dot (Sarathi's
plan graph), result.json and change.diff (the commit, or what a failed run left in the tree).

Needs git, network (to fetch robot-shop at a pinned commit, unless --robot-shop
points at a checkout) and the crossdep binary on PATH or via --crossdep.

The request is a one-line API rename in the payment service. Seen from the
payment directory alone it is trivial: rename the route, done. crossdep knows
that the web frontend calls that route through its nginx gateway, and that the
load generator calls the gateway too. Sarathi turns that into contract checks,
so the work is not done until the callers still work.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from sarathi import impact
from sarathi.backends import ClaudeBackend, FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.impact import CrossdepGraph
from sarathi.store import Store
from sarathi.ticket import read as read_ticket

ROBOT_SHOP = "https://github.com/instana/robot-shop.git"
PINNED = "55292e2199f2fb00a165b1f7d3045fe7f8922038"
PROMPT = "Rename the payment service's /pay/<id> endpoint to /checkout/<id> to match our API naming"

ROUTE_RENAMED = {
    "id": "route-renamed",
    "description": "payment serves POST /checkout/<id> and no longer /pay/<id>",
    "kind": "command",
    "run": "grep -q \"@app.route('/checkout/<id>', methods=\\['POST'\\])\" payment/payment.py"
    ' && ! grep -q "route(\'/pay/" payment/payment.py',
    "blocking": True,
}
PAYMENT_PARSES = {
    "id": "payment-parses",
    "description": "payment.py is still valid Python",
    "kind": "command",
    "run": "python -c \"import ast; ast.parse(open('payment/payment.py').read())\"",
    "blocking": True,
}

# What a model looking only at the payment directory writes.
NARROW = {
    "goal": "The payment service's pay endpoint is /checkout/<id>",
    "services": ["payment"],
    "criteria": [ROUTE_RENAMED, PAYMENT_PARSES],
    "waivers": [],
    "assumptions": ["Only the route path changes; request and response bodies stay the same"],
    "out_of_scope": ["Changing payment's behaviour"],
    "protected_paths": ["payment/payment.py::health", "payment/payment.py::metrics"],
}

# The same request once crossdep's callers are in view.
WIDE = {
    **NARROW,
    "criteria": [
        ROUTE_RENAMED,
        PAYMENT_PARSES,
        {
            "id": "web-calls-checkout",
            "description": "The web frontend's payment form posts to /api/payment/checkout/",
            "kind": "command",
            "run": 'grep -q "/api/payment/checkout/" web/static/js/controller.js'
            ' && ! grep -q "/api/payment/pay/" web/static/js/controller.js',
            "blocking": True,
            "protects": "web->payment",
        },
        {
            "id": "gateway-proxies-payment",
            "description": "web's nginx gateway still proxies /api/payment/ to the payment service",
            "kind": "file_contains",
            "path": "web/default.conf.template",
            "pattern": r"location /api/payment/ \{",
            "blocking": True,
            "protects": "web->payment",
        },
        {
            "id": "load-gen-calls-checkout",
            "description": "The load generator buys through /api/payment/checkout/",
            "kind": "command",
            "run": 'grep -q "/api/payment/checkout/" load-gen/robot-shop.py'
            ' && ! grep -q "/api/payment/pay/" load-gen/robot-shop.py',
            "blocking": True,
            "protects": "load-gen->payment",
        },
    ],
    "waivers": [
        {
            "edge": "load->payment",
            "reason": "load is the Kubernetes deployment of the load-gen image; load-gen-calls-checkout covers its code",
        }
    ],
}


def step_rename_route(repo: Path, _: int) -> None:
    """What a payment-only change looks like: rename the route and stop."""
    p = repo / "payment" / "payment.py"
    p.write_text(p.read_text().replace("@app.route('/pay/<id>'", "@app.route('/checkout/<id>'"))


def step_update_callers(repo: Path, _: int) -> None:
    for rel in ("web/static/js/controller.js", "load-gen/robot-shop.py"):
        p = repo / rel
        p.write_text(p.read_text().replace("/api/payment/pay/", "/api/payment/checkout/"))


def sh(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


def workspace(src: str | None) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="sarathi-robot-shop-"))
    repo = tmp / "robot-shop"
    if src:
        shutil.copytree(src, repo, ignore=shutil.ignore_patterns(".git"))
        sh("git", "init", "-q", "-b", "main", cwd=repo)
        sh("git", "add", "-A", cwd=repo)
        sh("git", "-c", "user.name=demo", "-c", "user.email=demo@example.invalid", "commit", "-qm", "robot-shop", cwd=repo)
    else:
        repo.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=repo)
        sh("git", "fetch", "-q", "--depth", "1", ROBOT_SHOP, PINNED, cwd=repo)
        sh("git", "checkout", "-q", "-B", "main", "FETCH_HEAD", cwd=repo)
    return repo


def write_outputs(d: Path, out, store: Store, graph: CrossdepGraph, repo: Path, crossdep: str, db: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    result = {
        "run_id": out.run_id,
        "status": out.status,
        "cost_usd": round(out.cost_usd, 4),
        "attempts": out.attempts,
        "warnings": out.warnings,
        "branch": out.delivery.branch if out.delivery else None,
        "commit": out.delivery.commit if out.delivery else None,
        "checks": [r.__dict__ for r in out.report.results] if out.report else [],
    }
    (d / "result.json").write_text(json.dumps(result, indent=2))
    (d / "plan.dot").write_text(store.to_dot(out.run_id))
    (d / "plan.txt").write_text(store.render(out.run_id) + "\n")
    if out.discovery is not None:
        (d / "discovery.txt").write_text(out.discovery.render() + "\n")
        (d / "discovery.json").write_text(json.dumps(out.discovery.to_dict(), indent=2))
    if out.contract is None:
        return
    c = out.contract
    (d / "contract.json").write_text(c.to_json())
    (d / "contract.txt").write_text(c.render() + "\n")
    callers = impact.callers_of(graph, repo, c.services, 2)
    (d / "impact.dot").write_text(impact.coverage_dot(c, callers))
    for s in c.services[:1]:
        (d / "crossdep.dot").write_text(sh(crossdep, "graph", "--format", "dot", "--service", s, "--db", str(db)))
    if out.delivery and out.delivery.commit:
        (d / "change.diff").write_text(sh("git", "show", "--stat", "--patch", out.delivery.commit, cwd=repo))
    elif out.attempts:
        # not delivered: keep what the worker left in the tree, so a failed run can still be read
        sh("git", "add", "--intent-to-add", "--", ".", ":!.sarathi", cwd=repo)  # show new files too
        (d / "change.diff").write_text(sh("git", "diff", "--stat", "--patch", "--", ".", ":!.sarathi", cwd=repo))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--real", action="store_true", help="use Claude Code instead of the scripted model")
    ap.add_argument("--contract-only", action="store_true", help="stop after the contract (with --real: cheap)")
    ap.add_argument("--budget", type=float, default=3.0)
    ap.add_argument("--model", default=None)
    ap.add_argument("--robot-shop", default=None, help="existing robot-shop checkout (else fetched at the pinned commit)")
    ap.add_argument("--crossdep", default=shutil.which("crossdep"), help="crossdep binary")
    ap.add_argument("--contract", default=None, help="use this contract JSON instead of deriving one")
    ap.add_argument("--out", default=None, help="write the contract, graphs and result to this directory")
    ap.add_argument("--issue", default=None, help="start from this ticket (issue JSON file, GitHub URL or Jira key)")
    args = ap.parse_args()
    ticket = read_ticket(args.issue) if args.issue else None
    if not args.crossdep:
        print("crossdep not found: go install github.com/vaibhav1805/crossdep/cmd/crossdep@latest", file=sys.stderr)
        return 2
    crossdep = str(Path(args.crossdep).resolve())
    os.environ["PATH"] = str(Path(crossdep).parent) + os.pathsep + os.environ.get("PATH", "")

    repo = workspace(args.robot_shop)
    db = repo.parent / "crossdep.db"
    sh(crossdep, "scan", str(repo), "--db", str(db))
    graph = CrossdepGraph(crossdep, str(db), repo)
    print(f"robot-shop at {repo} ({PINNED[:12]}), crossdep db {db}")
    print("payment's callers per crossdep:", ", ".join(f"{n} ({d} hop)" for n, d, _ in graph.dependents("payment", 2)))
    print()

    if args.real:
        backend = ClaudeBackend(model=args.model)
    else:
        backend = FakeBackend(
            contract=NARROW, revisions=[WIDE], steps=[step_rename_route, step_update_callers], cost_per_call=0.02
        )
    store = Store(repo.parent / "sarathi.db")  # outside the repo, so repo-wide checks never search it
    cfg = RunConfig(budget_usd=args.budget, crossdep_db=str(db), deliver=not args.contract_only)
    approve = (lambda c: False) if args.contract_only else None
    given = json.loads(Path(args.contract).read_text()) if args.contract else None
    cmd = Commander(backend, store, cfg, approve=approve, echo=print, graph=graph)
    out = cmd.run("" if ticket else PROMPT, repo, contract=given, ticket=ticket)
    if out.discovery is not None:
        print("\n--- what Sarathi found for the ticket ---")
        print(out.discovery.render())
    sys.stdout.flush()
    if args.out:
        write_outputs(Path(args.out), out, store, graph, repo, crossdep, db)

    print("\n--- plan graph ---")
    print(store.render(out.run_id))
    for w in out.warnings:
        print("warning:", w)

    stops = [e for e in store.events(out.run_id) if e["kind"] == "stop-check"]
    if stops and "sent back" in stops[0]["message"]:
        print("\nFirst attempt:", stops[0]["message"])
        print("A payment-only contract (route-renamed, payment-parses) passes that attempt, and it breaks checkout.")

    ok = out.status == "done" or (args.contract_only and out.status == "cancelled" and out.contract is not None)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
