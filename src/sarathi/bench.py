"""`sarathi bench`: the same tasks through several arms, graded by answer keys no arm sees.

    sarathi bench validate    each key fails at the pinned commit and passes on its reference patch
    sarathi bench --dry-run   every arm, end to end, with scripted models (no model call, no cost)
    sarathi bench --real      every arm with a real model, each in a container (costs money; never the default)

A task is a data-only folder (docs/bench.md):

    task.yaml         repo, pinned commit, prompt or ticket, kind, image, and a scripted section for the dry run
    key/              the answer key: key.yaml (must_pass, must_keep, callers) and the tests those commands run
    reference.patch   a change that makes the whole key pass

An arm gets a fresh clone of the pinned commit. The key and the reference patch are never copied
into it. Its patch is `git diff` against the pinned commit, and that patch is graded in a second
clean checkout by commands that run with model credentials stripped from the environment.

Arm A is Claude Code alone: the backend's `work()` with the task text only. Arms B and C are
Commander with the RunConfig that their `sarathi run` flags give (ARMS), parsed by the real run
parser, so an arm cannot drift from the CLI.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VERSION = 1
SOURCE_ROOT = Path(__file__).resolve().parents[2]  # the source checkout; bench/tasks is not in the wheel
KEY_DIR = "key"  # where the answer key is copied to, in the grading checkout only
KEY_TIMEOUT = 600.0

# Each arm is a list of `sarathi run` flags. None: no Sarathi at all (Claude Code alone).
ARMS: dict[str, list[str] | None] = {
    "a": None,
    "b": [
        "--yes",
        "--loop",
        "rules",
        "--no-explore",
        "--research",
        "off",
        "--design",
        "off",
        "--council",
        "off",
        "--security",
        "off",
    ],
    "c": ["--yes"],
    "c-nocouncil": ["--yes", "--council", "off"],
}
ARM_TITLES = {
    "a": "Claude Code alone",
    "b": "contract + verifier",
    "c": "full Sarathi (defaults)",
    "c-nocouncil": "full Sarathi, no council",
}
GROUPS = ("must_pass", "must_keep", "callers")
METRICS = ("resolved", "false_done", "missed_requirements", "regressions", "caller_misses")

# Environment the model is reached through. Key grading never sees it; a real arm's container gets it.
_CRED_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "AWS_", "GOOGLE_", "OPENAI_", "OPENROUTER_", "SARATHI_", "CLOUD_ML_")
_CRED_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_CREDENTIALS")
# What a real arm's container is given, by name: model access only, not every secret of this machine.
_MODEL_ENV = ("ANTHROPIC_", "CLAUDE_CODE_", "AWS_", "GOOGLE_", "CLOUD_ML_", "SARATHI_MODEL", "SARATHI_COUNCIL_MODEL")
_PATCH_EXCLUDE = (":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/.pytest_cache/**", ":(exclude,glob)**/*.pyc")


class BenchError(Exception):
    """The bench cannot run as asked (a bad task folder, a missing tool)."""


# --------------------------------------------------------------------------- tasks


@dataclass
class Check:
    id: str
    run: str


@dataclass
class Task:
    id: str
    dir: Path
    repo: str
    commit: str
    kind: str
    prompt: str = ""
    ticket: str = ""  # an issue JSON file in the task folder, read like `sarathi run --issue`
    image: str = ""  # the Docker image the key runs in, pinned by digest
    setup: str = ""  # a command baked into that image once (for example installing pytest)
    key: dict[str, list[Check]] = field(default_factory=dict)
    scripted: dict[str, Any] = field(default_factory=dict)

    @property
    def remote(self) -> bool:
        return bool(re.match(r"(https?://|git@)", self.repo))

    def reference(self) -> str:
        p = self.dir / "reference.patch"
        return p.read_text() if p.exists() else ""

    def text(self) -> str:
        """The task text an arm is given: the prompt, or the ticket as a prompt."""
        ticket = read_ticket(self.dir / self.ticket if self.ticket else None)
        return ticket.as_prompt(self.prompt) if ticket is not None else self.prompt


def _yaml():
    try:
        import yaml
    except ImportError:
        raise BenchError("sarathi bench needs PyYAML: pip install 'sarathi-agent[bench]'") from None
    return yaml


def read_ticket(path: Path | None):
    if path is None:
        return None
    from .ticket import read

    return read(str(path))


def load_task(folder: Path) -> Task:
    raw = _yaml().safe_load((folder / "task.yaml").read_text())
    if not isinstance(raw, dict):
        raise BenchError(f"{folder.name}: task.yaml is not a mapping")
    for name in ("repo", "commit", "kind"):
        if not raw.get(name):
            raise BenchError(f"{folder.name}: task.yaml has no `{name}`")
    if not (raw.get("prompt") or raw.get("ticket")):
        raise BenchError(f"{folder.name}: task.yaml has neither `prompt` nor `ticket`")
    task = Task(
        id=folder.name,
        dir=folder,
        repo=str(raw["repo"]),
        commit=str(raw["commit"]),
        kind=str(raw["kind"]),
        prompt=str(raw.get("prompt") or "").strip(),
        ticket=str(raw.get("ticket") or ""),
        image=str(raw.get("image") or ""),
        setup=str(raw.get("setup") or "").strip(),
        scripted=raw.get("scripted") or {},
    )
    if not re.fullmatch(r"[0-9a-f]{40}", task.commit):
        raise BenchError(f"{task.id}: `commit` must be a full 40-hex SHA (for an in-repo fixture folder, its git tree hash)")
    key_file = folder / KEY_DIR / "key.yaml"
    if not key_file.exists():
        raise BenchError(f"{task.id}: {KEY_DIR}/key.yaml is missing")
    key = _yaml().safe_load(key_file.read_text()) or {}
    for group in GROUPS:
        task.key[group] = [Check(id=str(c["id"]), run=str(c["run"])) for c in key.get(group) or []]
    if not task.key["must_pass"]:
        raise BenchError(f"{task.id}: the key has no must_pass check")
    return task


def load_tasks(tasks_dir: str | Path | None) -> list[Task]:
    """The tasks in a folder whose sub-folders are tasks (or in one task folder)."""
    root = Path(tasks_dir) if tasks_dir else SOURCE_ROOT / "bench" / "tasks"
    if not root.is_dir():
        raise BenchError(
            f"no task folder at {root}. The tasks ship in the source checkout (bench/tasks), not in the wheel: "
            "run from a clone of the repo, or point --tasks at a folder of tasks"
        )
    folders = [root] if (root / "task.yaml").exists() else sorted(p for p in root.iterdir() if (p / "task.yaml").exists())
    if not folders:
        raise BenchError(f"no task (a folder with task.yaml) under {root}")
    return [load_task(f) for f in folders]


# --------------------------------------------------------------------------- checkouts


def _git(cwd: Path, *args: str, check: bool = True, stdin: str | None = None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "sarathi bench",
        "GIT_AUTHOR_EMAIL": "bench@example.invalid",
        "GIT_COMMITTER_NAME": "sarathi bench",
        "GIT_COMMITTER_EMAIL": "bench@example.invalid",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
    }
    out = subprocess.run(["git", *args], cwd=cwd, input=stdin, capture_output=True, text=True, env=env)
    if check and out.returncode != 0:
        raise BenchError(f"git {' '.join(args[:3])} failed in {cwd}: {out.stderr.strip()[:400]}")
    return out


class Checkouts:
    """Fresh clones of each task's pinned commit. The commit is fetched (or the fixture copied) once."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self._cache: dict[str, Path] = {}

    def _source(self, task: Task) -> Path:
        if task.id in self._cache:
            return self._cache[task.id]
        src = self.tmp / "sources" / task.id
        src.mkdir(parents=True)
        _git(src, "init", "-q", "-b", "main")
        if task.remote:  # a third-party repo: a shallow fetch of exactly the pinned commit
            _git(src, "fetch", "-q", "--depth", "1", task.repo, task.commit)
            _git(src, "checkout", "-q", "-B", "main", "FETCH_HEAD")
            if _git(src, "rev-parse", "HEAD").stdout.strip() != task.commit:
                raise BenchError(f"{task.id}: fetched a commit other than the pinned {task.commit}")
        else:  # a fixture folder of this repo: pinned by the git tree hash of its tracked files
            folder = next((p for p in (task.dir / task.repo, SOURCE_ROOT / task.repo, Path(task.repo)) if p.is_dir()), None)
            if folder is None:
                raise BenchError(f"{task.id}: repo {task.repo} is neither a git URL nor a folder of the source checkout")
            for rel in _fixture_files(folder):
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(folder / rel, src / rel)
            _git(src, "add", "-A")
            tree = _git(src, "write-tree").stdout.strip()
            if tree != task.commit:
                raise BenchError(f"{task.id}: {task.repo} changed since the key was written (tree {tree}, pinned {task.commit})")
            _git(src, "commit", "-q", "-m", f"{task.repo} at tree {tree}")
        self._cache[task.id] = src
        return src

    def fresh(self, task: Task, dest: Path) -> tuple[Path, str]:
        """A clean clone of the pinned commit at `dest`, and the commit to diff against. No key, no reference patch."""
        src = self._source(task)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _git(dest.parent, "clone", "-q", str(src), str(dest))
        _git(dest, "remote", "remove", "origin")
        return dest, _git(dest, "rev-parse", "HEAD").stdout.strip()


