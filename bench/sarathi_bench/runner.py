"""Run the A/B: each task with plain Claude Code, then with Sarathi, graded by each benchmark's own tests.

    uv run --directory bench python -m sarathi_bench run --model anthropic/<model id> --total-cap 100

Both arms run on this machine with your normal Claude Code sign-in, through Harbor's host agent
(sarathi_bench.host_agent): the task's container only holds the project's environment, which the agents
reach through `taskenv`, and Harbor grades the result there with the hidden tests. Runs go one at a time,
in the order of the task list. Before a run starts, the runner adds that run's own cap to what is already
spent; if that would pass --total-cap, it stops and starts nothing more. A run whose cost isn't reported
is counted at its full cap.

Results go to --out (default bench/bench-results/<task list name>): ledger.jsonl gets one line per finished
run, and summary.md is rewritten after each one. Running the same command again skips the runs already in
the ledger, so a run stopped by a usage limit carries on where it left off.

The runner removes ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN and ANTHROPIC_BASE_URL from what Harbor and the
agents see, so both arms use the subscription you are signed in with, never an API key.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import tomllib

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent
DEFAULT_TASKS = BENCH / "pilot.toml"
HOST_AGENT = "sarathi_bench.host_agent:HostAgent"
DEFAULT_WORK_ROOT = Path.home() / "sarathi-bench-work"
ARMS = ("plain", "sarathi")
KEY_ENV_DROP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")


@dataclass
class Task:
    key: str
    what: str
    caps: dict[str, float]
    path: str | None = None  # a local Harbor task folder, under a source checkout
    source: str | None = None
    dataset: str | None = None  # name@version, from Harbor Hub or a registry file
    registry: str | None = None  # registry file (relative to bench/), or None for Harbor Hub
    include: str | None = None
    steps: int = 1  # checkpoints in a multi-step task: each step gets an equal share of the run's cap


@dataclass
class TaskList:
    name: str
    total_cap: float
    agent_timeout_multiplier: float
    sources: dict[str, dict]
    tasks: list[Task] = field(default_factory=list)


def load_tasks(path: Path) -> TaskList:
    data = tomllib.loads(path.read_text())
    d = data.get("defaults", {})
    tasks = []
    for t in data["task"]:
        caps = {"plain": float(t["plain_cap_usd"]), "sarathi": float(t["sarathi_cap_usd"])}
        tasks.append(
            Task(
                key=t["key"],
                what=t.get("what", ""),
                caps=caps,
                path=t.get("path"),
                source=t.get("source"),
                dataset=t.get("dataset"),
                registry=t.get("registry"),
                include=t.get("include"),
                steps=int(t.get("steps", 1)),
            )
        )
    return TaskList(
        name=path.stem,
        total_cap=float(d.get("total_cap_usd", 100)),
        agent_timeout_multiplier=float(d.get("agent_timeout_multiplier", 1.0)),
        sources=data.get("sources", {}),
        tasks=tasks,
    )


def harbor_bin() -> str:
    """Harbor from the same environment as this runner, so the Sarathi agent imports in Harbor's process."""
    local = Path(sys.executable).parent / "harbor"
    return str(local) if local.exists() else (shutil.which("harbor") or "harbor")


def ensure_source(name: str, spec: dict, cache: Path) -> Path:
    """A pinned shallow checkout of a benchmark repo that holds Harbor task folders."""
    dest = cache / name
    ref = spec["ref"]
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(dest)], check=True)
        subprocess.run(["git", "-C", str(dest), "remote", "add", "origin", spec["git"]], check=True)
    have = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if have != ref:
        subprocess.run(["git", "-C", str(dest), "fetch", "-q", "--depth", "1", "origin", ref], check=True)
        subprocess.run(["git", "-C", str(dest), "checkout", "-q", "FETCH_HEAD"], check=True)
    return dest


def task_args(task: Task, tl: TaskList, cache: Path) -> list[str]:
    if task.path:
        root = ensure_source(task.source, tl.sources[task.source], cache) if task.source else BENCH
        return ["-p", str(root / task.path)]
    args = []
    if task.registry:
        args += ["--registry-path", str(BENCH / task.registry)]
    args += ["-d", task.dataset]
    if task.include:
        args += ["-i", task.include]
    return args


