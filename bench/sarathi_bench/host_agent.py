"""A Harbor agent that runs plain Claude Code or Sarathi on the host, with the task's container used only as
the place where the project runs and where Harbor grades it.

For each trial:

1. setup copies the task's working folder out of the container into a fresh folder on the host
   (`<work root>/<trial>/work`), without `.git`, and starts a new git repo there with one commit. Nothing
   else comes out of the container: the hidden tests and the reference fix are only added by Harbor's
   verifier after the agent has finished, and the old git history is dropped.
2. run starts `claude -p` (plain arm) or `sarathi run` (Sarathi arm) in that folder, with the user's normal
   Claude Code sign-in. A project settings file in the folder turns on Claude Code's sandbox, so shell
   commands can only write inside the folder and have no network, and it blocks reads of credentials, the
   benchmark checkouts, the results folder and other Claude sessions.
3. `taskenv <command>` lets either arm run a command in the task's container (where the project's
   dependencies are installed): it copies the host files that changed into the container, then runs the
   command there. It talks to this agent over one unix socket, which is the only socket the sandbox allows.
4. When the agent stops, the changed files are copied into the container one last time and Harbor's
   verifier runs the hidden tests there.

A multi-step task (SlopCodeBench) calls run once per checkpoint; the host folder carries over between them.

Agent kwargs (`--ak key=value`): arm (plain|sarathi), budget_usd, work_root, deny_read (extra paths, comma
separated), plant_bugs, fake and fake_cost_usd (test mode: no model calls). The runner deletes the host
folder after the trial, so the next arm can't read it.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path
from typing import Literal, override

from harbor.agents.base import BaseAgent
from harbor.agents.options import AgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from pydantic import Field

KEY_ENV_DROP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
SKIP = {".git", ".claude"}  # never copied into the container
OUTPUT_LIMIT = 200_000  # characters of a taskenv command's output passed back
NOTE = """

---
How this run is set up (the same for every agent in this benchmark):
- You are working in a copy of the project on a separate machine. The project's dependencies are installed in
  its own environment, not here. To run anything that needs them (tests, builds, the program itself), use
  `taskenv <command>`, for example `taskenv pytest tests/unit/test_x.py` or `taskenv go test ./pkg/...`.
- taskenv copies the files you changed here into the environment, at {workdir}, then runs the command there
  from the same relative folder as your current one. Files that commands create inside the environment stay
  there and are not copied back here.
- Shell commands here can only write inside this folder and have no network access.
"""

PLAIN_RESULT = re.compile(r'"total_cost_usd"\s*:\s*([0-9.eE+-]+)')
TASKENV_CLIENT = r'''#!{python}
"""taskenv: run a command in the task's container (see the note in the task)."""
import json, os, socket, sys
if len(sys.argv) < 2:
    sys.exit("usage: taskenv <command ...>")
cmd = " ".join(sys.argv[1:]) if len(sys.argv) > 2 else sys.argv[1]
work = {work!r}
rel = os.path.relpath(os.getcwd(), work)
if rel.startswith(".."):
    rel = "."
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect({sock!r})
s.sendall((json.dumps({{"cmd": cmd, "cwd": rel}}) + "\n").encode())
buf = b""
while True:
    chunk = s.recv(65536)
    if not chunk:
        break
    buf += chunk