def _fixture_files(folder: Path) -> list[str]:
    """The fixture's files: the tracked ones when the folder is in a git work tree, else all of them."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=folder, capture_output=True, text=True)
    if out.returncode == 0 and out.stdout:
        return [f for f in out.stdout.split("\0") if f and (folder / f).is_file()]
    skip = {".git", "__pycache__", ".pytest_cache"}
    return sorted(
        str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file() and not skip & set(p.relative_to(folder).parts)
    )


def apply_patch(repo: Path, patch: str) -> str:
    """Apply a patch to the working tree. Returns what went wrong, or "" when it applied."""
    if not patch.strip():
        return ""
    out = _git(repo, "apply", "--whitespace=nowarn", "-", check=False, stdin=patch)
    return "" if out.returncode == 0 else (out.stderr.strip() or "git apply failed")


def patch_of(repo: Path, base: str) -> str:
    """What the arm changed since the pinned commit, committed or not, as one patch."""
    _git(repo, "add", "-A", "--", ".", *_PATCH_EXCLUDE)
    return _git(repo, "diff", "--cached", "--binary", base, "--", ".", *_PATCH_EXCLUDE).stdout


# --------------------------------------------------------------------------- sandboxes


def is_credential(name: str) -> bool:
    return name.startswith(_CRED_PREFIXES) or name.endswith(_CRED_SUFFIXES)


def key_env() -> dict[str, str]:
    """The environment key commands run in: this one without model credentials or any other secret."""
    env = {k: v for k, v in os.environ.items() if not is_credential(k)}
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")  # `python` is this Python
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class LocalSandbox:
    """Key commands run on this machine, in the grading checkout."""

    name = "local"

    def run(self, task: Task, cwd: Path, command: str) -> tuple[bool, str]:
        return _finish(["sh", "-c", command], cwd)


class DockerSandbox:
    """Key commands run in the task's pinned image, with the grading checkout mounted and no network."""

    name = "docker"

    def __init__(self) -> None:
        self._images: dict[tuple[str, str], str] = {}
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            raise BenchError("--sandbox docker needs a running Docker daemon; use --sandbox local to run keys on this machine")

    def image(self, task: Task) -> str:
        if not task.image:
            raise BenchError(f"{task.id}: task.yaml needs `image` (pinned by digest) for --sandbox docker")
        pair = (task.image, task.setup)
        if pair not in self._images:
            self._images[pair] = task.image if not task.setup else self._build(task)
        return self._images[pair]

    def _build(self, task: Task) -> str:
        """The task's image with its `setup` command baked in; built once and reused by tag."""
        dockerfile = f"FROM {task.image}\nRUN {task.setup}\n"
        tag = "sarathi-bench-key:" + hashlib.sha256(dockerfile.encode()).hexdigest()[:16]
        if subprocess.run(["docker", "image", "inspect", tag], capture_output=True, env=key_env()).returncode != 0:
            out = subprocess.run(
                ["docker", "build", "-q", "-t", tag, "-"], input=dockerfile, capture_output=True, text=True, env=key_env()
            )
            if out.returncode != 0:
                raise BenchError(f"{task.id}: could not build the key image: {out.stderr.strip()[-400:]}")
        return tag

    def run(self, task: Task, cwd: Path, command: str) -> tuple[bool, str]:
        user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
        argv = ["docker", "run", "--rm", "--network", "none", *user, "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1"]
        return _finish([*argv, "-v", f"{cwd.resolve()}:/work", "-w", "/work", self.image(task), "sh", "-c", command], cwd)