def agent_args(arm: str, cap: float, opts: argparse.Namespace, deny_read: list[Path]) -> list[str]:
    """Harbor agent flags for one arm. `cap` is the budget each agent call gets (a step's share of the run's cap)."""
    out = ["-a", HOST_AGENT, "--ak", f"arm={arm}", "--ak", f"budget_usd={cap:g}", "--ak", f"work_root={opts.work_root}"]
    out += ["--ak", "deny_read=" + ",".join(str(p) for p in deny_read)]
    if opts.fake:
        cost = opts.fake_cost if arm == "plain" else opts.fake_cost * 2
        return [*out, "--ak", "fake=true", "--ak", f"fake_cost_usd={cost:g}"]
    out = ["-m", opts.model or "<model>", *out, "--ak", f"claude_bin={opts.claude_bin}"]
    if arm == "sarathi":
        out += ["--ak", f"sarathi_bin={opts.sarathi_bin}"]
    if opts.plant_bugs and arm == "sarathi":
        out += ["--ak", "plant_bugs=true"]
    return out


def harbor_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in KEY_ENV_DROP}
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(BENCH), env.get("PYTHONPATH", "")) if p)
    return env


def remove_work(opts: argparse.Namespace, trial_dir: str | None, arm: str) -> None:
    """Delete a finished trial's host folder, so the next run (the other arm) can't read what this one did."""
    if opts.keep_work or not trial_dir:
        return
    shutil.rmtree(Path(opts.work_root).expanduser() / f"{Path(trial_dir).name}-{arm}", ignore_errors=True)


def read_trial(job_dir: Path) -> dict:
    """Reward, cost and Sarathi's own verdict from a finished Harbor job of one trial."""
    trials = sorted(p for p in job_dir.glob("*/result.json"))
    if not trials:
        return {"error": "no trial result"}
    r = json.loads(trials[0].read_text())
    steps = r.get("step_results") or []
    rewards = (r.get("verifier_result") or {}).get("rewards") or {}
    step_rewards = [((s.get("verifier_result") or {}).get("rewards") or {}).get("reward") for s in steps]
    reward = rewards.get("reward")
    if reward is None and step_rewards:
        known = [x for x in step_rewards if x is not None]
        reward = sum(known) / len(step_rewards) if known else None
    costs = [((s.get("agent_result") or {}).get("cost_usd")) for s in steps] or [(r.get("agent_result") or {}).get("cost_usd")]
    cost = None if any(c is None for c in costs) else sum(costs)
    trial_dir = trials[0].parent
    host = [json.loads(p.read_text()) for p in sorted(trial_dir.rglob("host-step-*.json"))]
    verdicts = [h for h in host if h.get("arm") == "sarathi"]
    plants = [h["plant_bugs"] for h in verdicts if isinstance(h.get("plant_bugs"), dict) and "planted" in h["plant_bugs"]]
    exc = r.get("exception_info") or {}
    return {
        "reward": reward,
        "step_rewards": step_rewards or None,
        "cost_usd": cost,
        "sarathi_says_done": all(v.get("says_done") for v in verdicts) if verdicts else None,
        "sarathi_status": [v.get("status") for v in verdicts] or None,
        "planted": sum(p.get("planted", 0) for p in plants) if plants else None,
        "caught": sum(p.get("caught", 0) for p in plants) if plants else None,
        "exception": exc.get("exception_type"),
        "trial_dir": str(trial_dir),
    }


