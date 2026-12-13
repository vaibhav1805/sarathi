"""Command line: `sarathi run "fix the flaky checkout test" --repo .` or `sarathi run --issue acme/shop#42`."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from pathlib import Path

from . import __version__
from .config import default_db
from .context import gather
from .contract import GoalContract
from .store import Store
from .verifier import Verifier


def _default_db() -> str:
    return default_db()


def _workspace_crossdep(args: argparse.Namespace) -> None:
    """Use the crossdep database and binary that `sarathi init` set up for this repo's workspace,
    unless --crossdep-db or CROSSDEP_DB says otherwise. Rescans first when the code moved."""
    from .bootstrap import crossdep_for
    from .config import Config

    if args.crossdep_db or os.environ.get("CROSSDEP_DB"):
        cfg_bin = Config.load().crossdep_bin
        if cfg_bin and not os.environ.get("SARATHI_CROSSDEP_BIN"):
            os.environ["SARATHI_CROSSDEP_BIN"] = cfg_bin
        return
    found = crossdep_for(args.repo, echo=lambda m: print(m, file=sys.stderr), auto_refresh=not getattr(args, "no_refresh", False))
    if found:
        args.crossdep_db, binary = found
        os.environ.setdefault("SARATHI_CROSSDEP_BIN", binary)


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


def _context_cfg(args: argparse.Namespace) -> dict:
    """Discovery switches shared by run (in the terminal and from Claude Code) and contract."""
    return {
        "explore": not args.no_explore,
        "mcp": not args.no_mcp,
        "local_tools": not args.no_local_tools,
        "workspace": not args.no_workspace,
        "mcp_configs": args.mcp_config or [],
        "explore_budget_usd": args.explore_budget,
        "relevance": not args.no_relevance,
        "loop": args.loop,
        "research": args.research,
        "design": args.design,
        "security": args.security,
        "research_web": args.research_web,
        "research_budget_usd": args.research_budget,
        "design_budget_usd": args.design_budget,
        "security_budget_usd": args.security_budget,
        "security_rounds": args.security_rounds,
        "scanners": not args.no_scanners,
    }


def run_config(args: argparse.Namespace):
    """The RunConfig `sarathi run`'s flags ask for. `sarathi bench` builds its arms with it too, so they match the CLI."""
    from .commander import RunConfig

    return RunConfig(
        budget_usd=args.budget,
        budget_buffer_usd=args.budget_buffer,
        max_attempts=args.max_attempts,
        open_pr=args.pr,
        deliver=not args.no_deliver,
        crossdep_db=args.crossdep_db,
        impact_depth=args.impact_depth,
        stop_on_repeat=not args.no_stop_on_repeat,
        refine=not args.no_refine,
        **_context_cfg(args),
    )


def cmd_run(args: argparse.Namespace) -> int:
    _exit_on_sigterm()
    if args.job:
        return _run_job(args)
    from .commander import Commander

    ticket = _ticket(args)
    _workspace_crossdep(args)
    store = Store(args.db)
    cfg = run_config(args)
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
    if out.answer:
        print(f"\nanswer:\n{out.answer}")
    for n in out.security_notes:
        print(f"security note [{n.get('level', 'low')}]: {n.get('issue', '')} ({n.get('evidence', '')})")
    if out.delivery:
        print(f"delivery: {out.delivery.note}" + (f" {out.delivery.pr_url}" if out.delivery.pr_url else ""))
    return 0 if out.status in ("done", "answered") else 1