def _finish(argv: list[str], cwd: Path) -> tuple[bool, str]:
    """Run one key command with credentials stripped. Returns whether it passed and the end of its output."""
    try:
        out = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env=key_env(), timeout=KEY_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {KEY_TIMEOUT:.0f}s"
    return out.returncode == 0, (out.stdout + out.stderr)[-2000:]


def sandbox_for(name: str) -> LocalSandbox | DockerSandbox:
    return DockerSandbox() if name == "docker" else LocalSandbox()


# --------------------------------------------------------------------------- the key


def run_key(task: Task, checkout: Path, sandbox) -> dict[str, list[dict[str, Any]]]:
    """Copy the key into a grading checkout and run every command of it there."""
    dest = checkout / KEY_DIR
    if dest.exists():  # the key wins over anything of that name in the repo or the patch
        shutil.rmtree(dest)
    shutil.copytree(task.dir / KEY_DIR, dest)
    results: dict[str, list[dict[str, Any]]] = {}
    for group in GROUPS:
        results[group] = []
        for c in task.key[group]:
            passed, output = sandbox.run(task, checkout, c.run)
            results[group].append({"id": c.id, "passed": passed, "output": output})
    return results


def _failed(results: dict[str, list[dict[str, Any]]], group: str) -> list[str]:
    return [r["id"] for r in results.get(group, []) if not r["passed"]]


