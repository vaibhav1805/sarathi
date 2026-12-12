"""Command line: `sarathi run "fix the flaky checkout test" --repo .` or `sarathi run --issue acme/shop#42`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__
from .context import gather
from .contract import GoalContract
from .store import Store
from .verifier import Verifier


def _default_db() -> str:
    home = os.environ.get("SARATHI_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state", "sarathi")
    return os.path.join(home, "sarathi.db")


def _backend(args: argparse.Namespace):
    from .backends import ClaudeBackend

    return ClaudeBackend(model=args.model, cli_path=args.claude_cli)


def _council(args: argparse.Namespace, backend):
    """Review council (council.py): reviewers at the plan and change gates, sized by risk."""
    if args.council == "off":
        return None
    from .council import ClaudeCouncil, Council

    return Council(ClaudeCouncil(backend, model=args.council_model), size=args.council)


def _approve_interactive(contract: GoalContract) -> bool:
    if not sys.stdin.isatty():
        print("Refusing to run unattended without --yes. Review the contract above.", file=sys.stderr)
        return False
    ans = input("\nRun the worker against this contract? [y/N] ").strip().lower()
    return ans in ("y", "yes")


def _approve_refinement(old, new, reason: str) -> bool:
    if not sys.stdin.isatty():
        return False
    print(f"\nA separate reviewer thinks check {old.id} is wrong: {reason}")
    print("Now:      " + old.to_json().replace("\n", "\n          "))
    print("Proposed: " + new.to_json().replace("\n", "\n          "))
    ans = input("Use the proposed check for this run? [y/N] ").strip().lower()
    return ans in ("y", "yes")


def _ticket(args: argparse.Namespace):
    """The ticket named by --issue, or None. Exits with a message when it cannot be read."""
    if not getattr(args, "issue", None):
        if not args.prompt:
            raise SystemExit("sarathi: give a request, or a ticket with --issue")
        return None
    from .ticket import TicketError, read

    try:
        return read(args.issue)
    except TicketError as exc:
        raise SystemExit(f"sarathi: could not read {args.issue}: {exc}") from None


def cmd_run(args: argparse.Namespace) -> int:
    from .commander import Commander, RunConfig

    ticket = _ticket(args)

    store = Store(args.db)
    cfg = RunConfig(
        budget_usd=args.budget,
        max_attempts=args.max_attempts,
        open_pr=args.pr,
        deliver=not args.no_deliver,
        crossdep_db=args.crossdep_db,
        impact_depth=args.impact_depth,
        stop_on_repeat=not args.no_stop_on_repeat,
        refine=not args.no_refine,
    )
    backend = _backend(args)
    cmd = Commander(
        backend,
        store,
        cfg,
        approve=None if args.yes else _approve_interactive,
        echo=print,
        approve_refinement=_approve_refinement,
        council=_council(args, backend),
    )
    given = json.loads(Path(args.contract).read_text()) if args.contract else None
    out = cmd.run(args.prompt or "", args.repo, contract=given, ticket=ticket)
    print()
    print(store.render(out.run_id))
    for w in out.warnings:
        print(f"warning: {w}")
    if out.delivery:
        print(f"delivery: {out.delivery.note}" + (f" {out.delivery.pr_url}" if out.delivery.pr_url else ""))
    return 0 if out.status == "done" else 1


def cmd_contract(args: argparse.Namespace) -> int:
    """Derive the contract the same way `run` does (callers checked, auto checks added), then stop."""
    from .commander import Commander, RunConfig

    ticket = _ticket(args)
    store = Store(args.db)
    cfg = RunConfig(budget_usd=None, deliver=False, crossdep_db=args.crossdep_db, impact_depth=args.impact_depth)
    backend = _backend(args)
    out = Commander(backend, store, cfg, approve=lambda c: False, council=_council(args, backend)).run(
        args.prompt or "", args.repo, ticket=ticket
    )
    for w in out.warnings:
        print(f"warning: {w}", file=sys.stderr)
    if out.contract is None or out.status == "council_blocked":  # council_blocked: see the warnings
        return 1
    if args.out:
        Path(args.out).write_text(out.contract.to_json())
    print(out.contract.render())
    print(f"\n(cost ${out.cost_usd:.4f})", file=sys.stderr)
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    """Read a ticket and show the context Sarathi would hand the model. No model is called."""
    from .discover import discover
    from .impact import graph_for

    ticket = _ticket(args)
    ctx = gather(args.repo, crossdep_db=args.crossdep_db)
    graph = graph_for(Path(args.repo).resolve(), ctx.crossdep_db, ctx.crossdep_bin)
    found = discover(args.repo, ticket, graph)
    if args.json:
        print(json.dumps({"ticket": ticket.to_dict(), "discovery": found.to_dict()}, indent=2))
        return 0
    print(f"{ticket.key}: {ticket.title}" + (f"\n{ticket.url}" if ticket.url else ""))
    print()
    print(found.render())
    if found.skipped_secret:
        print(f"\n({found.skipped_secret} files that look like secrets were skipped)")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    from .impact import graph_for

    c = GoalContract.from_dict(json.loads(Path(args.contract).read_text()))
    ctx = gather(args.repo, crossdep_db=args.crossdep_db)
    graph = graph_for(Path(args.repo), ctx.crossdep_db, ctx.crossdep_bin)
    report = Verifier(Path(args.repo), graph=graph).verify(c, include_reviews=False)
    print(report.summary())
    return 0 if report.passed else 1


def cmd_show(args: argparse.Namespace) -> int:
    store = Store(args.db)
    if not args.run_id:
        for r in store.runs():
            print(f"{r['id']}  {r['status']:<11} ${r['cost_usd']:.4f}  {r['prompt'][:70]}")
        return 0
    if args.dot:
        print(store.to_dot(args.run_id), end="")
        return 0
    print(store.render(args.run_id))
    if args.events:
        for e in store.events(args.run_id):
            print(f"  [{e['kind']}] {e['message']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sarathi", description="Commander for coding agents.")
    p.add_argument("--version", action="version", version=f"sarathi {__version__}")
    p.add_argument("--db", default=_default_db(), help="SQLite state file (default: $SARATHI_HOME/sarathi.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--repo", default=".", help="repository to work in (one repo per run)")
        sp.add_argument("--model", default=None, help="model id (default: $SARATHI_MODEL or Claude Code's default)")
        sp.add_argument(
            "--claude-cli",
            default=None,
            help="path to your installed `claude` (default: $SARATHI_CLAUDE_CLI, else the CLI bundled with the Agent SDK)",
        )
        sp.add_argument("--crossdep-db", default=None, help="crossdep database for cross-service context")
        sp.add_argument(
            "--impact-depth", type=int, default=2, help="hops of callers the contract must check or waive (default 2)"
        )
        sp.add_argument(
            "--council",
            choices=["auto", "off", "1", "2", "3"],
            default="auto",
            help="review council at the plan and change gates: auto sizes it by risk (1 to 3 reviewers), off skips it",
        )
        sp.add_argument(
            "--council-model", default=None, help="model for the reviewers (default: $SARATHI_COUNCIL_MODEL, else --model)"
        )

    issue_help = (
        "work on a ticket: a GitHub issue URL or owner/repo#N, a Jira key (needs JIRA_BASE_URL, JIRA_EMAIL, "
        "JIRA_API_TOKEN), or a saved issue JSON file. The request text, if given, adds instructions."
    )
    r = sub.add_parser("run", help="derive a contract, run the worker, verify, deliver")
    r.add_argument("prompt", nargs="?", default="")
    r.add_argument("--issue", help=issue_help)
    common(r)
    r.add_argument("--budget", type=float, default=5.0, help="cost cap for the whole run in USD (default 5)")
    r.add_argument("--max-attempts", type=int, default=3)
    r.add_argument(
        "--no-stop-on-repeat",
        action="store_true",
        help="keep trying when the same checks fail on two attempts in a row (default: stop, the check may be wrong)",
    )
    r.add_argument(
        "--no-refine",
        action="store_true",
        help="when the same checks fail twice, stop without asking a separate reviewer whether the check is wrong",
    )
    r.add_argument("--yes", action="store_true", help="skip the contract approval prompt")
    r.add_argument("--pr", action="store_true", help="push the branch and open a DRAFT pull request")
    r.add_argument("--no-deliver", action="store_true", help="leave changes uncommitted")
    r.add_argument("--contract", help="use this contract JSON (from `sarathi contract --out`) instead of deriving one")
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("contract", help="only derive and print the goal contract")
    c.add_argument("prompt", nargs="?", default="")
    c.add_argument("--issue", help=issue_help)
    common(c)
    c.add_argument("--out", help="write the contract JSON here")
    c.set_defaults(func=cmd_contract)

    d = sub.add_parser("discover", help="read a ticket and show the context Sarathi finds for it (no model)")
    d.add_argument("--issue", required=True, help=issue_help)
    d.add_argument("--repo", default=".")
    d.add_argument("--crossdep-db", default=None, help="crossdep database, to name the services that own the code")
    d.add_argument("--json", action="store_true", help="print the ticket and discovery as JSON")
    d.set_defaults(func=cmd_discover, prompt="")

    v = sub.add_parser("verify", help="run a contract's deterministic checks")
    v.add_argument("contract")
    v.add_argument("--repo", default=".")
    v.add_argument("--crossdep-db", default=None, help="crossdep database, for the impact-scope check")
    v.set_defaults(func=cmd_verify)

    s = sub.add_parser("show", help="list runs, or show one run's plan graph")
    s.add_argument("run_id", nargs="?")
    s.add_argument("--events", action="store_true")
    s.add_argument("--dot", action="store_true", help="print the plan graph as Graphviz DOT")
    s.set_defaults(func=cmd_show)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
