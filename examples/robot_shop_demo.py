"""Cross-service demo on robot-shop (instana/robot-shop), using crossdep's database.

    python examples/robot_shop_demo.py                  # offline: scripted model, no cost
    python examples/robot_shop_demo.py --real           # real Claude Code; needs model access
    python examples/robot_shop_demo.py --real --contract-only   # real model writes the contract, no code changes
    python examples/robot_shop_demo.py --no-council     # offline, without the review council
    python examples/robot_shop_demo.py --real --council auto    # real run with the review council

    # The same run in two steps, so a person can read the contract before any code changes:
    python examples/robot_shop_demo.py --real --contract-only --out step1
    python examples/robot_shop_demo.py --real --contract step1/contract.json --out step2

    # Start from a vague ticket instead of the one-line request: Sarathi reads it, finds the
    # code, docs, history and services it touches, and turns what it leaves open into assumptions.
    python examples/robot_shop_demo.py --issue examples/issues/robot-shop-pay-to-checkout.json

--out writes contract.json, contract.txt, discovery.txt (with --issue), impact.dot (callers and what covers them),
crossdep.dot (crossdep's own graph around the changed services), plan.dot (Sarathi's
plan graph), result.json, scorecard.json (the run's scorecard) and change.diff (the commit, or what
a failed run left in the tree).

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

from sarathi import impact, scorecard
from sarathi.backends import ClaudeBackend, FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.council import ClaudeCouncil, Council, FakeCouncil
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
    "waivers": [],
}


def wide_for(caller_names: set[str]) -> dict:
    """WIDE, plus a waiver when crossdep lists the Kubernetes "load" deployment as its own caller.

    Some crossdep versions fold that deployment into load-gen; others list it separately. Its code is
    load-gen's, which load-gen-calls-checkout already covers."""
    if "load" not in caller_names:
        return WIDE
    waiver = {
        "edge": "load->payment",
        "reason": "load is the Kubernetes deployment of the load-gen image; load-gen-calls-checkout covers its code",
    }
    return {**WIDE, "waivers": [waiver]}


def step_rename_route(repo: Path, _: int) -> None:
    """What a payment-only change looks like: rename the route and stop."""
    p = repo / "payment" / "payment.py"
    p.write_text(p.read_text().replace("@app.route('/pay/<id>'", "@app.route('/checkout/<id>'"))


def step_update_callers(repo: Path, _: int) -> None:
    for rel in ("web/static/js/controller.js", "load-gen/robot-shop.py"):
        p = repo / rel
        p.write_text(p.read_text().replace("/api/payment/pay/", "/api/payment/checkout/"))


# --- review council (offline script) -----------------------------------------------------------
# What the reviewers say in the offline demo. The findings are true of robot-shop at PINNED; the real
# council (--real --council auto) reads the repo and writes its own.

# route-renamed matches the decorator text. It also passes if /checkout/<id> ends up on another
# function, or if the handler is cut down: nothing proves the order flow still sits behind the route.
HANDLER_CHECK = {
    "id": "checkout-route-on-order-handler",
    "description": "POST /checkout/<id> is served by the order handler (the function that calls queueOrder)",
    "kind": "command",
    "run": 'python -c "import ast, sys\n'
    "t = ast.parse(open('payment/payment.py').read())\n"
    "def route(d):\n"
    "    return isinstance(d, ast.Call) and getattr(d.func, 'attr', '') == 'route' and bool(d.args)"
    " and getattr(d.args[0], 'value', None) == '/checkout/<id>'"
    " and any(k.arg == 'methods' and 'POST' in ast.literal_eval(k.value) for k in d.keywords)\n"
    "fs = [f for f in ast.walk(t) if isinstance(f, ast.FunctionDef) and any(route(d) for d in f.decorator_list)]\n"
    "calls = {getattr(c.func, 'id', getattr(c.func, 'attr', '')) for f in fs for c in ast.walk(f) if isinstance(c, ast.Call)}\n"
    "sys.exit(0 if len(fs) == 1 and 'queueOrder' in calls else 1)\"",
    "blocking": True,
}
APPROVE = {"verdict": "approve", "findings": [], "add_checks": []}
COUNCIL_SCRIPT = {
    "plan:scope": [{**APPROVE, "reason": "The checks prove the rename and that each caller moves with it; nothing extra."}],
    "plan:tests": [
        {
            **APPROVE,
            "reason": "route-renamed only matches decorator text, so a route on the wrong function would pass it."
            " Adding a check that the order handler serves the new route.",
            "findings": [{"severity": "note", "issue": "route-renamed is text-only", "evidence": "route-renamed"}],
            "add_checks": [HANDLER_CHECK],
        }
    ],
    "plan:impact": [
        {
            **APPROVE,
            "reason": "No caller outside the contract: K8s/Istio/canary.yaml routes payment by host, not path,"
            " and the helm and DCOS manifests name no route.",
            "findings": [{"severity": "note", "issue": "Istio canary routes by host", "evidence": "K8s/Istio/canary.yaml:9"}],
        }
    ],
    "change:scope": [
        {
            "verdict": "object",
            "reason": "The change edits user-facing text nobody asked for.",
            "findings": [
                {
                    "severity": "blocker",
                    "issue": "the payment button label changed from 'Pay Now' to 'Checkout'; the request renames an API"
                    " route, not the UI",
                    "evidence": "web/static/payment.html:31",
                }
            ],
            "add_checks": [],
        },
        {**APPROVE, "reason": "Only the route and its two callers change."},
    ],
}