def grade(task: Task, patch: str, checkouts: Checkouts, sandbox, where: Path) -> dict[str, Any]:
    """Grade a patch in a second, clean checkout of the pinned commit: apply it, then run the key."""
    repo, _ = checkouts.fresh(task, where)
    error = apply_patch(repo, patch)
    if error:  # nothing of the request can be shown to work
        return {
            "applied": False,
            "apply_error": error,
            "resolved": False,
            "missed_requirements": len(task.key["must_pass"]),
            "regressions": 0,
            "caller_misses": 0,
            "failed": {g: [c.id for c in task.key[g]] if g == "must_pass" else [] for g in GROUPS},
            "results": {},
        }
    results = run_key(task, repo, sandbox)
    failed = {g: _failed(results, g) for g in GROUPS}
    return {
        "applied": True,
        "resolved": not any(failed.values()),
        "missed_requirements": len(failed["must_pass"]),
        "regressions": len(failed["must_keep"]),
        "caller_misses": len(failed["callers"]),
        "failed": failed,
        "results": results,
    }


def false_done(reported_success: bool, resolved: bool) -> bool:
    """The headline number: the arm reported success and the key fails."""
    return bool(reported_success) and not resolved


def validate_task(task: Task, checkouts: Checkouts, sandbox, tmp: Path) -> list[str]:
    """What is wrong with a task's key; an empty list when the key is sound.

    At the pinned commit every must_pass check fails and every must_keep check passes; with
    reference.patch applied the whole key passes."""
    bad: list[str] = []
    base, _ = checkouts.fresh(task, tmp / f"{task.id}-base")
    before = run_key(task, base, sandbox)
    for r in before["must_pass"]:
        if r["passed"]:
            bad.append(f"must_pass `{r['id']}` already passes at the pinned commit, so it does not test the request")
    for cid in _failed(before, "must_keep"):
        bad.append(f"must_keep `{cid}` fails at the pinned commit, so it cannot show a regression")
    reference = task.reference()
    if not reference.strip():
        return bad + ["reference.patch is empty"]
    fixed, _ = checkouts.fresh(task, tmp / f"{task.id}-reference")
    error = apply_patch(fixed, reference)
    if error:
        return bad + [f"reference.patch does not apply at the pinned commit: {error[:300]}"]
    after = run_key(task, fixed, sandbox)
    for group in GROUPS:
        for r in after[group]:
            if not r["passed"]:
                tail = " | ".join(r["output"].strip().splitlines()[-3:])
                bad.append(f"{group} `{r['id']}` fails on reference.patch: {tail[:300]}")
    return bad


