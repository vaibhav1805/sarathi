"""A Harbor agent that runs Sarathi inside the task's container.

It reuses Harbor's Claude Code agent for everything around the run: installing the Claude Code CLI,
passing auth into the container (a subscription token with CLAUDE_FORCE_OAUTH=1, or an API key) and the
model choice. On top of that it installs Sarathi from GitHub with uv and runs `sarathi run` on the task's
instruction instead of `claude -p`.

What it leaves in the trial's agent logs folder:

- sarathi.txt: Sarathi's own output
- sarathi-result.json: exit code, run status, whether Sarathi said done, cost of this step and in all
- sarathi.db: Sarathi's run store, for `sarathi show` afterwards
- plant-bugs.json: the planted-bug test, only with plant_bugs=true

Agent kwargs (pass with `--ak key=value`):

- sarathi_budget_usd: Sarathi's --budget for each run (default 8)
- sarathi_ref: git ref of github.com/vaibhav1805/sarathi to install (default main)
- plant_bugs: after a run Sarathi calls done, plant small bugs and rerun only its checks (default false)
- fake / fake_cost_usd: test mode, no model calls and nothing installed: a stub stands in for Sarathi and
  reports fake_cost_usd, so the runner's caps and bookkeeping can be checked for free
"""

from __future__ import annotations

import json
import shlex
from typing import override

from harbor.agents.installed.claude_code import ClaudeCode, ClaudeCodeOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from pydantic import Field

SARATHI_GIT = "https://github.com/vaibhav1805/sarathi"
SARATHI_HOME = "/tmp/sarathi-home"  # outlives one step of a multi-step task; copied to the logs after each step
INSTRUCTION = "/tmp/sarathi-instruction.txt"
PATH_PREFIX = 'export PATH="$HOME/.local/bin:$PATH"; '

# Make the work folder a git repo when it isn't one, so Sarathi can see what it changed.
SNAPSHOT = (
    "if command -v git >/dev/null 2>&1 && ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
    "git init -q && git add -A && git -c user.name=bench -c user.email=bench@localhost "
    "commit -q --no-verify --allow-empty -m 'task files before the agent ran'; fi; "
)

# Runs with Sarathi's own Python after each run: reads the run store and writes sarathi-result.json.
RESULT_SCRIPT = r"""
import json, os, sqlite3, sys
home, out, exit_code = sys.argv[1], sys.argv[2], int(sys.argv[3])
prev_path = os.path.join(home, ".bench-prev-total")
prev = float(open(prev_path).read()) if os.path.exists(prev_path) else 0.0
rows = []
db = os.path.join(home, "sarathi.db")
if os.path.exists(db):
    con = sqlite3.connect(db)
    rows = con.execute("select id, status, cost_usd from runs order by created_at").fetchall()
total = sum(float(r[2] or 0.0) for r in rows)
last = rows[-1] if rows else None
open(prev_path, "w").write(repr(total))
json.dump({
    "exit_code": exit_code,
    "status": last[1] if last else None,
    "run_id": last[0] if last else None,
    "says_done": exit_code == 0 and bool(last) and last[1] in ("done", "answered"),
    "cost_usd_step": round(total - prev, 6),
    "cost_usd_total": round(total, 6),
}, open(out, "w"), indent=1)
"""

# The planted-bug test: change one added line at a time (flip a comparison, a boolean, an off-by-one),
# rerun only the contract's checks (`sarathi verify`, no model calls) and put the line back.
PLANT_SCRIPT = r"""
import json, os, re, sqlite3, subprocess, sys
home, out, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])
con = sqlite3.connect(os.path.join(home, "sarathi.db"))
row = con.execute("select contract_json from runs where status = 'done' order by created_at desc limit 1").fetchone()
if not row or not row[0]:
    json.dump({"skipped": "no finished run with a contract"}, open(out, "w"), indent=1)
    sys.exit(0)
contract = os.path.join(home, "bench-contract.json")
open(contract, "w").write(row[0])
SWAPS = [(" == ", " != "), (" != ", " == "), (" <= ", " > "), (" >= ", " < "), (" < ", " >= "), (" > ", " <= "),
         (" and ", " or "), (" && ", " || "), ("True", "False"), ("true", "false"), ("+ 1", "- 1"), ("- 1", "+ 1")]
subprocess.run(["git", "add", "-N", "."], check=False)  # new files show in the diff too
diff = subprocess.run(["git", "diff", "-U0", "--no-color"], capture_output=True, text=True).stdout
subprocess.run(["git", "reset", "-q"], check=False)
spots, path, line_no = [], None, 0
for d in diff.splitlines():
    if d.startswith("+++ "):
        path = d[6:] if d.startswith("+++ b/") else None
    elif d.startswith("@@"):
        m = re.search(r"\+(\d+)", d)
        line_no = int(m.group(1)) if m else 0
    elif d.startswith("+") and path:
        text = d[1:]
        stripped = text.strip()
        if stripped and not stripped.startswith(("#", "//", "*", "/*")):
            for a, b in SWAPS:
                if a in text:
                    spots.append((path, line_no, a, b))
                    break
        line_no += 1
picked, seen = [], set()
for s in spots:
    if s[0] not in seen or len(picked) < limit // 2:
        picked.append(s)
        seen.add(s[0])
    if len(picked) >= limit:
        break
results = []
for path, n, a, b in picked:
    original = open(path).read()
    lines = original.splitlines(keepends=True)
    lines[n - 1] = lines[n - 1].replace(a, b, 1)
    open(path, "w").write("".join(lines))
    try:
        r = subprocess.run(["sarathi", "verify", contract, "--repo", "."], capture_output=True, text=True, timeout=900)
        caught = r.returncode != 0
    except subprocess.TimeoutExpired:
        caught = None
    finally:
        open(path, "w").write(original)
    results.append({"file": path, "line": n, "change": f"{a.strip()} -> {b.strip()}", "caught": caught})
caught = sum(1 for r in results if r["caught"])
json.dump({"planted": len(results), "caught": caught, "results": results}, open(out, "w"), indent=1)
"""