# The security stage (stages.py) reviews every code change once the council is satisfied. In the
# offline demo the worker also left a debug line that writes every request header, Authorization and
# cookies included, to the log; the security reviewer sends that back, and notes a smaller issue
# that was there before the change for the pull request.
HEADER_LOG = "    app.logger.info('checkout headers {}'.format(dict(request.headers)))\n"
SECURITY_SCRIPT = [
    {
        "verdict": "object",
        "reason": "The change logs credentials.",
        "findings": [
            {
                "severity": "blocker",
                "level": "high",
                "issue": "every request header is written to the log, including Authorization and cookies",
                "evidence": "payment/payment.py:57",
            }
        ],
        "add_checks": [],
    },
    {
        "verdict": "approve",
        "reason": "The header log is gone; the rename adds no new input handling.",
        "findings": [
            {
                "severity": "note",
                "level": "low",
                "issue": "the handler logs the whole cart at INFO; this was there before the change",
                "evidence": "payment/payment.py:58",
            }
        ],
        "add_checks": [],
    },
]


def step_update_callers_and_relabel(repo: Path, turn: int) -> None:
    """What agents sometimes do: update the callers, 'tidy' the button text to match the new name,
    and leave a debug line behind."""
    step_update_callers(repo, turn)
    p = repo / "web" / "static" / "payment.html"
    p.write_text(p.read_text().replace('ng-click="pay();">Pay Now<', 'ng-click="pay();">Checkout<'))
    py = repo / "payment" / "payment.py"
    anchor = "    app.logger.info('payment for {}'.format(id))\n"
    py.write_text(py.read_text().replace(anchor, anchor + HEADER_LOG, 1))


def step_restore_label(repo: Path, _: int) -> None:
    p = repo / "web" / "static" / "payment.html"
    p.write_text(p.read_text().replace('ng-click="pay();">Checkout<', 'ng-click="pay();">Pay Now<'))


def step_drop_header_log(repo: Path, _: int) -> None:
    py = repo / "payment" / "payment.py"
    py.write_text(py.read_text().replace(HEADER_LOG, ""))