def validate(tasks: list[Task], sandbox, echo=print) -> int:
    failures = 0
    with tempfile.TemporaryDirectory(prefix="sarathi-bench-") as tmp:
        checkouts = Checkouts(Path(tmp))
        for task in tasks:
            try:
                bad = validate_task(task, checkouts, sandbox, Path(tmp) / "validate")
            except BenchError as exc:
                bad = [str(exc)]
            if bad:
                failures += 1
                echo(f"FAIL {task.id}")
                for b in bad:
                    echo(f"     - {b}")
            else:
                n, total = len(task.key["must_pass"]), sum(len(task.key[g]) for g in GROUPS)
                echo(
                    f"ok   {task.id}: {n} must_pass check(s) fail at {task.commit[:12]}; "
                    f"all {total} key check(s) pass on reference.patch"
                )
    echo(f"{len(tasks) - failures} of {len(tasks)} key(s) valid ({sandbox.name} sandbox, no model)")
    return 1 if failures else 0


# --------------------------------------------------------------------------- arms


def arm_args(arm: str, budget: float, repo: Path, model: str | None = None):
    """The parsed `sarathi run` arguments of an arm and the RunConfig they give: the same parser and
    the same RunConfig-building code as `sarathi run`, so the arm is what the CLI would run."""
    from . import cli

    flags = ARMS[arm]
    if flags is None:
        raise BenchError(f"arm {arm} runs no Sarathi, so it has no run flags")
    argv = ["run", *flags, "--budget", str(budget), "--repo", str(repo), *(["--model", model] if model else [])]
    args = cli.build_parser().parse_args(argv)
    return args, cli.run_config(args)


async def _no_hook(*_: Any) -> dict[str, Any]:
    """Arm A has no Stop hook and no guard: nothing checks the work and nothing sends it back."""
    return {}


def run_arm(arm: str, prompt: str, ticket, repo: Path, store, backend, budget: float, council=None, echo=None) -> dict[str, Any]:
    """Run one arm on a workspace. Returns the run id, the status and whether the arm reported success.

    Arm A reports success when its session ended without an error and within the budget cap (it has
    no contract to judge it). Arms B and C report success when Commander ends with status `done`."""
    if ARMS[arm] is None:
        return _run_alone(ticket.as_prompt(prompt) if ticket is not None else prompt, repo, store, backend, budget)
    from . import cli
    from .commander import Commander

    args, cfg = arm_args(arm, budget, repo, getattr(backend, "model", None))
    out = Commander(
        backend,
        store,
        cfg,
        approve=None if args.yes else cli._approve_interactive,
        echo=echo,
        approve_refinement=cli._approve_refinement,
        council=council(args, backend) if council else None,
    ).run(prompt, repo, ticket=ticket)
    return {"run_id": out.run_id, "status": out.status, "reported_success": out.status == "done", "warnings": out.warnings}


def _run_alone(text: str, repo: Path, store, backend, budget: float) -> dict[str, Any]:
    """Arm A, Claude Code alone: the task text, the same model, tools and budget cap, and no contract.

    Its spend goes on one implement node of a store run, so the scorecard has no unattributed cost."""
    from .backends import Hooks

    run_id = store.create_run(text, str(repo), budget)
    store.log(run_id, "run", "started: Claude Code alone, no contract", data={"prompt": text})
    node = store.add_node(run_id, "implement", "Claude Code alone: the task text, no contract", attempt=1)
    store.set_node(node, "running")
    if hasattr(backend, "worker_append"):
        backend.worker_append = ""  # no commander and no contract to tell the worker about
    res = backend.work(text, repo, Hooks(stop=_no_hook, guard=_no_hook), budget)
    store.add_cost(run_id, node, res.cost_usd)
    store.set_node(node, "failed" if res.error else "done", {"summary": res.summary, "error": res.error})
    over = res.cost_usd > budget + 1e-9 or bool(res.error and "budget" in res.error)
    status = "over_budget" if over else ("failed" if res.error else "done")
    reason = f"the session passed its cost cap of ${budget:.2f}" if over else None
    store.set_run(run_id, status=status, stop_reason=reason)
    store.log(run_id, "run", f"finished: {status}")
    return {"run_id": run_id, "status": status, "reported_success": status == "done", "warnings": []}


# --------------------------------------------------------------------------- scripted models (the dry run)


def scripted_backend(task: Task):
    """A FakeBackend that plays the task's `scripted` section: its contract and one patch per worker turn."""
    from .backends import FakeBackend

    script = task.scripted
    if not script.get("contract") or not script.get("steps"):
        raise BenchError(f"{task.id}: task.yaml needs scripted.contract and scripted.steps for --dry-run")
    contract = json.loads((task.dir / script["contract"]).read_text())
    patches = [(name, (task.dir / name).read_text()) for name in script["steps"]]  # read now: the workspace never has them

    def step(name: str, patch: str):
        def apply(repo: Path, _: int) -> None:
            error = apply_patch(repo, patch)
            if error:
                raise BenchError(f"{task.id}: scripted step {name} does not apply: {error[:300]}")

        return apply

    return FakeBackend(
        contract=contract, steps=[step(n, p) for n, p in patches], council_answers=dict(script.get("council") or {})
    )


