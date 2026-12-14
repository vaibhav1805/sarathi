"""`sarathi mcp`: lets Claude Code (or any MCP client) start and follow Sarathi runs.

A small stdio MCP server with no dependency beyond the standard library, so it
works whichever `mcp` package version the Agent SDK pulled in.

Tools:
  start_run         derive a goal contract for a task, show it to the person, start the run on their yes
  approve_contract  show a waiting contract to the person again
  run_status        where a run stands: state, plan graph, cost, result
  list_runs         runs started this way
  stop_run          stop a run

The approval goes to the person, not to the agent that called the tool. The
server asks with MCP elicitation, which Claude Code shows as a dialog in the
terminal; the agent sees only the outcome. If the client can't show dialogs,
the person approves with `sarathi approve <job>` in a terminal of their own.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

from . import __version__, jobs
from .config import Config, default_db

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_MESSAGE = 7000  # the contract shown in the dialog; the full text stays in the job folder

INSTRUCTIONS = """Sarathi is a commander for coding agents. Hand it a task with start_run: it derives a goal
contract (what "done" means, each item with a check), the person approves that contract in a dialog, then
Sarathi works in the background until its own checks pass and delivers a branch (or a draft PR).
Pass the person's request in their words, plus facts they stated in this conversation; don't add
requirements of your own. You cannot approve a contract for the person, never run `sarathi approve`.
Use run_status to follow a run; don't poll it in a tight loop."""