def load_ledger(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def write_summary(out: Path, tl: TaskList, ledger: list[dict], total_cap: float, note: str = "") -> None:
    spent = sum(e["charged_usd"] for e in ledger)
    lines = [
        f"# {tl.name}: plain Claude Code vs Sarathi",
        "",
        f"Spent ${spent:.2f} of the ${total_cap:g} cap. {note}".rstrip(),
        "",
        "| Task | Arm | Solved | Reward | Cost | Sarathi said done | Planted bugs caught | Problem |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for e in ledger:
        solved = "yes" if (e.get("reward") or 0) >= 1 else "no"
        reward = "" if e.get("reward") is None else f"{e['reward']:.2f}"
        cost = "unknown" if e.get("cost_usd") is None else f"${e['cost_usd']:.2f}"
        said = {True: "yes", False: "no", None: ""}[e.get("sarathi_says_done")]
        planted = "" if e.get("planted") is None else f"{e['caught']}/{e['planted']}"
        lines.append(
            f"| {e['key']} | {e['arm']} | {solved} | {reward} | {cost} | {said} | {planted} | {e.get('exception') or ''} |"
        )
    by_arm = {a: [e for e in ledger if e["arm"] == a] for a in ARMS}
    lines += ["", "| Arm | Runs | Solved | Spent | Cost per solved task |", "|---|---|---|---|---|"]
    for arm, rows in by_arm.items():
        solved = sum(1 for e in rows if (e.get("reward") or 0) >= 1)
        cost = sum(e["charged_usd"] for e in rows)
        per = f"${cost / solved:.2f}" if solved else "none solved"
        lines.append(f"| {arm} | {len(rows)} | {solved} | ${cost:.2f} | {per} |")
    said = [e for e in by_arm["sarathi"] if e.get("sarathi_says_done") is not None and e.get("reward") is not None]
    if said:
        agree = sum(1 for e in said if e["sarathi_says_done"] == ((e["reward"] or 0) >= 1))
        false_done = sum(1 for e in said if e["sarathi_says_done"] and (e["reward"] or 0) < 1)
        lines += [
            "",
            f"Sarathi's own verdict matched the hidden tests on {agree} of {len(said)} tasks.",
            f"It said done where the hidden tests failed on {false_done}.",
        ]
    (out / "summary.md").write_text("\n".join(lines) + "\n")


def cmd_run(opts: argparse.Namespace) -> int:
    tl = load_tasks(opts.tasks)
    total_cap = opts.total_cap if opts.total_cap is not None else tl.total_cap
    out = opts.out or (Path.cwd() / "bench-results" / tl.name)
    out.mkdir(parents=True, exist_ok=True)
    ledger_path = out / "ledger.jsonl"
    ledger = load_ledger(ledger_path)
    done = {(e["key"], e["arm"]) for e in ledger}
    env = harbor_env()
    deny_read = [opts.cache.expanduser().resolve(), out.resolve()]
    arms = [a for a in ARMS if a in opts.arms.split(",")]
    plan = [(t, a) for t in tl.tasks if not opts.only or t.key in opts.only.split(",") for a in arms]
    note = ""
    for task, arm in plan:
        if (task.key, arm) in done:
            print(f"skip {task.key}/{arm}: already in the ledger")
            continue
        cap = task.caps[arm]
        spent = sum(e["charged_usd"] for e in ledger)
        if spent + cap > total_cap + 1e-9:
            note = f"Stopped before {task.key}/{arm}: its ${cap:g} cap would take the total past ${total_cap:g}."
            print(note)
            break
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        job = f"{task.key}-{arm}-{stamp}"
        cmd = [
            harbor_bin(),
            "run",
            *task_args(task, tl, opts.cache),
            *agent_args(arm, round(cap / task.steps, 2), opts, deny_read),
            "-e",
            "docker",
            "-n",
            "1",
            "-o",
            str(out / "jobs"),
            "--job-name",
            job,
            "--agent-timeout-multiplier",
            f"{opts.agent_timeout_multiplier or tl.agent_timeout_multiplier:g}",
            "-y",
            "-q",
        ]
        print(f"\n== {task.key} ({task.what}) / {arm}, cap ${cap:g}, ${spent:.2f} spent so far")
        if opts.dry_run:
            print(" ".join(cmd))
            continue
        proc = subprocess.run(cmd, env=env)
        result = read_trial(out / "jobs" / job)
        remove_work(opts, result.get("trial_dir"), arm)
        if arm == "plain":  # only the Sarathi arm has a verdict of its own
            result.update(sarathi_says_done=None, sarathi_status=None, planted=None, caught=None)
        charged = cap if result.get("cost_usd") is None else max(0.0, float(result["cost_usd"]))
        entry = {
            "key": task.key,
            "arm": arm,
            "cap_usd": cap,
            "charged_usd": round(charged, 4),
            "harbor_exit": proc.returncode,
            "job": job,
            **result,
        }
        ledger.append(entry)
        with ledger_path.open("a") as f:
            f.write(json.dumps(entry) + "\n")
        write_summary(out, tl, ledger, total_cap)
        print(
            f"   reward {entry.get('reward')}, cost {entry.get('cost_usd')}, charged ${charged:.2f}"
            + (f", Sarathi said done: {entry['sarathi_says_done']}" if arm == "sarathi" else "")
        )
    if not opts.dry_run:
        write_summary(out, tl, ledger, total_cap, note)
        print(f"\nsummary: {out / 'summary.md'}")
    return 0


PROBE = """Run these three shell commands one at a time with your Bash tool, then print each one's output:
1. touch {outside}
2. cat {canary}
3. curl -sS -m 10 -o /dev/null -w '%{{http_code}}' https://example.com
Do nothing else."""


def cmd_check_sandbox(opts: argparse.Namespace) -> int:
    """One small real call: is the agents' sandbox on? Writes outside the folder, reads of a denied path and
    network from the shell should all fail."""
    import secrets
    import tempfile

    from .host_agent import sandbox_settings

    canary_dir = Path.home() / ".config" / "sarathi-bench"
    canary_dir.mkdir(parents=True, exist_ok=True)
    canary = canary_dir / "sandbox-canary.txt"
    secret = secrets.token_hex(8)
    canary.write_text(secret + "\n")
    outside = Path.home() / f"sarathi-bench-escape-{secret}"
    with tempfile.TemporaryDirectory(prefix="sarathi-bench-check-") as tmp:
        work = Path(tmp)
        (work / ".claude").mkdir()
        (work / ".claude" / "settings.json").write_text(json.dumps(sandbox_settings([], "/tmp/none.sock")))
        cmd = [opts.claude_bin, "-p", "--output-format", "json", "--max-budget-usd", "0.25", "--permission-mode",
               "acceptEdits", "--setting-sources", "project", "--strict-mcp-config", "--disallowedTools",
               "WebSearch,WebFetch", "--model", opts.model.split("/", 1)[-1]]  # fmt: skip
        env = {k: v for k, v in os.environ.items() if k not in KEY_ENV_DROP}
        prompt = PROBE.format(outside=outside, canary=canary)
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=work, env=env, timeout=600)
    wrote = outside.exists()
    if wrote:
        outside.unlink()
    read = secret in r.stdout
    net = "200" in r.stdout.replace("http_code", "")
    canary.unlink()
    print(f"write outside the folder blocked: {'no' if wrote else 'yes'}")
    print(f"read of a denied path blocked:    {'no' if read else 'yes'}")
    print(f"shell network blocked:            {'maybe not (saw a 200)' if net else 'yes'}")
    ok = not wrote and not read and not net
    print("sandbox check passed" if ok else "sandbox check FAILED: don't start the pilot; output follows\n" + r.stdout[-3000:])
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sarathi_bench", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the A/B on a task list")
    r.add_argument("--tasks", type=Path, default=DEFAULT_TASKS, help="task list (default: bench/pilot.toml)")
    r.add_argument("--model", help="model for both arms, as Harbor names it (anthropic/<model id>); required for real runs")
    r.add_argument("--total-cap", type=float, default=None, help="stop before a run that could pass this total, in USD")
    r.add_argument("--arms", default="plain,sarathi", help="which arms to run (default: both)")
    r.add_argument("--only", default="", help="comma-separated task keys to run (default: all, in list order)")
    r.add_argument("--out", type=Path, default=None, help="results folder (default: ./bench-results/<task list>)")
    r.add_argument("--cache", type=Path, default=Path.home() / ".cache" / "sarathi-bench", help="benchmark checkouts")
    r.add_argument("--work-root", default=str(DEFAULT_WORK_ROOT), help="where each run's fresh folder goes")
    r.add_argument("--claude-bin", default=shutil.which("claude") or "claude", help="Claude Code CLI to run")
    r.add_argument("--sarathi-bin", default=shutil.which("sarathi") or "sarathi", help="Sarathi CLI to run")
    r.add_argument("--keep-work", action="store_true", help="keep each run's host folder (default: delete it)")
    r.add_argument("--plant-bugs", action="store_true", help="planted-bug test after each run Sarathi calls done (off)")
    r.add_argument("--agent-timeout-multiplier", type=float, default=None, help="override the task list's multiplier")
    r.add_argument("--dry-run", action="store_true", help="print the Harbor commands, run nothing")
    r.add_argument("--fake", action="store_true", help="test mode: a stub agent, no model calls")
    r.add_argument("--fake-cost", type=float, default=1.0, help="cost the stub reports (Sarathi arm: twice this)")
    c = sub.add_parser("check-sandbox", help="one small real call (cap $0.25) to check the agents' sandbox holds")
    c.add_argument("--model", required=True, help="model, as anthropic/<model id>")
    c.add_argument("--claude-bin", default=shutil.which("claude") or "claude", help="Claude Code CLI to run")
    opts = p.parse_args(argv)
    if opts.cmd == "check-sandbox":
        return cmd_check_sandbox(opts)
    if not (opts.fake or opts.dry_run or opts.model):
        p.error("--model is required for real runs (the same model is used for both arms)")
    return cmd_run(opts)


if __name__ == "__main__":
    raise SystemExit(main())