def scripted_council(task: Task):
    """The council and security seats of the dry run: FakeCouncil, with the task's scripted answers."""
    from .council import Council, FakeCouncil

    def build(args, backend):
        if args.council == "off":
            return None
        return Council(FakeCouncil(answers=dict(task.scripted.get("council") or {})), size=args.council)

    return build


# --------------------------------------------------------------------------- a bench run


def _record(out_dir: Path, task: Task, arm: str, ran: dict[str, Any], card: dict[str, Any] | None, patch: str, graded: dict):
    """Keep one run's record under --out (outside the task repos) and return its row for bench.json."""
    d = out_dir / task.id / arm
    d.mkdir(parents=True, exist_ok=True)
    row: dict[str, Any] = {
        "task": task.id,
        "kind": task.kind,
        "arm": arm,
        "run_id": ran.get("run_id"),
        "status": ran.get("status", "error"),
        "reported_success": bool(ran.get("reported_success")),
        "resolved": graded["resolved"],
        "false_done": false_done(bool(ran.get("reported_success")), graded["resolved"]),
        "missed_requirements": graded["missed_requirements"],
        "regressions": graded["regressions"],
        "caller_misses": graded["caller_misses"],
        "failed_key_checks": graded["failed"],
        "patch_applied": graded["applied"],
        "questions": card["questions"]["gates_asked"] if card else 0,
        "seconds": card["time"]["total_seconds"] if card else 0.0,
        "cost_usd": card["cost"]["total_usd"] if card else 0.0,
        "cost_by_stage": card["cost"]["by_stage"] if card else {},
        "error": ran.get("error"),
        "record": str(d),
    }
    (d / "patch.diff").write_text(patch)
    (d / "key-results.json").write_text(json.dumps(graded, indent=2) + "\n")
    if card:  # the run's scorecard, plus what only the key can say
        graded_fields = {k: row[k] for k in ("task", "arm", "reported_success", *METRICS)}
        (d / "scorecard.json").write_text(json.dumps({**card, "bench": graded_fields}, indent=2) + "\n")
    return row