def _run_job(args: argparse.Namespace) -> int:
    """`run --job ID`: the background half of a run started from Claude Code. Waits for the
    person's approval of the exact contract before any work; writes progress to the job."""
    from . import jobs
    from .commander import Commander

    job = jobs.load(args.job)
    job.pid, job.status = os.getpid(), "deriving"
    job.save()
    try:
        ticket = _ticket(args)
        _workspace_crossdep(args)
        store = Store(args.db)
        cfg = run_config(args)
        holder: dict = {}

        def approve(contract: GoalContract) -> bool:
            job.run_id = holder["cmd"].run_id
            jobs.offer_contract(job, contract.to_json(), contract.render())
            print(f"contract ready; waiting up to {int(args.approval_timeout)}s for approval", flush=True)
            return jobs.wait_for_decision(job, timeout=args.approval_timeout)

        def no_refinement(old, new, reason: str) -> bool:
            print(f"a reviewer proposed replacing check {old.id} ({reason}); that needs a person, so it was not applied")
            return False

        backend = _backend(args)
        cmd = Commander(
            backend,
            store,
            cfg,
            approve=approve,
            echo=lambda m: print(m, flush=True),
            approve_refinement=no_refinement,
            council=_council(args, backend),
        )
        holder["cmd"] = cmd
        out = cmd.run(args.prompt or "", args.repo, ticket=ticket)
        print()
        print(store.render(out.run_id))
        job.run_id = out.run_id
        job.cost_usd = out.cost_usd
        job.warnings = list(out.warnings)
        job.answer = out.answer or ""
        if out.delivery:
            job.delivery, job.pr_url = out.delivery.note, out.delivery.pr_url or ""
        if job.status not in ("rejected", "expired"):
            job.status = out.status
        job.save()
        return 0 if out.status in ("done", "answered") else 1
    except BaseException as exc:  # record why, whatever it was, then re-raise
        killed = isinstance(exc, (KeyboardInterrupt, SystemExit))
        job.status, job.error = ("stopped" if killed else "failed"), f"{type(exc).__name__}: {exc}"
        job.save()
        raise


def _exit_on_sigterm() -> None:
    """Turn SIGTERM into SystemExit, so a killed run unwinds and is marked stopped instead of running."""
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))


def cmd_contract(args: argparse.Namespace) -> int:
    """Derive the contract the same way `run` does (callers checked, auto checks added), then stop."""
    from .commander import Commander, RunConfig

    _exit_on_sigterm()
    ticket = _ticket(args)
    _workspace_crossdep(args)
    store = Store(args.db)
    cfg = RunConfig(
        budget_usd=None, deliver=False, crossdep_db=args.crossdep_db, impact_depth=args.impact_depth, **_context_cfg(args)
    )
    backend = _backend(args)
    out = Commander(backend, store, cfg, council=_council(args, backend), stop_at_contract=True).run(
        args.prompt or "", args.repo, ticket=ticket
    )
    for w in out.warnings:
        print(f"warning: {w}", file=sys.stderr)
    if out.status == "answered":  # a question: the research stage answered it, no contract needed
        print(out.answer)
        print(f"\n(cost ${out.cost_usd:.4f})", file=sys.stderr)
        return 0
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
    from .explore import survey
    from .impact import graph_for

    ticket = _ticket(args)
    _workspace_crossdep(args)
    ctx = gather(args.repo, crossdep_db=args.crossdep_db)
    graph = graph_for(Path(args.repo).resolve(), ctx.crossdep_db, ctx.crossdep_bin)
    found = discover(args.repo, ticket, graph)
    sources = survey(args.repo).describe()
    if args.json:
        print(json.dumps({"ticket": ticket.to_dict(), "discovery": found.to_dict(), **sources}, indent=2))
        return 0
    print(f"{ticket.key}: {ticket.title}" + (f"\n{ticket.url}" if ticket.url else ""))
    print()
    print(found.render())
    if found.skipped_secret:
        print(f"\n({found.skipped_secret} files that look like secrets were skipped)")
    servers = ", ".join(f"{s['name']} ({s['source']})" for s in sources["mcp_servers"])
    tools = ", ".join(sources["local_tools"])
    repos = ", ".join(sources["repos"][1:])
    if servers or tools or repos:
        print("\nA run would also send the discovery agent, read-only, to:")
        for label, val in (("MCP servers", servers), ("local tools", tools), ("other workspace repos", repos)):
            if val:
                print(f"- {label}: {val}")
        print("and then drop what reviewers judge unrelated.")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    from .impact import graph_for

    c = GoalContract.from_dict(json.loads(Path(args.contract).read_text()))
    _workspace_crossdep(args)
    ctx = gather(args.repo, crossdep_db=args.crossdep_db)
    graph = graph_for(Path(args.repo), ctx.crossdep_db, ctx.crossdep_bin)
    report = Verifier(Path(args.repo), graph=graph).verify(c, include_reviews=False)
    print(report.summary())
    return 0 if report.passed else 1