def council_report(store: Store, run_id: str) -> list[dict]:
    return [{"title": n.title, "attempt": n.attempt, **(n.detail or {})} for n in store.nodes(run_id) if n.kind == "council"]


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
        "council": council_report(store, out.run_id),
        "loop": out.loop.to_dict() if out.loop else None,
        "stage_effects": [e.__dict__ for e in out.effects],
        "security_notes": out.security_notes,
    }
    (d / "result.json").write_text(json.dumps(result, indent=2))
    scorecard.write(store, out.run_id, extra_dir=d)  # scorecard.json beside result.json, and in the run store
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
    ap.add_argument(
        "--council",
        choices=["auto", "off", "1", "2", "3"],
        default=None,
        help="review council size (default: auto offline, off with --real so real runs only pay for it when asked)",
    )
    ap.add_argument("--no-council", action="store_true", help="same as --council off")
    ap.add_argument("--no-explore", action="store_true", help="no discovery agent (MCP servers, local tools, workspace repos)")
    ap.add_argument(
        "--loop", choices=["auto", "rules", "full"], default="auto", help="how the run picks its stages (default auto)"
    )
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
    callers = graph.dependents("payment", 2)
    print("payment's callers per crossdep:", ", ".join(f"{n} ({d} hop)" for n, d, _ in callers))
    print()

    size = "off" if args.no_council else (args.council or ("off" if args.real else "auto"))
    if args.real:
        backend = ClaudeBackend(model=args.model)
        council = None if size == "off" else Council(ClaudeCouncil(backend), size=size)
    else:
        steps = [step_rename_route, step_update_callers]
        if size != "off":
            steps = [step_rename_route, step_update_callers_and_relabel, step_restore_label, step_drop_header_log]
        # The fake relevance reviewers call two word-match hits unrelated: the Instana agent script
        # ("endpoint") and the CI workflow ("checkout" as in actions/checkout). A real run asks a model.
        noise = {"Swarm/instana-agent.sh": 1, ".github/workflows/push.yml": 0}
        # The fake discovery agent runs one read-only git command and tries one that writes (refused in code).
        own = "mcp__sarathi_discovery__"
        backend = FakeBackend(
            contract=NARROW,
            revisions=[wide_for({n for n, _, _ in callers})],
            steps=steps,
            cost_per_call=0.02,
            ratings={"change": noise, "risk": noise},
            explore_calls=[
                (own + "list_sources", {}),
                (own + "run_command", {"tool": "git", "args": ["log", "-3", "--oneline", "--", "payment"]}),
                (own + "run_command", {"tool": "git", "args": ["push", "origin", "HEAD"]}),
            ],
            explore_items=[
                {
                    "source": "local:git",
                    "via": "git log -3 --oneline -- payment",
                    "ref": "payment history",
                    "summary": "payment's routes have not changed in the pinned history",
                    "why": "no recent rename to build on or conflict with",
                }
            ],
        )
        script = {**COUNCIL_SCRIPT, "change:security": SECURITY_SCRIPT}
        council = None if size == "off" else Council(FakeCouncil(script, cost_per_call=0.02), size=size)
    store = Store(repo.parent / "sarathi.db")  # outside the repo, so repo-wide checks never search it
    cfg = RunConfig(
        budget_usd=args.budget,
        crossdep_db=str(db),
        deliver=not args.contract_only,
        explore=not args.no_explore,
        loop=args.loop,
    )
    approve = (lambda c: False) if args.contract_only else None
    given = json.loads(Path(args.contract).read_text()) if args.contract else None
    cmd = Commander(backend, store, cfg, approve=approve, echo=print, graph=graph, council=council)
    out = cmd.run("" if ticket else PROMPT, repo, contract=given, ticket=ticket)
    explored = next((n.detail for n in store.nodes(out.run_id) if n.kind == "explore"), None)
    if explored:
        print("\n--- discovery agent: every call, read-only ---")
        for c in explored["calls"]:
            print(
                f"  {'allowed' if c['allowed'] else 'refused'}: {c['tool']} {c['args']}"
                + (f" ({c['denied']})" if not c["allowed"] else "")
            )
    if out.discovery is not None:
        print(f"\n--- what Sarathi found for the {out.discovery.about} ---")
        print(out.discovery.render())
        for d in out.discovery.dropped:
            why = "; ".join(f"{lens} {r['score']:g}: {r['reason']}" for lens, r in d["reviews"].items())
            print(f"dropped {d['ref']} ({why})")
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

    gates = council_report(store, out.run_id)
    if gates:
        print("\nReview council:")
        for g in gates:
            seats = ", ".join(f"{x['lens']} {x['verdict']}" for x in g.get("seats", []))
            added = ", ".join(c["id"] for c in g.get("added", []))
            print(f"  {g['title']}: {seats}" + (f"; added {added}" if added else ""))
            for x in g.get("seats", []):
                if x["verdict"] == "object":
                    print(
                        f"    {x['lens']} objected: "
                        + "; ".join(f["issue"] for f in x["findings"] if f.get("severity") == "blocker")
                    )

    if out.security_notes:
        print("\nSecurity notes for the pull request:")
        for n in out.security_notes:
            print(f"  [{n.get('level', 'low')}] {n.get('issue', '')} ({n.get('evidence', '')})")
    if out.effects:
        print("\nWhich stages changed the outcome:")
        for e in out.effects:
            print("  " + e.line())

    ok = out.status == "done" or (args.contract_only and out.status == "cancelled" and out.contract is not None)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