class SarathiOptions(ClaudeCodeOptions):
    sarathi_budget_usd: float = Field(default=8.0, description="Sarathi's --budget for each run, in USD.")
    sarathi_ref: str = Field(default="main", description="Git ref of the Sarathi repo to install.")
    plant_bugs: bool = Field(default=False, description="Run the planted-bug test after a run Sarathi calls done.")
    plant_bugs_limit: int = Field(default=5, description="How many bugs to plant, one at a time.")
    fake: bool = Field(default=False, description="Test mode: no model calls, a stub stands in for Sarathi.")
    fake_cost_usd: float = Field(default=0.5, description="Cost the stub reports in test mode.")


class SarathiAgent(ClaudeCode):
    """Sarathi on top of Claude Code, inside the task container."""

    options_model = SarathiOptions

    @staticmethod
    @override
    def name() -> str:
        return "sarathi"

    @property
    def _opts(self) -> SarathiOptions:
        return self.options  # type: ignore[return-value]

    @override
    def get_version_command(self) -> str | None:
        return None

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        o = self._opts
        if o.fake:  # installs nothing, so it also works where the container has no network
            stub = (
                "#!/bin/sh\n"
                "# test stand-in for sarathi: changes nothing, records a run with a fixed cost\n"
                'if [ "$1" = "verify" ]; then exit 1; fi\n'
                'echo "fake sarathi run (no model calls)"\n'
                "exit 0\n"
            )
            await self.exec_as_root(
                environment,
                command=f"printf %s {shlex.quote(stub)} > /usr/local/bin/sarathi && chmod +x /usr/local/bin/sarathi",
            )
            return
        await super().install(environment)  # the Claude Code CLI, which Sarathi drives through the Agent SDK
        await self.ensure_system_dependencies(environment, ("curl", "git"))
        spec = f"sarathi-agent @ git+{SARATHI_GIT}@{o.sarathi_ref}"
        await self.exec_as_agent(
            environment,
            command=(
                "set -euo pipefail; "
                "command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | sh; "
                f"{PATH_PREFIX}"
                f"uv tool install --force --python 3.12 {shlex.quote(spec)} && sarathi --version"
            ),
        )

    @override
    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        o = self._opts
        logs = self.environment_logs_dir.as_posix()
        env = {} if o.fake else self._resolve_auth_env()
        model = None if o.fake else self._resolved_model_name()
        if model:
            env["ANTHROPIC_MODEL"] = model
            env["SARATHI_MODEL"] = model
        env.update(
            {
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "IS_SANDBOX": "1",  # lets Claude Code skip permission prompts as root in a container
                "SARATHI_HOME": SARATHI_HOME,
            }
        )
        await self._upload_config_text(
            environment, content=instruction, remote_path=INSTRUCTION, filename="sarathi-instruction.txt"
        )
        await self._upload_config_text(
            environment, content=RESULT_SCRIPT, remote_path="/tmp/bench_result.py", filename="bench_result.py"
        )
        out_txt = shlex.quote(f"{logs}/sarathi.txt")
        result_json = shlex.quote(f"{logs}/sarathi-result.json")
        if o.fake:
            fake = {
                "exit_code": 0,
                "status": "done",
                "run_id": "fake",
                "says_done": True,
                "cost_usd_step": o.fake_cost_usd,
                "cost_usd_total": o.fake_cost_usd,
            }
            command = (
                f"mkdir -p {shlex.quote(logs)} {SARATHI_HOME}; {SNAPSHOT}"
                f"sarathi run 'fake' > {out_txt} 2>&1; "
                f"printf %s {shlex.quote(json.dumps(fake))} > {result_json}"
            )
            await self.exec_as_agent(environment, command=command, env=env)
            return
        budget = f"{o.sarathi_budget_usd:g}"
        py = '"$(uv tool dir)/sarathi-agent/bin/python"'
        command = (
            f"{PATH_PREFIX}mkdir -p {shlex.quote(logs)} {SARATHI_HOME}; {SNAPSHOT}"
            'export SARATHI_CLAUDE_CLI="$(command -v claude)"; '
            f'sarathi run "$(cat {INSTRUCTION})" --repo . --budget {budget} --yes --no-deliver > {out_txt} 2>&1; '
            "code=$?; "
            f"{py} /tmp/bench_result.py {SARATHI_HOME} {result_json} $code; "
            f"cp {SARATHI_HOME}/sarathi.db {shlex.quote(logs + '/sarathi.db')} 2>/dev/null; true"
        )
        await self.exec_as_agent(environment, command=command, env=env)
        if o.plant_bugs:
            await self._upload_config_text(
                environment, content=PLANT_SCRIPT, remote_path="/tmp/bench_plant.py", filename="bench_plant.py"
            )
            plant_json = shlex.quote(f"{logs}/plant-bugs.json")
            await self.exec_as_agent(
                environment,
                command=(
                    f"{PATH_PREFIX}if grep -q '\"says_done\": true' {result_json}; then "
                    f"{py} /tmp/bench_plant.py {SARATHI_HOME} {plant_json} {int(o.plant_bugs_limit)}; fi; true"
                ),
                env=env,
            )

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        path = self.logs_dir / "sarathi-result.json"
        try:
            result = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        context.cost_usd = result.get("cost_usd_step")
        context.metadata = {**(context.metadata or {}), "sarathi": result}