def cmd_show(args: argparse.Namespace) -> int:
    store = Store(args.db)
    for rid in store.reaped:
        print(f"note: run {rid} still said running, but its process is gone; it is now marked stopped", file=sys.stderr)
    if not args.run_id:
        for r in store.runs():
            print(f"{r['id']}  {r['status']:<11} ${r['cost_usd']:.4f}  {r['prompt'][:70]}")
        return 0
    if args.dot:
        print(store.to_dot(args.run_id), end="")
        return 0
    from . import scorecard

    print(store.render(args.run_id))
    if args.events:
        for e in store.events(args.run_id):
            print(f"  [{e['kind']}] {e['message']}")
    card = scorecard.build(store, args.run_id)  # from the store, so a stopped or crashed run has one too
    print()
    # the scorecard, with spend by stage, the cap, the buffer used and the floor reserve
    print(scorecard.render(card))
    if card["stop_reason"]:
        print(f"\nstopped: {card['stop_reason']}")
    return 0


def _confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    return input(question + " [y/N] ").strip().lower() in ("y", "yes")


def cmd_init(args: argparse.Namespace) -> int:
    from .bootstrap import CROSSDEP_VERSION, init

    confirm = (lambda q: True) if args.yes else _confirm
    rep = init(
        args.workspace,
        crossdep=args.crossdep,
        crossdep_version_pin=args.crossdep_version or CROSSDEP_VERSION,
        download=not args.no_download,
        docs=args.docs,
        depth=args.depth,
        claude_code=args.claude_code,
        exclude=args.exclude,
        confirm=confirm,
        echo=(lambda m: None) if args.json else print,
    )
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
    elif rep.next_steps:
        print("\nNext:")
        for n in rep.next_steps:
            print(f"  - {n}")
    return 0 if rep.ok else 1


def cmd_refresh(args: argparse.Namespace) -> int:
    from .bootstrap import refresh

    rep = refresh(args.path, fetch_remotes=not args.no_fetch)
    return 0 if rep.ok else 1


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import serve

    serve(db=args.db)
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    """Approve or reject a contract a background run is waiting on. Needs a real terminal,
    so an agent's shell tool cannot approve on the person's behalf."""
    from . import jobs

    try:
        job = jobs.load(args.job)
    except KeyError:
        print(f"no job {args.job}; `sarathi jobs` lists them", file=sys.stderr)
        return 1
    if job.status != jobs.WAITING:
        print(f"job {job.id} is {job.status}, not waiting for approval", file=sys.stderr)
        return 1
    print(f"Task: {job.prompt}\nRepo: {job.repo}\nBudget: ${job.budget_usd:g}\n")
    print(job.contract_text())
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("\nRefusing: approving needs a terminal you type into yourself.", file=sys.stderr)
        return 2
    if args.reject:
        ok = False
    else:
        ok = input("\nStart the run with this contract? [y/N] ").strip().lower() in ("y", "yes")
    jobs.decide(job.id, ok, by="sarathi approve (terminal)")
    print("approved; the run starts now" if ok else "rejected; nothing will run")
    return 0


def cmd_jobs(args: argparse.Namespace) -> int:
    from . import jobs

    if args.job:
        try:
            job = jobs.load(args.job)
        except KeyError:
            print(f"no job {args.job}", file=sys.stderr)
            return 1
        print(json.dumps({k: v for k, v in job.__dict__.items()}, indent=2))
        tail = job.log_tail()
        if tail:
            print("\nlog (last lines):\n" + tail)
        return 0
    for j in jobs.all_jobs():
        print(f"{j.id}  {j.status:<17} ${j.cost_usd:.4f}  {Path(j.repo).name:<16} {j.prompt[:60]}")
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    """PreToolUse hook for Claude Code: stop the agent from approving a contract itself."""
    from .guard import check

    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    reason = check(event)
    if reason:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    """Compare Claude Code alone, contract + verifier and full Sarathi on tasks with hidden answer keys."""
    from . import bench

    return bench.main(args)