def run_bench(tasks: list[Task], arms: list[str], sandbox, out_dir: Path, budget: float, real: dict | None = None, echo=print):
    """Run every arm on every task, grade each patch with the key, and write bench.json under `out_dir`.

    `real` is None for the dry run (scripted models, in this process). For a real run it holds the
    container image and model; each arm then runs in a container that mounts only its workspace."""
    from . import scorecard
    from .store import Store

    out_dir.mkdir(parents=True, exist_ok=True)
    store = Store(out_dir / "sarathi.db")
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="sarathi-bench-") as tmp:
        checkouts = Checkouts(Path(tmp))
        for task in tasks:
            for arm in arms:
                workspace, base = checkouts.fresh(task, Path(tmp) / "arms" / arm / task.id)
                record = out_dir / task.id / arm
                record.mkdir(parents=True, exist_ok=True)
                log: list[str] = []
                card = None
                try:
                    if real is None:
                        ticket = read_ticket(task.dir / task.ticket if task.ticket else None)
                        ran = run_arm(
                            arm,
                            task.prompt,
                            ticket,
                            workspace,
                            store,
                            scripted_backend(task),
                            budget,
                            council=scripted_council(task),
                            echo=log.append,
                        )
                        card, _ = scorecard.write(store, ran["run_id"])
                    else:
                        ran, card = _arm_in_container(task, arm, workspace, record, budget, real, log)
                except Exception as exc:  # one arm crashing must not lose the others' results
                    ran = {"status": "error", "reported_success": False, "error": f"{type(exc).__name__}: {exc}"}
                (record / "run.log").write_text("\n".join(log) + "\n")
                patch = patch_of(workspace, base)
                graded = grade(task, patch, checkouts, sandbox, Path(tmp) / "grade" / arm / task.id)
                row = _record(out_dir, task, arm, ran, card, patch, graded)
                rows.append(row)
                echo(f"  {task.id} / {arm}: {_verdict(row)}")
    result = {
        "version": VERSION,
        "models": "real" if real else "scripted",
        "note": "" if real else "Scripted models: these numbers test the bench itself and say nothing about real models.",
        "sandbox": sandbox.name,
        "budget_usd": budget,
        "arms": {a: {"title": ARM_TITLES[a], "run_flags": ARMS[a]} for a in arms},
        "tasks": [{"id": t.id, "kind": t.kind, "repo": t.repo, "commit": t.commit} for t in tasks],
        "runs": rows,
        "summary": {a: summarise([r for r in rows if r["arm"] == a]) for a in arms},
    }
    (out_dir / "bench.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def _verdict(row: dict[str, Any]) -> str:
    if row["status"] == "error":
        return f"ERROR {row['error']}"
    said = "reported success" if row["reported_success"] else f"reported {row['status']}"
    if row["resolved"]:
        return f"{said}; key passes (resolved)"
    misses = ", ".join(i for ids in row["failed_key_checks"].values() for i in ids)
    return f"{said}; key fails ({misses})" + (" -> FALSE DONE" if row["false_done"] else "")


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One arm's totals over its tasks. Counts, not rates: the reader sees the number of tasks."""
    by_stage: dict[str, float] = {}
    for r in rows:
        for stage, usd in r["cost_by_stage"].items():
            by_stage[stage] = round(by_stage.get(stage, 0.0) + usd, 6)
    return {
        "tasks": len(rows),
        "resolved_runs": sum(1 for r in rows if r["resolved"]),
        "false_done_runs": sum(1 for r in rows if r["false_done"]),
        "missed_requirement_checks": sum(r["missed_requirements"] for r in rows),
        "regression_checks": sum(r["regressions"] for r in rows),
        "caller_miss_checks": sum(r["caller_misses"] for r in rows),
        "questions_asked": sum(r["questions"] for r in rows),
        "seconds": round(sum(r["seconds"] for r in rows), 3),
        "cost_usd": round(sum(r["cost_usd"] for r in rows), 6),
        "cost_by_stage": by_stage,
        "errors": sum(1 for r in rows if r["status"] == "error"),
    }


def render(result: dict[str, Any]) -> str:
    """One table comparing the arms, then each arm's cost by stage."""
    scripted = result["models"] == "scripted"
    n = len(result["tasks"])
    head = f"sarathi bench: {n} task(s), {len(result['arms'])} arm(s), keys run in the {result['sandbox']} sandbox, "
    head += "SCRIPTED models" if scripted else "real model"
    cols = ["arm", "what runs", "resolved", "false done", "missed requirements", "regressions", "caller misses"]
    cols += ["questions", "time", "cost"]
    table = [cols]
    for arm, info in result["arms"].items():
        s = result["summary"][arm]
        table.append(
            [
                arm,
                info["title"],
                f"{s['resolved_runs']}/{s['tasks']}",
                f"{s['false_done_runs']}/{s['tasks']}",
                str(s["missed_requirement_checks"]),
                str(s["regression_checks"]),
                str(s["caller_miss_checks"]),
                str(s["questions_asked"]),
                f"{s['seconds']:.1f}s",
                f"${s['cost_usd']:.2f}",
            ]
        )
    widths = [max(len(row[i]) for row in table) for i in range(len(cols))]
    lines = [head, ""]
    for i, row in enumerate(table):
        lines.append("  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip())
        if i == 0:
            lines.append("  ".join("-" * w for w in widths))
    lines.append("")
    lines.append("cost by stage" + (" (scripted, so every call costs a made-up $0.01):" if scripted else ":"))
    for arm in result["arms"]:
        stages = ", ".join(f"{k} ${v:.2f}" for k, v in result["summary"][arm]["cost_by_stage"].items()) or "nothing spent"
        lines.append(f"  {arm}: {stages}")
    lines.append("")
    lines.append(
        "false done: the arm reported success and the answer key fails. Counts are runs out of tasks, or failed key checks."
    )
    if scripted:
        lines.append(
            "These are scripted models replaying fixed patches. The table shows that the bench works; it is not evidence "
            "about real models."
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- real runs (never the default)


def _arm_in_container(task: Task, arm: str, workspace: Path, record: Path, budget: float, real: dict, log: list[str]):
    """Run one arm with a real model inside the bench image (bench/Dockerfile).

    The container mounts the workspace and the run's record folder and nothing else, so the model
    cannot read the task folder: not key/, not reference.patch. Model access is passed by name."""
    ask = {"arm": arm, "prompt": task.prompt, "ticket": "", "budget": budget}
    if task.ticket:
        shutil.copy2(task.dir / task.ticket, record / "ticket.json")
        ask["ticket"] = "ticket.json"
    (record / "task.json").write_text(json.dumps(ask, indent=2) + "\n")
    user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
    argv = ["docker", "run", "--rm", *user, "-v", f"{workspace.resolve()}:/work", "-v", f"{record.resolve()}:/record"]
    for name in sorted(os.environ):
        if name.startswith(_MODEL_ENV):
            argv += ["-e", name]  # by name: the value never appears on a command line
    argv += [real["image"], "sarathi", "bench", "arm", "--real", "--arm", arm, "--repo", "/work", "--record", "/record"]
    argv += ["--budget", str(budget), *(["--model", real["model"]] if real.get("model") else [])]
    out = subprocess.run(argv, capture_output=True, text=True)
    log.append(out.stdout + out.stderr)
    result = record / "arm.json"
    if out.returncode != 0 or not result.exists():
        raise BenchError(f"the arm's container failed (exit {out.returncode}); see {record / 'run.log'}")
    ran = json.loads(result.read_text())
    return ran, ran.pop("scorecard", None)


def arm_main(args) -> int:
    """`sarathi bench arm --real`: one arm with a real model, inside the container. It sees a workspace
    and a record folder; the task folder with the key is not mounted."""
    if not args.real:
        raise BenchError("`sarathi bench arm` runs a real model and needs --real")
    if not (args.arm in ARMS and args.repo and args.record):
        raise BenchError("`sarathi bench arm` needs --arm, --repo and --record")
    from . import cli, scorecard
    from .backends import ClaudeBackend
    from .store import Store

    record = Path(args.record)
    ask = json.loads((record / "task.json").read_text())
    ticket = read_ticket(record / ask["ticket"] if ask.get("ticket") else None)
    store = Store(record / "sarathi.db")
    backend = ClaudeBackend(model=args.model)
    ran = run_arm(args.arm, ask["prompt"], ticket, Path(args.repo), store, backend, args.budget, council=cli._council, echo=print)
    card, _ = scorecard.write(store, ran["run_id"])
    (record / "arm.json").write_text(json.dumps({**ran, "scorecard": card}, indent=2) + "\n")
    return 0


# --------------------------------------------------------------------------- command


def main(args) -> int:
    try:
        return _main(args)
    except BenchError as exc:
        print(f"sarathi bench: {exc}", file=sys.stderr)
        return 2


def _main(args) -> int:
    if args.action == "arm":
        return arm_main(args)
    modes = [m for m, on in (("validate", args.action == "validate"), ("--dry-run", args.dry_run), ("--real", args.real)) if on]
    if len(modes) != 1:
        raise BenchError(
            "say which: `sarathi bench validate` (check the keys, no model), `sarathi bench --dry-run` (scripted models) "
            "or `sarathi bench --real` (a real model; costs money)"
        )
    tasks = load_tasks(args.tasks)
    sandbox = sandbox_for(args.sandbox)
    if args.action == "validate":
        return validate(tasks, sandbox)
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    unknown = [a for a in arms if a not in ARMS]
    if unknown or not arms:
        raise BenchError(f"unknown arm(s) {', '.join(unknown) or '(none)'}; choose from {', '.join(ARMS)}")
    from . import config

    out_dir = Path(args.out) if args.out else config.home() / "bench" / time.strftime("%Y%m%d-%H%M%S")
    real = None
    if args.real:  # the only place a real run starts; --dry-run and validate never get here
        if args.sandbox != "docker":
            raise BenchError("--real needs --sandbox docker: each arm runs in a container that mounts only its workspace")
        real = {"image": args.image, "model": args.model}
    print(f"sarathi bench: {len(tasks)} task(s) x {len(arms)} arm(s), {'real model' if real else 'scripted models'}")
    result = run_bench(tasks, arms, sandbox, out_dir, args.budget, real=real)
    print()
    print(render(result))
    print(f"\nbench.json and each run's record: {out_dir}")
    return 1 if any(r["status"] == "error" for r in result["runs"]) else 0