TOOLS: list[dict[str, Any]] = [
    {
        "name": "start_run",
        "description": (
            "Hand a coding task to Sarathi. It derives a goal contract, asks the person to approve it in a dialog, "
            "then works in the background in its own branch until its independent checks pass. Returns a job id. "
            "One git repo per run."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The request, in the person's words."},
                "issue": {
                    "type": "string",
                    "description": "A ticket to start from instead of (or as well as) task: a GitHub issue URL or "
                    "owner/repo#N, a Jira key, or a path to an exported issue JSON. Only if the person named one.",
                },
                "repo": {
                    "type": "string",
                    "description": "Path of the git repo to work in. Default: the folder Claude Code runs in. "
                    "In a folder of many repos, pick the one the task is about.",
                },
                "budget_usd": {"type": "number", "description": "Cost cap for the whole run in USD (default 200).", "minimum": 0},
                "open_pr": {"type": "boolean", "description": "Push the branch and open a draft PR when done (default false)."},
                "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Default 3."},
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 1800,
                    "description": "Seconds to wait for the contract before returning (default 600); the run goes on.",
                },
            },
        },
    },
    {
        "name": "approve_contract",
        "description": "Show a run's waiting contract to the person again so they can approve or reject it. "
        "Only the person answers; this tool can't approve by itself.",
        "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    },
    {
        "name": "run_status",
        "description": "Where a run stands: state, contract, plan graph, attempts, cost, and the branch or PR when done.",
        "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    },
    {
        "name": "list_runs",
        "description": "Runs started through this server, newest first.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "stop_run",
        "description": "Stop a run. Changes it already made stay in its working tree.",
        "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    },
]


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class Server:
    def __init__(
        self,
        inp: IO[str],
        out: IO[str],
        db: str | None = None,
        spawn: Callable[[jobs.Job], jobs.Job] = jobs.spawn,
        poll: float = 1.0,
        elicit_timeout: float = 1800,
    ) -> None:
        self.inp, self.out = inp, out
        self.db = db or default_db()
        self.spawn = spawn
        self.poll = poll
        self.elicit_timeout = elicit_timeout
        self.client_caps: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, dict]] = {}
        self._next = 0
        self._threads: list[threading.Thread] = []

    # -- transport ------------------------------------------------------------
    def send(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, separators=(",", ":"))
        with self._lock:
            self.out.write(line + "\n")
            self.out.flush()

    def request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Send a request to the client and wait for its answer."""
        with self._lock:
            self._next += 1
            rid = f"sarathi-{self._next}"
            ev, box = threading.Event(), {}
            self._pending[rid] = (ev, box)
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if not ev.wait(timeout):
            self._pending.pop(rid, None)
            raise TimeoutError(f"no answer to {method} within {int(timeout)}s")
        if "error" in box:
            raise RpcError(box["error"].get("code", -1), box["error"].get("message", "error"))
        return box.get("result") or {}

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def serve_forever(self) -> None:
        for line in self.inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                self._dispatch(m)
        for t in self._threads:
            t.join(timeout=1)

    def _dispatch(self, msg: dict[str, Any]) -> None:
        if "method" not in msg:  # a response to one of our requests
            entry = self._pending.pop(str(msg.get("id")), None)
            if entry:
                ev, box = entry
                box.update(msg)
                ev.set()
            return
        if "id" not in msg:  # notification: initialized, cancelled, ...
            return
        if msg["method"] == "tools/call":  # may block on the person; keep reading meanwhile
            t = threading.Thread(target=self._answer, args=(msg,), daemon=True)
            self._threads.append(t)
            t.start()
        else:
            self._answer(msg)

    def _answer(self, msg: dict[str, Any]) -> None:
        try:
            result = self.handle(msg["method"], msg.get("params") or {})
            self.send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        except RpcError as exc:
            self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": exc.code, "message": str(exc)}})
        except Exception as exc:  # noqa: BLE001 - report, don't die
            self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}})

    # -- protocol -------------------------------------------------------------
    def handle(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            self.client_caps = params.get("capabilities") or {}
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "sarathi", "version": __version__},
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            token = (params.get("_meta") or {}).get("progressToken")
            fn = {
                "start_run": self.t_start,
                "approve_contract": self.t_approve,
                "run_status": self.t_status,
                "list_runs": self.t_list,
                "stop_run": self.t_stop,
            }.get(name)
            if fn is None:
                raise RpcError(-32602, f"unknown tool {name}")
            try:
                text = fn(args, token)
                return {"content": [{"type": "text", "text": text}], "isError": False}
            except ToolError as exc:
                return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        raise RpcError(-32601, f"method not found: {method}")

    def can_elicit(self) -> bool:
        return "elicitation" in self.client_caps

    # -- tools ----------------------------------------------------------------
    def t_start(self, args: dict[str, Any], token: Any) -> str:
        task = str(args.get("task") or "").strip()
        issue = str(args.get("issue") or "").strip()
        if not task and not issue:
            raise ToolError("give a task, or a ticket as issue")
        repo = _git_root(args.get("repo") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
        job = jobs.new(
            task,
            repo,
            budget_usd=float(args.get("budget_usd", 200.0)),
            open_pr=bool(args.get("open_pr", False)),
            max_attempts=int(args.get("max_attempts", 3)),
            db=self.db,
            issue=issue,
        )
        self.spawn(job)
        wait = float(args.get("wait_seconds", 600))
        job = self._wait_for_contract(job.id, wait, token)
        if job.status == jobs.WAITING:
            return self._ask(job)
        if job.status in jobs.ACTIVE:
            return (
                f"Job {job.id} started in {job.repo}; the contract isn't ready yet ({job.status}). "
                f"Call approve_contract with job_id {job.id} once run_status says it is waiting for approval."
            )
        return _summary(job)

    def t_approve(self, args: dict[str, Any], token: Any) -> str:
        job = _load(args.get("job_id"))
        if job.status != jobs.WAITING:
            return f"Job {job.id} is {job.status}; nothing to approve.\n\n" + _summary(job)
        return self._ask(job)

    def t_status(self, args: dict[str, Any], token: Any) -> str:
        return _summary(_load(args.get("job_id")), self.db, full=True)

    def t_list(self, args: dict[str, Any], token: Any) -> str:
        rows = [f"{j.id}  {j.status:<17} ${jobs.spent(j):.2f}  {Path(j.repo).name}: {j.prompt[:70]}" for j in jobs.all_jobs()]
        return "\n".join(rows) or "No runs yet."

    def t_stop(self, args: dict[str, Any], token: Any) -> str:
        job = jobs.stop(_load(args.get("job_id")).id)
        return f"Job {job.id} is {job.status}."

    # -- helpers --------------------------------------------------------------
    def _wait_for_contract(self, job_id: str, wait: float, token: Any) -> jobs.Job:
        end, n = time.time() + wait, 0
        job = jobs.load(job_id)
        while job.status in ("starting", "deriving") and time.time() < end:
            time.sleep(self.poll)
            n += 1
            if token is not None and n % 10 == 0:
                self.notify(
                    "notifications/progress",
                    {"progressToken": token, "progress": n, "message": "Sarathi is reading the repo and writing the contract"},
                )
            job = jobs.load(job_id)
        return job

    def _ask(self, job: jobs.Job) -> str:
        """Show the contract to the person and record their answer."""
        fallback = (
            f"Job {job.id}: the contract is ready and waiting for the person's approval. "
            f"Show them the contract below. To approve, they run `sarathi approve {job.id}` in their own terminal. "
            "You can't approve it for them.\n\n" + job.contract_text()
        )
        if not self.can_elicit():
            return fallback
        body = job.contract_text()
        if len(body) > MAX_MESSAGE:
            body = body[:MAX_MESSAGE] + f"\n... (full contract: {job.dir / 'contract.md'})"
        message = (
            f"Sarathi wants to start a run.\nRepo: {job.repo}\n"
            + (f"Ticket: {job.issue}\n" if job.issue else "")
            + (f"Task: {job.prompt}\n" if job.prompt else "")
            + f"Budget: up to ${job.budget_usd:g}, {job.max_attempts} attempts"
            f"{', then a draft PR' if job.open_pr else ', then a local branch'}\n\n{body}"
        )
        schema = {
            "type": "object",
            "properties": {
                "decision": {
                    "type": "string",
                    "title": "Start this run?",
                    "enum": ["approve", "reject"],
                    "enumNames": ["Approve and start", "Reject"],
                }
            },
            "required": ["decision"],
        }
        try:
            res = self.request(
                "elicitation/create", {"mode": "form", "message": message, "requestedSchema": schema}, self.elicit_timeout
            )
        except (RpcError, TimeoutError) as exc:
            return f"(The approval dialog could not be shown: {exc}.)\n\n" + fallback
        action = res.get("action")
        decision = (res.get("content") or {}).get("decision")
        if action == "accept" and decision == "approve":
            jobs.decide(job.id, True, by="Claude Code approval dialog")
            return f"The person approved the contract. Job {job.id} is running in {job.repo}. Follow it with run_status."
        if action in ("accept", "decline"):
            jobs.decide(job.id, False, by="Claude Code approval dialog")
            return f"The person rejected the contract for job {job.id}. Nothing ran. Ask them what to change."
        return (
            f"The person closed the dialog without answering. Job {job.id} still waits (up to an hour); "
            f"call approve_contract with job_id {job.id} to ask again, or they can run `sarathi approve {job.id}`."
        )


class ToolError(Exception):
    pass


def _load(job_id: Any) -> jobs.Job:
    try:
        return jobs.load(str(job_id or ""))
    except KeyError:
        raise ToolError(f"no job {job_id!r}; list_runs shows the ids") from None


def _git_root(path: str) -> str:
    p = Path(path).expanduser().resolve()
    out = subprocess.run(["git", "-C", str(p), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if out.returncode == 0 and out.stdout.strip():
        return out.stdout.strip()
    ws = Config.load().workspace_for(p)
    if ws and ws.repos:
        names = ", ".join(ws.repos[:20])
        raise ToolError(
            f"{p} is a folder of repos, not one repo. Sarathi works in one repo per run; pass repo as one of: {names}"
        )
    raise ToolError(f"{p} is not a git repo; pass repo")


def _summary(job: jobs.Job, db: str | None = None, full: bool = False) -> str:
    lines = [f"Job {job.id}: {job.status}", f"Repo: {job.repo}", f"Task: {job.prompt}"]
    cost = jobs.spent(job)
    if cost:
        lines.append(f"Cost so far: ${cost:.4f} of ${job.budget_usd:g}")
    if job.approved_by:
        lines.append(f"Approved through: {job.approved_by}")
    if job.delivery:
        lines.append(f"Delivery: {job.delivery}" + (f" {job.pr_url}" if job.pr_url else ""))
    if job.answer:
        lines.append(f"Answer:\n{job.answer}")
    lines += [f"warning: {w}" for w in job.warnings]
    if job.error:
        lines.append(f"error: {job.error}")
    if job.status == jobs.WAITING:
        lines.append(f"\nWaiting for the person's approval: call approve_contract with job_id {job.id}.\n")
        lines.append(job.contract_text())
    if full and job.run_id:
        from .store import Store

        try:
            store = Store(db or job.db or default_db())
            run = store.run(job.run_id)
            lines.append(f"\nPlan graph (cost ${run['cost_usd']:.4f}):\n{store.render(job.run_id)}")
            ev = store.events(job.run_id)[-12:]
            if ev:
                lines.append("Recent events:\n" + "\n".join(f"  [{e['kind']}] {e['message'][:200]}" for e in ev))
        except Exception as exc:  # noqa: BLE001 - status must not fail on a busy database
            lines.append(f"(plan graph unavailable: {exc})")
    if full and job.status in ("failed", "stopped"):
        tail = job.log_tail()
        if tail:
            lines.append("Last lines of the log:\n" + tail)
    return "\n".join(lines)


def serve(db: str | None = None) -> None:
    Server(sys.stdin, sys.stdout, db=db).serve_forever()