def build_parser() -> argparse.ArgumentParser:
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
            help=(
                "review council at the plan and change gates: auto lets the loop planner pick the seats"
                " (0 to 4, plus seats the risk adds), 1-3 sets the size, off skips it"
            ),
        )
        sp.add_argument(
            "--council-model", default=None, help="model for the reviewers (default: $SARATHI_COUNCIL_MODEL, else --model)"
        )
        sp.add_argument(
            "--no-refresh", action="store_true", help="don't rescan the workspace's crossdep database when the code moved"
        )

    def ticket_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--no-explore",
            action="store_true",
            help="no discovery agent: do not explore MCP servers, local tools or workspace repos before the contract",
        )
        sp.add_argument("--no-mcp", action="store_true", help="discovery agent: do not ask the MCP servers already set up")
        sp.add_argument(
            "--no-local-tools", action="store_true", help="discovery agent: do not run local tools (kubectl, helm, gh, ...)"
        )
        sp.add_argument("--no-workspace", action="store_true", help="discovery agent: do not read the workspace's other repos")
        sp.add_argument(
            "--mcp-config", action="append", help="another MCP config file to read (JSON with mcpServers); repeatable"
        )
        sp.add_argument(
            "--explore-budget",
            type=float,
            default=None,
            help="hard cost cap for the discovery agent in USD (default: 10%% of --budget, and it may borrow as much again)",
        )
        sp.add_argument("--no-relevance", action="store_true", help="keep everything discovery found (no relevance review)")
        loop_flags(sp)

    def loop_flags(sp: argparse.ArgumentParser) -> None:
        modes = ["auto", "off", "always"]
        sp.add_argument(
            "--loop",
            choices=["auto", "rules", "full"],
            default="auto",
            help="how the run picks its stages: auto (a small model call, rules if it fails), rules (free), full (every stage)",
        )
        sp.add_argument("--research", choices=modes, default="auto", help="research stage: requirements or an answer")
        sp.add_argument("--design", choices=modes, default="auto", help="design stage: how this repo should make the change")
        sp.add_argument(
            "--security",
            choices=modes,
            default="auto",
            help="security review of the change; part of the floor for code changes, off only by your choice",
        )
        sp.add_argument("--research-web", action="store_true", help="let the research stage search the web (off by default)")
        share = "of --budget, and it may borrow as much again from unspent budget"
        sp.add_argument(
            "--research-budget",
            type=float,
            default=None,
            help=f"hard cost cap for the research stage in USD (default: 6%% {share})",
        )
        sp.add_argument(
            "--design-budget", type=float, default=None, help=f"hard cost cap for the design stage in USD (default: 6%% {share})"
        )
        sp.add_argument(
            "--security-budget",
            type=float,
            default=None,
            help=f"hard cost cap per security review round in USD (default: 5%% {share}; one round's cap is kept in reserve)",
        )
        sp.add_argument(
            "--security-rounds",
            type=int,
            default=2,
            help="times high or critical findings may send the work back before the run stops as stuck (default 2)",
        )
        sp.add_argument("--no-scanners", action="store_true", help="don't run bandit, gitleaks or semgrep even when installed")

    issue_help = (
        "work on a ticket: a GitHub issue URL or owner/repo#N, a Jira key (needs JIRA_BASE_URL, JIRA_EMAIL, "
        "JIRA_API_TOKEN), or a saved issue JSON file. The request text, if given, adds instructions."
    )
    r = sub.add_parser("run", help="derive a contract, run the worker, verify, deliver")
    r.add_argument("prompt", nargs="?", default="")
    r.add_argument("--issue", help=issue_help)
    common(r)
    ticket_flags(r)
    r.add_argument("--budget", type=float, default=5.0, help="cost cap for the whole run in USD (default 5)")
    r.add_argument(
        "--budget-buffer",
        type=float,
        default=0.0,
        help="USD the run may spend past --budget, only to finish work already started: an attempt in flight, "
        "the security review and delivery (default 0)",
    )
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
    r.add_argument("--job", help=argparse.SUPPRESS)  # background run started by `sarathi mcp`
    r.add_argument("--approval-timeout", type=float, default=3600, help=argparse.SUPPRESS)
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("contract", help="only derive and print the goal contract")
    c.add_argument("prompt", nargs="?", default="")
    c.add_argument("--issue", help=issue_help)
    common(c)
    ticket_flags(c)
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
    v.add_argument("--no-refresh", action="store_true", help="don't rescan the workspace's crossdep database first")
    v.set_defaults(func=cmd_verify)

    i = sub.add_parser("init", help="set up crossdep, its database and Claude Code for a repo or a folder of repos")
    i.add_argument("--workspace", default=".", help="a repo, or a folder whose sub-folders are repos (default: here)")
    i.add_argument("--depth", type=int, default=2, help="how many folder levels to look for repos (default 2)")
    i.add_argument(
        "--exclude",
        action="append",
        default=None,
        metavar="REPO",
        help="leave this repo out of the workspace (folder name or path under it; repeatable; "
        "kept for `sarathi refresh`). A clone of Sarathi itself is always left out",
    )
    i.add_argument("--crossdep", help="use this crossdep binary")
    i.add_argument(
        "--crossdep-version",
        default=None,
        help="crossdep release to download when none is found (default: the pinned, tested one; 'latest' asks GitHub)",
    )
    i.add_argument("--no-download", action="store_true", help="never download; fail if crossdep is not found")
    i.add_argument("--docs", action="store_true", help="also run crossdep's model pass (structure docs; costs model calls)")
    i.add_argument(
        "--claude-code",
        choices=["project", "user", "plugin", "none"],
        default="project",
        help="how Claude Code finds Sarathi: project = .mcp.json in the workspace (default); "
        "user = global MCP server; plugin = install the Claude Code plugin. user and plugin ask first",
    )
    i.add_argument("--yes", action="store_true", help="answer yes to the questions init asks")
    i.add_argument("--json", action="store_true", help="print the result as JSON")
    i.set_defaults(func=cmd_init)

    rf = sub.add_parser(
        "refresh",
        help="git fetch each repo, then rescan the crossdep database of the workspace that holds PATH (no model)",
    )
    rf.add_argument("path", nargs="?", default=".")
    rf.add_argument(
        "--no-fetch",
        action="store_true",
        help="skip `git fetch` (it only updates remote-tracking branches; nothing is pulled or checked out)",
    )
    rf.set_defaults(func=cmd_refresh)

    m = sub.add_parser("mcp", help="MCP server over stdio, so Claude Code can start and follow runs")
    m.set_defaults(func=cmd_mcp)

    a = sub.add_parser("approve", help="approve (or --reject) the contract a run from Claude Code waits on")
    a.add_argument("job")
    a.add_argument("--reject", action="store_true")
    a.set_defaults(func=cmd_approve)

    j = sub.add_parser("jobs", help="list runs started from Claude Code, or show one")
    j.add_argument("job", nargs="?")
    j.set_defaults(func=cmd_jobs)

    g = sub.add_parser("guard-approval", help="Claude Code hook: stops the agent from approving a contract itself")
    g.set_defaults(func=cmd_guard)

    s = sub.add_parser("show", help="list runs, or show one run's plan graph")
    s.add_argument("run_id", nargs="?")
    s.add_argument("--events", action="store_true")
    s.add_argument("--dot", action="store_true", help="print the plan graph as Graphviz DOT")
    s.set_defaults(func=cmd_show)

    b = sub.add_parser(
        "bench",
        help="compare Claude Code alone, contract + verifier and full Sarathi on tasks graded by hidden answer keys",
        description="Run the same tasks through each arm and grade every patch with an answer key no arm sees. "
        "`sarathi bench validate` checks the keys; `sarathi bench --dry-run` runs the arms with scripted models.",
    )
    b.add_argument(
        "action",
        nargs="?",
        choices=["validate", "arm"],
        help="validate: prove each key fails at the pinned commit and passes on its reference patch (no model). "
        "arm: run one arm inside the bench container (used by --real)",
    )
    b.add_argument("--dry-run", action="store_true", help="run the arms with scripted models (no model call, no cost)")
    b.add_argument(
        "--real",
        action="store_true",
        help="run the arms with a real model, each in a container that mounts only its workspace. Costs money; never the default",
    )
    b.add_argument("--tasks", default=None, metavar="DIR", help="folder whose sub-folders are tasks (default: bench/tasks)")
    b.add_argument("--arms", default="a,b,c", help="arms to run, of a, b, c and c-nocouncil (default a,b,c)")
    b.add_argument("--out", default=None, metavar="DIR", help="where bench.json and each run's record go")
    b.add_argument(
        "--sandbox",
        choices=["docker", "local"],
        default="docker",
        help="where answer keys run: docker (the task's pinned image, no network) or local (this machine)",
    )
    b.add_argument("--budget", type=float, default=5.0, help="cost cap per arm and task in USD, the same for every arm")
    b.add_argument("--model", default=None, help="model id for --real, the same for every arm")
    b.add_argument("--image", default="sarathi-bench", help="--real: the image built from bench/Dockerfile")
    b.add_argument("--arm", default=None, help=argparse.SUPPRESS)  # `bench arm`, inside the container
    b.add_argument("--repo", default=None, help=argparse.SUPPRESS)
    b.add_argument("--record", default=None, help=argparse.SUPPRESS)
    b.set_defaults(func=cmd_bench)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
