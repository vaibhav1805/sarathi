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


def _budget(args: argparse.Namespace) -> float | None:
    """The run's cap: --budget, or none with --no-budget, or the default pool when neither is given."""
    from .commander import DEFAULT_BUDGET_USD

    if getattr(args, "no_budget", False):
        return None
    return DEFAULT_BUDGET_USD if args.budget is None else args.budget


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
        "retro": not args.no_retro,
        "lessons": not args.no_lessons,
    }


def cmd_run(args: argparse.Namespace) -> int:
    _exit_on_sigterm()
    if args.job:
        return _run_job(args)
    if args.resumes and not args.contract:
        print("--resumes continues a run with the contract it saved: give that file with --contract", file=sys.stderr)
        return 2
    from .commander import Commander, RunConfig

    ticket = _ticket(args)
    _workspace_crossdep(args)
    store = Store(args.db)
    cfg = RunConfig(
        budget_usd=_budget(args),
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
    out = cmd.run(args.prompt or "", args.repo, contract=given, ticket=ticket, resumes=_resumes(args, store))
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


def _resumes(args: argparse.Namespace, store: Store) -> str | None:
    """The run this one continues: `--resumes`, or the run whose saved contract `--contract` names.

    A usage-limit stop saves the approved contract as `<runs>/<run id>/contract.json` and says to rerun with
    it, so a contract file in a run's own folder means the rerun continues that run."""
    if getattr(args, "resumes", None):
        return args.resumes
    if not args.contract:
        return None
    p = Path(args.contract).expanduser().resolve()
    if p.name != "contract.json" or p.parent.parent.name != "runs":
        return None
    try:
        store.run(p.parent.name)
    except KeyError:
        return None
    return p.parent.name


def _run_job(args: argparse.Namespace) -> int:
    """`run --job ID`: the background half of a run started from Claude Code. Waits for the
    person's approval of the exact contract before any work; writes progress to the job."""
    from . import jobs
    from .commander import Commander, RunConfig

    job = jobs.load(args.job)
    job.pid, job.status = os.getpid(), "deriving"
    job.save()
    try:
        ticket = _ticket(args)
        _workspace_crossdep(args)
        store = Store(args.db)
        cfg = RunConfig(
            budget_usd=_budget(args),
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
        holder: dict = {}

        def approve(contract: GoalContract) -> bool:
            job.run_id = holder["cmd"].run_id
            job.cost_usd = store.run(job.run_id)["cost_usd"]  # what the contract and its reviews cost so far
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
    cfg = RunConfig(deliver=False, crossdep_db=args.crossdep_db, impact_depth=args.impact_depth, **_context_cfg(args))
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
            cont = f"  (continues {r['resumed_from']})" if r.get("resumed_from") else ""
            print(f"{r['id']}  {r['status']:<11} ${r['cost_usd']:.4f}  {r['prompt'][:70]}{cont}")
        return 0
    if args.dot:
        print(store.to_dot(args.run_id), end="")
        return 0
    from . import scorecard

    print(store.render(args.run_id))
    build = store.build(args.run_id)
    if len(build) > 1:
        print("\n" + _render_build(build, args.run_id))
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


def _render_build(build: list[dict], current: str) -> str:
    """One build that ran as several runs (a usage limit stopped it and a rerun continued it), added up."""
    cost = sum(float(r["cost_usd"] or 0.0) for r in build)
    secs = sum(max(0.0, float(r["updated_at"]) - float(r["created_at"])) for r in build)
    lines = [f"build: {len(build)} runs, ${cost:.4f} in all, {secs / 60:.1f} min running (waits between runs left out)"]
    for r in build:
        mark = "  <- this run" if r["id"] == current else ""
        lines.append(f"  {r['id']}  {r['status']:<11} ${float(r['cost_usd'] or 0.0):.4f}{mark}")
    return "\n".join(lines)


def cmd_retro(args: argparse.Namespace) -> int:
    """`sarathi retro RUN`: learning mode, pass 1, on a run already recorded. Free; calls no model."""
    from . import retro

    store = Store(args.db)
    try:
        store.run(args.run_id)
    except KeyError:
        print(f"no run {args.run_id} in {args.db}", file=sys.stderr)
        return 2
    if args.evidence:
        try:
            print(json.dumps(retro.evidence(store, args.run_id, args.evidence), indent=2, default=str))
        except KeyError:
            print(f"no single finding of run {args.run_id} matches {args.evidence!r}", file=sys.stderr)
            return 2
        return 0
    result = retro.run_retro(store, args.run_id, queue=not args.no_queue, record=not args.no_queue)
    print(json.dumps(result, indent=2) if args.json else retro.render(result))
    return 0


def cmd_learn(args: argparse.Namespace) -> int:
    """`sarathi learn list`: the local incident queue the retros filled. Nothing here is filed anywhere."""
    from . import retro

    items = retro.read_queue()
    if args.json:
        print(json.dumps(items, indent=2))
    else:
        print(retro.render_queue(items, show_all=args.all))
    return 0


def cmd_learn_judge(args: argparse.Namespace) -> int:
    """`sarathi learn judge FP VERDICT`: a reviewer's verdict on one queued incident (a judgment call)."""
    from . import retro

    try:
        item = retro.judge(args.fingerprint, args.verdict, args.reason or "", by=args.by)
    except ValueError as exc:
        print(f"not recorded: {exc}", file=sys.stderr)
        return 2
    except KeyError:
        print(f"no single incident in the learning queue matches {args.fingerprint!r}", file=sys.stderr)
        return 2
    print(f"{item['fingerprint']} {item['status']}: {item.get('summary', '')}")
    return 0


def cmd_lessons(args: argparse.Namespace) -> int:
    """`sarathi lessons [accept|retire ID]`: what runs in this repo taught. Only accepted lessons are used."""
    from . import lessons

    repo = Path(args.repo)
    if args.action:
        if not args.lesson_id:
            print(f"give the lesson id: sarathi lessons {args.action} <id>", file=sys.stderr)
            return 2
        status = {"accept": "accepted", "retire": "retired"}[args.action]
        try:
            item = lessons.set_status(repo, args.lesson_id, status)
        except KeyError:
            print(f"no single lesson matches {args.lesson_id!r} for {repo.resolve()}", file=sys.stderr)
            return 2
        print(f"{item['id']} {status}: {item['text']}")
        return 0
    items = lessons.read(repo)
    print(json.dumps(items, indent=2) if args.json else lessons.render(items, show_all=args.all))
    return 0


def cmd_learn_fix(args: argparse.Namespace) -> int:
    """`sarathi learn fix`: get a self-build run ready for one Sarathi bug. Calls no model; starts nothing."""
    from . import retro, selffix

    try:
        got = selffix.prepare(
            Path(args.clone), args.test, retro.home() / "learning" / "fixes", summary=args.summary or "", budget=args.budget
        )
    except selffix.NeedsPerson as exc:
        print(f"needs a person, not prepared: {exc}", file=sys.stderr)
        print(f"The proposal is at {exc.proposal_path}. Nothing was spent.", file=sys.stderr)
        return 3
    except selffix.SelfFixError as exc:
        print(f"not prepared: {exc}", file=sys.stderr)
        return 2
    print(f"The repro test fails on the clone as it should ({got['test']}, at {got['base'][:8]}).")
    print(f"Seeded contract: {got['contract_path']}")
    print("Start the fix with this command. You approve the contract before any work, and it stops at the budget:")
    print(f"\n  {got['command']}\n")
    print("Add --pr to open a draft pull request when it passes; label it `learned` so CI checks the protected list.")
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
        print(f"{j.id}  {j.status:<17} ${jobs.spent(j):.4f}  {Path(j.repo).name:<16} {j.prompt[:60]}")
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


def _hook_event() -> dict:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return {}
    return event if isinstance(event, dict) else {}


def cmd_here(args: argparse.Namespace) -> int:
    """Assisted mode (/sarathi:here): a goal contract inside a person's own Claude Code session."""
    from . import here

    repo = Path(args.repo or os.getcwd())
    try:
        if args.here_cmd == "propose":
            raw = json.loads(Path(args.contract).read_text())
            state = here.propose(repo, raw, prompt=args.prompt or "")
            print(here.contract_of(state).render())
            for w in state["warnings"]:
                print(f"warning: {w}")
            print(
                f"\nSarathi ({here.LABEL}) keeps this contract outside the repo. Only you can approve it: "
                "type `! sarathi here approve` in Claude Code, or run `sarathi here approve` in a terminal."
            )
        elif args.here_cmd in ("approve", "reject"):
            # The plugin's PreToolUse hook refuses this command from the agent; the person's own `!` command runs it.
            state = here.approve(repo, yes=args.here_cmd == "approve")
            print(f"contract {state['status']}")
        elif args.here_cmd == "begin":
            state = here.begin(repo, prompt=args.prompt or "", db=args.db)
            print(f'Sarathi ({here.LABEL}): task on record. Log each step with `sarathi here note <step> "<what was decided>"`.')
            print(here.lessons_text(state))
        elif args.here_cmd == "retro":
            from . import retro

            result = here.retro(repo, evidence=args.evidence or "")
            if args.evidence or args.json:
                print(json.dumps(result, indent=2, default=str))
            else:
                print(retro.render(result))
        elif args.here_cmd == "note":
            here.note(repo, args.step, args.text)
            print("noted")
        elif args.here_cmd == "schema":
            print(here.schema_text())
        elif args.here_cmd == "stop":
            print("stopped" if here.stop(repo) else "no contract here")
        elif args.here_cmd == "gate":
            print(json.dumps(here.gate(_hook_event())))
        elif args.here_cmd == "record":
            try:
                here.record(_hook_event())
            except Exception:  # noqa: BLE001 - a logging hook must never break the person's session
                pass
        else:  # status
            state = here.load(here.repo_root(repo))
            if args.json:
                print(json.dumps(state or {}))
            elif state is None:
                print("no assisted-mode contract for this repo")
            else:
                from . import livestatus

                print(livestatus.line(livestatus.for_repo(repo, db=args.db)))
                print(here.contract_of(state).render())
    except (here.HereError, OSError, ValueError) as exc:
        print(f"sarathi here: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Where Sarathi stands for one repo: an assisted contract, a run waiting for approval, or the newest run."""
    from . import livestatus

    status = livestatus.for_repo(args.repo or os.getcwd(), db=args.db)
    if args.json:
        rows = livestatus.audit(status, args.repo or os.getcwd(), db=args.db) if args.audit else None
        print(livestatus.to_json(status, since=args.since, audit_of=rows))
    else:
        print(livestatus.line(status) or "no Sarathi run for this repo")
    return 0


def cmd_statusline(args: argparse.Namespace) -> int:
    """For Claude Code's statusLine setting: reads the session JSON on stdin, prints one line (or nothing)."""
    from . import livestatus

    event = _hook_event()
    cwd = (event.get("workspace") or {}).get("current_dir") or event.get("cwd") or os.getcwd()
    try:
        print(livestatus.line(livestatus.for_repo(cwd, db=args.db)))
    except Exception:  # a status line must never break the prompt
        print("")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sarathi", description="The control plane for your coding agent.")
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
            help="hard cost cap for the discovery agent in USD (default: none; it spends from the run's shared pool)",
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
        pool = "default: none; it spends from the run's shared pool"
        sp.add_argument(
            "--research-budget",
            type=float,
            default=None,
            help=f"hard cost cap for the research stage in USD ({pool})",
        )
        sp.add_argument("--design-budget", type=float, default=None, help=f"hard cost cap for the design stage in USD ({pool})")
        sp.add_argument(
            "--security-budget",
            type=float,
            default=None,
            help="hard cost cap per security review round in USD, and the reserve kept for it "
            "(default: 5%% of --budget, at least 0.10, kept back from the shared pool when the security review is on the plan)",
        )
        sp.add_argument(
            "--security-rounds",
            type=int,
            default=2,
            help="times high or critical findings may send the work back before the run stops as stuck (default 2)",
        )
        sp.add_argument("--no-scanners", action="store_true", help="don't run bandit, gitleaks or semgrep even when installed")
        sp.add_argument(
            "--no-retro",
            action="store_true",
            help="learning mode: skip the retro after the run (free checks of the run's record; no model call)",
        )
        sp.add_argument(
            "--no-lessons",
            action="store_true",
            help="learning mode: don't give this run the lessons you accepted for this repo (`sarathi lessons`)",
        )

    issue_help = (
        "work on a ticket: a GitHub issue URL or owner/repo#N, a Jira key (needs JIRA_BASE_URL, JIRA_EMAIL, "
        "JIRA_API_TOKEN), or a saved issue JSON file. The request text, if given, adds instructions."
    )
    r = sub.add_parser("run", help="derive a contract, run the worker, verify, deliver")
    r.add_argument("prompt", nargs="?", default="")
    r.add_argument("--issue", help=issue_help)
    common(r)
    ticket_flags(r)
    money = r.add_mutually_exclusive_group()
    money.add_argument(
        "--budget",
        type=float,
        default=None,
        help="cost cap for the whole run in USD: one shared pool, with one security review round (5%%) kept back "
        "when the security review is on the plan (default 200)",
    )
    money.add_argument(
        "--no-budget",
        action="store_true",
        help="no cost cap at all: every stage spends what it needs; spend is still recorded, and the attempt limit "
        "and the stall guard still stop a run that goes nowhere",
    )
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
    r.add_argument(
        "--resumes",
        metavar="RUN_ID",
        help="this run continues RUN_ID (with --contract): `sarathi show` adds up the whole build. Found on its own "
        "when --contract is the contract.json a stopped run saved in its own folder",
    )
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

    h = sub.add_parser("here", help="assisted mode for /sarathi:here: a goal contract in your own Claude Code session")
    hs = h.add_subparsers(dest="here_cmd", required=True)
    hp = hs.add_parser("propose", help="check a contract the session wrote and keep it for your approval")
    hp.add_argument("contract", help="path to the contract JSON")
    hp.add_argument("--prompt", help="the request, in the person's words")
    hb = hs.add_parser("begin", help="put a task on record before its contract exists (the audit panel shows it)")
    hb.add_argument("--prompt", help="the request, in the person's words")
    hn = hs.add_parser("note", help="record one step the session took: research, design, contract, work, review")
    hn.add_argument("step")
    hn.add_argument("text")
    hr = hs.add_parser("retro", help="the retro of this repo's assisted-mode task (free; no model call)")
    hr.add_argument("--json", action="store_true")
    hr.add_argument("--evidence", metavar="FINGERPRINT", help="print what one finding rests on, as JSON (reads only)")
    hs.add_parser("schema", help="print the goal contract's JSON format and an example")
    hs.add_parser("approve", help="approve the proposed contract (you, not the agent)")
    hs.add_parser("reject", help="reject the proposed contract")
    hs.add_parser("stop", help="end assisted mode for this repo")
    hs.add_parser("gate", help="Claude Code Stop hook: block the turn's end until the contract's checks pass")
    hs.add_parser("record", help="Claude Code PostToolUse hook: log each file changed and each reviewer's verdict")
    hst = hs.add_parser("status", help="show the contract and where it stands")
    hst.add_argument("--json", action="store_true")
    for x in (h, hp, hst, hb, hn, hr):
        x.add_argument("--repo", default=None)
    h.set_defaults(func=cmd_here)

    st = sub.add_parser("status", help="one line on where Sarathi stands for a repo (or --json)")
    st.add_argument("--repo", default=None)
    st.add_argument("--json", action="store_true")
    st.add_argument("--since", type=float, default=None, help="with --json: list notices newer than this time")
    st.add_argument("--audit", action="store_true", help="with --json: add the run's activity rows (the mod's side panel)")
    st.set_defaults(func=cmd_status)

    sl = sub.add_parser("statusline", help="Claude Code statusLine command: reads the session JSON on stdin")
    sl.set_defaults(func=cmd_statusline)

    s = sub.add_parser("show", help="list runs, or show one run's plan graph")
    s.add_argument("run_id", nargs="?")
    s.add_argument("--events", action="store_true")
    s.add_argument("--dot", action="store_true", help="print the plan graph as Graphviz DOT")
    s.set_defaults(func=cmd_show)

    rt = sub.add_parser("retro", help="learning mode: check a recorded run for what went wrong (free; no model call)")
    rt.add_argument("run_id")
    rt.add_argument("--json", action="store_true", help="print the retro as JSON")
    rt.add_argument(
        "--no-queue", action="store_true", help="only print: don't queue what it finds or record the retro on the run"
    )
    rt.add_argument(
        "--evidence", metavar="FINGERPRINT", help="print what one finding rests on, as JSON, for the retro-reviewer (reads only)"
    )
    rt.set_defaults(func=cmd_retro)

    lp = sub.add_parser("learn", help="learning mode: the incidents the retros found")
    lsub = lp.add_subparsers(dest="learn_cmd", required=True)
    ll = lsub.add_parser("list", help="list the learning queue (local; nothing is filed until you say so)")
    ll.add_argument("--all", action="store_true", help="also fixed and dismissed incidents")
    ll.add_argument("--json", action="store_true")
    ll.set_defaults(func=cmd_learn)
    lf = lsub.add_parser("fix", help="get a self-build run ready for one Sarathi bug (no model call; starts nothing)")
    lf.add_argument("--test", required=True, help="the repro test, under tests/learned/ in the clone")
    lf.add_argument("--clone", required=True, help="a separate clone of the sarathi repo (never the running copy)")
    lf.add_argument("--summary", help="one line on the bug, for the prompt and the contract")
    lf.add_argument("--budget", type=float, default=20.0, help="the fix run's budget in USD (default 20)")
    lf.set_defaults(func=cmd_learn_fix)
    lj = lsub.add_parser("judge", help="record a reviewer's verdict on one incident: confirmed or unconfirmed")
    lj.add_argument("fingerprint", help="the incident's fingerprint (a unique start is enough)")
    lj.add_argument("verdict", help="confirmed or unconfirmed (dismissing is yours, in the queue)")
    lj.add_argument("--reason", help="one line on why")
    lj.add_argument("--by", default="retro-reviewer", help="who judged it (default: retro-reviewer)")
    lj.set_defaults(func=cmd_learn_judge)

    le = sub.add_parser("lessons", help="learning mode: what runs in this repo taught (only accepted ones are used)")
    le.add_argument("action", nargs="?", choices=["accept", "retire"], help="accept or retire one lesson")
    le.add_argument("lesson_id", nargs="?", help="the lesson's id (a unique start is enough)")
    le.add_argument("--repo", default=".", help="the repo (default: here)")
    le.add_argument("--all", action="store_true", help="also retired lessons")
    le.add_argument("--json", action="store_true")
    le.set_defaults(func=cmd_lessons)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