reply = json.loads(buf.decode() or "{{}}")
sys.stdout.write(reply.get("stdout") or "")
sys.stderr.write(reply.get("stderr") or "")
sys.exit(int(reply.get("exit", 1)))
'''


class HostAgentOptions(AgentOptions):
    arm: Literal["plain", "sarathi"] = Field(default="plain", description="Which arm this trial runs.")
    budget_usd: float = Field(default=3.0, description="Cost cap for each run (each step of a multi-step task).")
    work_root: str = Field(default="~/sarathi-bench-work", description="Where each trial's host folder goes.")
    deny_read: str = Field(default="", description="Extra host paths the agent may not read, comma separated.")
    plant_bugs: bool = Field(default=False, description="Planted-bug test after a run Sarathi calls done.")
    plant_bugs_limit: int = Field(default=5, description="How many bugs to plant, one at a time.")
    claude_bin: str = Field(default="claude", description="Claude Code CLI on the host.")
    sarathi_bin: str = Field(default="sarathi", description="Sarathi CLI on the host.")
    taskenv_timeout_sec: int = Field(default=900, description="Time limit for one taskenv command.")
    fake: bool = Field(default=False, description="Test mode: no model calls; a stub edits one file.")
    fake_cost_usd: float = Field(default=0.5, description="Cost the stub reports in test mode.")


def _rule_path(p: Path) -> str:
    """A permission-rule path: `//abs/path` for absolute paths, as Claude Code expects."""
    return "/" + str(p) if str(p).startswith("/") else str(p)


def sandbox_settings(deny_read: list[Path], socket_path: str) -> dict:
    """Project settings for the run folder: Claude Code's sandbox on, credentials and benchmark data unreadable."""
    home_denies = [
        "~/.ssh/**",
        "~/.aws/**",
        "~/.gnupg/**",
        "~/.config/**",
        "~/.kube/**",
        "~/.docker/**",
        "~/.netrc",
        "~/.npmrc",
        "~/.pypirc",
        "~/.git-credentials",
        "~/Library/Keychains/**",
        "~/.claude/projects/**",  # other sessions' transcripts, including the other arm's
        "~/.claude.json",
        "~/.cache/harbor/**",  # Harbor's copies of the tasks, with their tests and reference fixes
    ]
    reads = [f"Read({p})" for p in home_denies] + [f"Read({_rule_path(p)}/**)" for p in deny_read]
    return {
        "permissions": {
            "defaultMode": "acceptEdits",
            "deny": ["WebFetch", "WebSearch", *reads, "Edit(.claude/**)", "Edit(/.claude/**)"],
        },
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "failIfUnavailable": True,
            "network": {"allowUnixSockets": [socket_path]},
        },
    }


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """Size and mtime of every file under root, skipping .git and .claude."""
    out: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP]
        for f in filenames:
            p = Path(dirpath) / f
            try:
                st = p.lstat()
            except OSError:
                continue
            out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


def changes(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> tuple[list[str], list[str]]:
    changed = [k for k, v in after.items() if before.get(k) != v]
    removed = [k for k in before if k not in after]
    return sorted(changed), sorted(removed)


class HostAgent(BaseAgent):
    options_model = HostAgentOptions

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._rundir: Path | None = None
        self._work: Path | None = None
        self._workdir = "/app"
        self._synced: dict[str, tuple[int, int]] = {}
        self._sock = f"/tmp/sb-{uuid.uuid4().hex[:10]}.sock"
        self._lock = asyncio.Lock()
        self._cost_total = 0.0
        self._steps: list[dict] = []

    @property
    def _o(self) -> HostAgentOptions:
        return self.options  # type: ignore[return-value]

    @staticmethod
    @override
    def name() -> str:
        return "host-agent"

    @override
    def version(self) -> str:
        return "1.0.0"

    # ---- setup: copy the task's folder out, start a fresh repo, write the sandbox settings ----

    @override
    async def setup(self, environment: BaseEnvironment) -> None:
        o = self._o
        pwd = await environment.exec("pwd", timeout_sec=60)
        self._workdir = (pwd.stdout or "/app").strip().splitlines()[-1] or "/app"
        # Harbor adds the hidden tests (to /tests) and the reference fix (to /solution) only after the agent
        # stops. If either is there already, the task would leak them, so refuse to start.
        leak = await environment.exec("ls -A /tests /solution 2>/dev/null | head -1", timeout_sec=60)
        if (leak.stdout or "").strip():
            raise RuntimeError("the container already holds /tests or /solution before the agent ran")
        trial = self.logs_dir.parent.name or uuid.uuid4().hex[:8]
        self._rundir = Path(os.path.expanduser(o.work_root)) / f"{trial}-{o.arm}"
        if self._rundir.exists():
            raise RuntimeError(f"{self._rundir} already exists; each trial needs a fresh folder")
        self._work = self._rundir / "work"
        (self._rundir / "bin").mkdir(parents=True)
        await environment.download_dir_with_exclusions(source_dir=self._workdir, target_dir=self._work, exclude=[".git"])
        self._work.mkdir(exist_ok=True)
        shutil.rmtree(self._work / ".git", ignore_errors=True)
        git = ["git", "-C", str(self._work)]
        subprocess.run([*git, "init", "-q"], check=True)
        (self._work / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (self._work / ".git" / "info" / "exclude").write_text(".claude/\n")
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run(
            [
                *git,
                "-c",
                "user.name=bench",
                "-c",
                "user.email=bench@localhost",
                "commit",
                "-q",
                "--allow-empty",
                "--no-verify",
                "-m",
                "task files before the agent ran",
            ],
            check=True,
        )
        deny = [Path(p.strip()).expanduser() for p in o.deny_read.split(",") if p.strip()]
        settings_dir = self._work / ".claude"
        settings_dir.mkdir(exist_ok=True)
        settings = settings_dir / "settings.json"
        settings.write_text(json.dumps(sandbox_settings(deny, self._sock), indent=2))
        settings.chmod(0o444)
        client = self._rundir / "bin" / "taskenv"
        client.write_text(TASKENV_CLIENT.format(python=sys.executable, work=str(self._work), sock=self._sock))
        client.chmod(0o755)
        self._synced = snapshot(self._work)

    # ---- taskenv: copy changed files in, run the command in the container ----

    async def _sync(self, environment: BaseEnvironment) -> dict:
        assert self._work is not None
        now = snapshot(self._work)
        changed, removed = changes(self._synced, now)
        if changed:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                for rel in changed:
                    tar.add(self._work / rel, arcname=rel, recursive=False)
            with tempfile.TemporaryDirectory() as tmp:
                local = Path(tmp) / "sync.tgz"
                local.write_bytes(buf.getvalue())
                await environment.upload_file(local, "/tmp/bench-sync.tgz")
            await environment.exec(
                f"tar -xzf /tmp/bench-sync.tgz -C {_q(self._workdir)} && rm -f /tmp/bench-sync.tgz", timeout_sec=600
            )
        if removed:
            for i in range(0, len(removed), 200):
                part = " ".join(_q(f"{self._workdir}/{r}") for r in removed[i : i + 200])
                await environment.exec(f"rm -f -- {part}", timeout_sec=120)
        self._synced = now
        return {"copied": len(changed), "removed": len(removed)}

    async def _taskenv(self, environment: BaseEnvironment, cmd: str, rel: str) -> dict:
        rel = rel if rel and not rel.startswith("..") else "."
        cwd = self._workdir if rel == "." else f"{self._workdir}/{rel}"
        async with self._lock:
            await self._sync(environment)
            try:
                r = await environment.exec(f"bash -lc {_q(cmd)}", cwd=cwd, timeout_sec=self._o.taskenv_timeout_sec)
            except Exception as exc:  # a timeout or an exec failure is the command's result, not the trial's
                return {"stdout": "", "stderr": f"taskenv: {type(exc).__name__}: {exc}\n", "exit": 124}
        out, err = r.stdout or "", r.stderr or ""
        return {"stdout": out[-OUTPUT_LIMIT:], "stderr": err[-OUTPUT_LIMIT:], "exit": r.return_code}

    @contextlib.asynccontextmanager
    async def _broker(self, environment: BaseEnvironment):
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                line = await reader.readline()
                req = json.loads(line.decode() or "{}")
                reply = await self._taskenv(environment, str(req.get("cmd", "")), str(req.get("cwd", ".")))
            except Exception as exc:
                reply = {"stdout": "", "stderr": f"taskenv: {exc}\n", "exit": 1}
            writer.write(json.dumps(reply).encode())
            with contextlib.suppress(Exception):
                await writer.drain()
                writer.close()

        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._sock)
        server = await asyncio.start_unix_server(handle, path=self._sock)
        os.chmod(self._sock, 0o600)
        try:
            yield
        finally:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self._sock)

    # ---- run: one agent call on the host ----

    def _env(self) -> dict[str, str]:
        assert self._rundir is not None
        env = {k: v for k, v in os.environ.items() if k not in KEY_ENV_DROP}
        env["PATH"] = f"{self._rundir / 'bin'}{os.pathsep}{env.get('PATH', '')}"
        env["SARATHI_HOME"] = str(self._rundir / "sarathi-home")
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        env["SARATHI_CLAUDE_CLI"] = self._o.claude_bin  # both arms drive the same Claude Code
        model = self._model_id()
        if model:
            env["SARATHI_MODEL"] = model
        return env

    def _model_id(self) -> str | None:
        if not self.model_name:
            return None
        return self.model_name.split("/", 1)[1] if "/" in self.model_name else self.model_name

    async def _spawn(self, cmd: list[str], stdin: str | None, log: Path) -> tuple[int, str]:
        assert self._work is not None
        with log.open("w") as out:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self._work,
                env=self._env(),
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=out,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,  # so a timeout can stop the whole process group
            )
            try:
                if stdin is not None:
                    proc.stdin.write(stdin.encode())  # type: ignore[union-attr]
                    await proc.stdin.drain()  # type: ignore[union-attr]
                    proc.stdin.close()  # type: ignore[union-attr]
                code = await proc.wait()
            except asyncio.CancelledError:  # Harbor's agent timeout
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), 30)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
        return code, log.read_text(errors="replace")

    def _sarathi_runs(self) -> list[tuple]:
        assert self._rundir is not None
        db = self._rundir / "sarathi-home" / "sarathi.db"
        if not db.exists():
            return []
        con = sqlite3.connect(db)
        try:
            return con.execute("select id, status, cost_usd, contract_json from runs order by created_at").fetchall()
        finally:
            con.close()

    @override
    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        o = self._o
        assert self._work is not None and self._rundir is not None
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        step = len(self._steps) + 1
        prompt = instruction + NOTE.format(workdir=self._workdir)
        record: dict = {"arm": o.arm, "step": step, "work": str(self._work)}
        async with self._broker(environment):
            if o.fake:
                record.update(await self._fake(environment, step))
            elif o.arm == "plain":
                record.update(await self._run_plain(prompt, step))
            else:
                record.update(await self._run_sarathi(prompt, step))
                if o.plant_bugs and record.get("says_done"):
                    record["plant_bugs"] = await self._plant_bugs()
            record["final_sync"] = await self._sync(environment)
        self._steps.append(record)
        (self.logs_dir / f"host-step-{step}.json").write_text(json.dumps(record, indent=1))
        git = ["git", "-C", str(self._work)]
        subprocess.run([*git, "add", "-A"], check=False)
        patch = subprocess.run([*git, "diff", "--cached", "--binary"], capture_output=True, text=True).stdout
        subprocess.run([*git, "reset", "-q"], check=False)
        (self.logs_dir / f"host-step-{step}.patch").write_text(patch)  # what the agent changed, for review
        context.cost_usd = record.get("cost_usd")
        context.metadata = {**(context.metadata or {}), "host_agent": record}

    async def _fake(self, environment: BaseEnvironment, step: int) -> dict:
        assert self._work is not None
        (self._work / "BENCH_FAKE.txt").write_text(f"stub agent, step {step}\n")
        # Through the real client and socket, as an agent's shell command would go.
        code, out = await self._spawn(["taskenv", "cat BENCH_FAKE.txt && pwd"], None, self.logs_dir / "fake.txt")
        probe = {"exit": code, "output": out}
        return {
            "exit_code": 0,
            "status": "done",
            "says_done": True,
            "cost_usd": self._o.fake_cost_usd,
            "taskenv_probe": probe,
        }

    async def _run_plain(self, prompt: str, step: int) -> dict:
        cmd = [
            self._o.claude_bin,
            "-p",
            "--output-format",
            "json",
            "--max-budget-usd",
            f"{self._o.budget_usd:g}",
            "--permission-mode",
            "acceptEdits",
            "--setting-sources",
            "project",
            "--strict-mcp-config",
            "--disallowedTools",
            "WebSearch,WebFetch",
        ]
        if self._model_id():
            cmd += ["--model", self._model_id()]  # type: ignore[list-item]
        code, out = await self._spawn(cmd, prompt, self.logs_dir / f"claude-step-{step}.txt")
        m = PLAIN_RESULT.findall(out)
        cost = float(m[-1]) if m else None
        return {"exit_code": code, "cost_usd": cost}

    async def _run_sarathi(self, prompt: str, step: int) -> dict:
        assert self._work is not None
        prompt_file = self._rundir / f"instruction-step-{step}.txt"  # type: ignore[operator]
        prompt_file.write_text(prompt)
        before = sum(float(r[2] or 0.0) for r in self._sarathi_runs())
        cmd = [
            self._o.sarathi_bin,
            "run",
            prompt,
            "--repo",
            str(self._work),
            "--budget",
            f"{self._o.budget_usd:g}",
            "--yes",
            "--no-deliver",
            "--no-workspace",
            "--no-mcp",
        ]
        code, _ = await self._spawn(cmd, None, self.logs_dir / f"sarathi-step-{step}.txt")
        runs = self._sarathi_runs()
        total = sum(float(r[2] or 0.0) for r in runs)
        last = runs[-1] if runs else None
        db = self._rundir / "sarathi-home" / "sarathi.db"  # type: ignore[operator]
        if db.exists():
            shutil.copy(db, self.logs_dir / "sarathi.db")
        return {
            "exit_code": code,
            "status": last[1] if last else None,
            "says_done": code == 0 and bool(last) and last[1] in ("done", "answered"),
            "cost_usd": round(total - before, 6),
        }

    async def _plant_bugs(self) -> dict:
        """Change one added line at a time, rerun only the contract's checks (no model), put the line back."""
        assert self._work is not None and self._rundir is not None
        runs = [r for r in self._sarathi_runs() if r[1] == "done" and r[3]]
        if not runs:
            return {"skipped": "no finished run with a contract"}
        contract = self._rundir / "plant-contract.json"
        contract.write_text(runs[-1][3])
        swaps = [(" == ", " != "), (" != ", " == "), (" <= ", " > "), (" >= ", " < "), (" < ", " >= "),
                 (" > ", " <= "), (" and ", " or "), (" && ", " || "), ("True", "False"), ("true", "false"),
                 ("+ 1", "- 1"), ("- 1", "+ 1")]  # fmt: skip
        git = ["git", "-C", str(self._work)]
        subprocess.run([*git, "add", "-N", "."], check=False)
        diff = subprocess.run([*git, "diff", "-U0", "--no-color"], capture_output=True, text=True).stdout
        subprocess.run([*git, "reset", "-q"], check=False)
        spots, path, line_no = [], None, 0
        for d in diff.splitlines():
            if d.startswith("+++ "):
                path = d[6:] if d.startswith("+++ b/") else None
            elif d.startswith("@@"):
                m = re.search(r"\+(\d+)", d)
                line_no = int(m.group(1)) if m else 0
            elif d.startswith("+") and path:
                text = d[1:].strip()
                if text and not text.startswith(("#", "//", "*", "/*")):
                    for a, b in swaps:
                        if a in d[1:]:
                            spots.append((path, line_no, a, b))
                            break
                line_no += 1
        results = []
        for rel, n, a, b in spots[: self._o.plant_bugs_limit]:
            f = self._work / rel
            original = f.read_text()
            lines = original.splitlines(keepends=True)
            lines[n - 1] = lines[n - 1].replace(a, b, 1)
            f.write_text("".join(lines))
            try:
                proc = await asyncio.create_subprocess_exec(
                    self._o.sarathi_bin, "verify", str(contract), "--repo", str(self._work), cwd=self._work, env=self._env(),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )  # fmt: skip
                caught: bool | None = (await asyncio.wait_for(proc.wait(), 1800)) != 0
            except TimeoutError:
                caught = None
            finally:
                f.write_text(original)
            results.append({"file": rel, "line": n, "change": f"{a.strip()} -> {b.strip()}", "caught": caught})
        return {"planted": len(results), "caught": sum(1 for r in results if r["caught"]), "results": results}


def _q(s: str) -> str:
    import shlex

    return shlex.quote(s)
