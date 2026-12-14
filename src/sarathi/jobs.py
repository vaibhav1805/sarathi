"""Runs started from Claude Code (or any client) in the background.

A job is a folder under $SARATHI_HOME/jobs/<id>/:

    job.json        state: deriving -> awaiting_approval -> running -> done | failed | stuck | ...
    contract.json   the derived contract, once there is one
    contract.md     the same, for people
    approval.json   the person's decision, bound to contract.json's SHA-256
    log.txt         the run's output

The background process derives the contract, then waits for approval.json.
Only two things write it: the MCP server, after the person answers Claude
Code's approval dialog (the calling agent cannot answer that dialog), and
`sarathi approve`, which needs a real terminal. Sarathi starts work only when
the approval names the exact contract it derived.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import default_db, home

WAITING = "awaiting_approval"
ACTIVE = {"starting", "deriving", WAITING, "running"}


def jobs_dir() -> Path:
    return home() / "jobs"


@dataclass
class Job:
    id: str
    prompt: str
    repo: str
    budget_usd: float = 200.0
    open_pr: bool = False
    max_attempts: int = 3
    status: str = "starting"
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    pid: int | None = None
    run_id: str | None = None
    contract_sha256: str | None = None
    cost_usd: float = 0.0
    delivery: str = ""
    pr_url: str = ""
    warnings: list[str] = field(default_factory=list)
    error: str = ""
    approved_by: str = ""
    db: str = ""
    issue: str = ""
    answer: str = ""  # a question's answer, when the run only answered

    @property
    def dir(self) -> Path:
        return jobs_dir() / self.id

    def save(self) -> None:
        self.updated = time.time()
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / "job.json.tmp"
        tmp.write_text(json.dumps(asdict(self), indent=2))
        tmp.replace(self.dir / "job.json")

    def contract_text(self) -> str:
        p = self.dir / "contract.md"
        return p.read_text() if p.exists() else ""

    def log_tail(self, n: int = 20) -> str:
        p = self.dir / "log.txt"
        return "\n".join(p.read_text(errors="replace").splitlines()[-n:]) if p.exists() else ""

    def alive(self) -> bool:
        if not self.pid:
            return False
        try:
            os.kill(self.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        # a finished child that nobody reaped is a zombie: treat as gone
        try:
            stat = Path(f"/proc/{self.pid}/stat").read_text()
            return stat.split(")")[-1].split()[0] != "Z"
        except OSError:
            return True


def new(
    prompt: str,
    repo: str,
    budget_usd: float = 200.0,
    open_pr: bool = False,
    max_attempts: int = 3,
    db: str = "",
    issue: str = "",
) -> Job:
    jid = time.strftime("%m%d-%H%M%S") + "-" + secrets.token_hex(2)
    job = Job(
        id=jid,
        prompt=prompt,
        repo=str(Path(repo).resolve()),
        budget_usd=budget_usd,
        open_pr=open_pr,
        max_attempts=max_attempts,
        db=db or default_db(),
        issue=issue,
    )
    job.save()
    return job


def load(job_id: str) -> Job:
    if not job_id or "/" in job_id or job_id.startswith("."):
        raise KeyError(job_id)
    p = jobs_dir() / job_id / "job.json"
    if not p.exists():
        raise KeyError(job_id)
    raw = json.loads(p.read_text())
    job = Job(**{k: v for k, v in raw.items() if k in Job.__dataclass_fields__})
    pidfile = jobs_dir() / job_id / "pid"
    if job.pid is None and pidfile.exists():
        try:
            job.pid = int(pidfile.read_text().strip())
        except ValueError:
            pass
    if job.status in ACTIVE and job.pid and not job.alive():
        job.status, job.error = "failed", job.error or "the background process ended without a result; see log.txt"
        job.save()
    return job


def spent(job: Job) -> float:
    """What the job's run has spent so far. The job record's own figure is written only when the run
    ends, so a job waiting for approval would show $0 after paying for its contract and reviews.
    Reads the run store read-only (opening a Store would also reap other runs); falls back to the
    job's figure when the run or the store can't be read."""
    if not (job.run_id and job.db) or job.db == ":memory:":
        return job.cost_usd
    try:
        con = sqlite3.connect(f"file:{Path(job.db).resolve()}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT cost_usd FROM runs WHERE id=?", (job.run_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return job.cost_usd
    return max(float(row[0] or 0.0), job.cost_usd) if row else job.cost_usd


def all_jobs(limit: int = 20) -> list[Job]:
    d = jobs_dir()
    if not d.exists():
        return []
    out = []
    for p in sorted(d.iterdir(), reverse=True)[:limit]:
        try:
            out.append(load(p.name))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def spawn(job: Job, extra_env: dict[str, str] | None = None) -> Job:
    """Start `sarathi run --job` in the background, detached from the caller."""
    cmd = [
        sys.executable,
        "-m",
        "sarathi",
        "--db",
        job.db,
        "run",
        job.prompt,
        "--repo",
        job.repo,
        "--job",
        job.id,
        "--budget",
        str(job.budget_usd),
        "--max-attempts",
        str(job.max_attempts),
    ]
    if job.open_pr:
        cmd.append("--pr")
    if job.issue:
        cmd += ["--issue", job.issue]
    log = open(job.dir / "log.txt", "ab")  # noqa: SIM115 - handed to the child
    env = {**os.environ, **(extra_env or {}), "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        cmd, cwd=job.repo, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True
    )
    log.close()
    # The child owns job.json from here on (it records its own pid); the parent
    # only leaves the pid beside it, so a crash before the child starts is still seen.
    (job.dir / "pid").write_text(str(proc.pid))
    job.pid = proc.pid
    return job


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def offer_contract(job: Job, contract_json: str, rendered: str) -> str:
    """Called by the background run when its contract is ready. Returns the contract's SHA-256."""
    (job.dir / "contract.json").write_text(contract_json)
    (job.dir / "contract.md").write_text(rendered)
    job.contract_sha256 = sha256_text(contract_json)
    job.status = WAITING
    job.save()
    return job.contract_sha256


def decide(job_id: str, approve: bool, by: str) -> Job:
    """Record the person's decision. Refuses if the contract on disk is not the one offered."""
    job = load(job_id)
    if job.status != WAITING:
        raise ValueError(f"job {job_id} is {job.status}, not waiting for approval")
    cj = job.dir / "contract.json"
    if not cj.exists() or sha256_text(cj.read_text()) != job.contract_sha256:
        raise ValueError("the contract on disk changed after it was offered; refusing to approve it")
    rec = {"approve": bool(approve), "contract_sha256": job.contract_sha256, "by": by, "at": time.time()}
    tmp = job.dir / "approval.json.tmp"
    tmp.write_text(json.dumps(rec))
    tmp.replace(job.dir / "approval.json")
    return job


def wait_for_decision(job: Job, timeout: float = 3600, poll: float = 1.0) -> bool:
    """Block until approval.json names this contract. False on reject, timeout or a mismatched hash."""
    path = job.dir / "approval.json"
    end = time.time() + timeout
    while time.time() < end:
        if path.exists():
            try:
                rec = json.loads(path.read_text())
            except ValueError:
                time.sleep(poll)
                continue
            ok = rec.get("approve") is True and rec.get("contract_sha256") == job.contract_sha256
            job.approved_by = rec.get("by", "") if ok else ""
            job.status = "running" if ok else "rejected"
            job.save()
            return ok
        time.sleep(poll)
    job.status = "expired"
    job.error = f"nobody approved the contract within {int(timeout)}s"
    job.save()
    return False


def stop(job_id: str) -> Job:
    job = load(job_id)
    if job.status in ACTIVE and job.alive():
        try:
            os.killpg(job.pid, signal.SIGTERM)  # type: ignore[arg-type]
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if job.status in ACTIVE:
        job.status = "stopped"
        job.save()
    return job
