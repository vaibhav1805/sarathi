"""`sarathi init` and `sarathi refresh`: everything Sarathi needs, in one step.

1. Find the repos: the folder itself if it is a git repo, else every git repo
   below it (two levels by default), so a parent folder of many repos works.
2. Find crossdep, or download a pinned release from crossdep's own GitHub
   releases and check it against the release's checksums.txt.
3. Scan every repo into one crossdep database, kept under $SARATHI_HOME, never
   inside a repo. The scan is rule-based and offline. The optional model pass
   (`--docs`) adds structure docs and semantic search, and only runs when asked.
4. Check that Claude Code is installed and has model access.
5. Write $SARATHI_HOME/config.json, so `sarathi run` and the Claude Code entry
   point find the database for any repo in the workspace.
6. Let Claude Code start Sarathi: a project `.mcp.json` in the workspace folder
   by default; the global Claude Code settings only after you say yes.

Re-running is safe: each step reuses what is already there.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, Workspace, behind_upstream, fetch, home, lag_text, repo_state, workspace_dir

# The crossdep release this Sarathi version is tested with. `--crossdep-version latest` asks GitHub.
CROSSDEP_VERSION = "0.2.3"
MIN_CROSSDEP = (0, 2, 0)
CROSSDEP_REPO = "vaibhav1805/crossdep"
SPLIT_NAMES_SHOWN = 30  # names listed in the init/refresh line before "and N more"
RELEASES = f"https://github.com/{CROSSDEP_REPO}/releases/download"
SKIP = {"node_modules", ".venv", "venv", "vendor", "dist", "build", "target", "__pycache__"}
MODEL_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")

Confirm = Callable[[str], bool]


@dataclass
class Step:
    name: str
    status: str  # ok | skipped | warn | failed
    detail: str = ""

    def line(self) -> str:
        mark = {"ok": "ok  ", "skipped": "skip", "warn": "warn", "failed": "FAIL"}[self.status]
        return f"[{mark}] {self.name}: {self.detail}" if self.detail else f"[{mark}] {self.name}"


@dataclass
class Report:
    steps: list[Step] = field(default_factory=list)
    workspace: Workspace | None = None
    next_steps: list[str] = field(default_factory=list)

    def add(self, step: Step, echo: Callable[[str], None]) -> Step:
        self.steps.append(step)
        echo(step.line())
        return step

    @property
    def ok(self) -> bool:
        return not any(s.status == "failed" for s in self.steps)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "steps": [s.__dict__ for s in self.steps],
            "workspace": self.workspace.__dict__ if self.workspace else None,
            "next": self.next_steps,
        }


class SetupError(RuntimeError):
    pass


def _vs(v: tuple[int, int, int]) -> str:
    return ".".join(map(str, v))


# --------------------------------------------------------------------------- repos


def is_sarathi_checkout(path: Path) -> bool:
    """A clone of Sarathi itself (its pyproject names the sarathi-agent package)."""
    try:
        text = (path / "pyproject.toml").read_text(errors="replace")
    except OSError:
        return False
    return re.search(r'(?m)^\s*name\s*=\s*["\']sarathi-agent["\']', text) is not None


def find_repos(
    root: str | Path, depth: int = 2, exclude: list[str] | None = None, skipped: list[Path] | None = None
) -> list[Path]:
    """ROOT itself if it is a git repo; otherwise git repos up to DEPTH levels below it.

    Below ROOT, a clone of Sarathi itself is left out (the quick start clones it next to
    your code, and its examples would add fake services), and so is any repo whose folder
    name or path relative to ROOT is in EXCLUDE. Left-out repos are appended to SKIPPED.
    """
    root = Path(root).resolve()
    if (root / ".git").exists():
        return [root]
    excluded = {e.strip("/") for e in exclude or [] if e.strip("/")}
    found: list[Path] = []

    def walk(d: Path, level: int) -> None:
        if level > depth:
            return
        try:
            kids = sorted(p for p in d.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            return
        for k in kids:
            if k.name.startswith(".") or k.name in SKIP:
                continue
            if (k / ".git").exists():
                rel = k.relative_to(root).as_posix()
                if k.name in excluded or rel in excluded or is_sarathi_checkout(k):
                    if skipped is not None:
                        skipped.append(k)
                else:
                    found.append(k)
            else:
                walk(k, level + 1)

    walk(root, 1)
    return found


# --------------------------------------------------------------------------- crossdep


def parse_version(text: str) -> tuple[int, int, int] | None:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def crossdep_version(binary: str) -> str | None:
    try:
        out = subprocess.run([binary, "version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def asset_name(version: str, system: str | None = None, machine: str | None = None) -> str:
    system = (system or sys.platform).lower()
    machine = (machine or platform.machine()).lower()
    os_name = "darwin" if system.startswith("darwin") else "windows" if system.startswith(("win", "cygwin")) else "linux"
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine)
    if arch is None:
        raise SetupError(f"no crossdep release for {os_name}/{machine}; install it with `go install` and pass --crossdep")
    ext = "zip" if os_name == "windows" else "tar.gz"
    return f"crossdep_{version}_{os_name}_{arch}.{ext}"


def _fetch(url: str, timeout: float = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "sarathi-init"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (https or a file:// mirror)
        return resp.read()


def latest_crossdep(fetch: Callable[[str], bytes] = _fetch) -> str:
    try:
        tag = json.loads(fetch(f"https://api.github.com/repos/{CROSSDEP_REPO}/releases/latest")).get("tag_name", "")
    except Exception as exc:  # noqa: BLE001 - any failure means "ask for a pinned version"
        raise SetupError(f"could not ask GitHub for the latest crossdep release ({exc}); pass --crossdep-version X.Y.Z") from exc
    if not parse_version(tag):
        raise SetupError(f"unexpected release tag {tag!r}; pass --crossdep-version X.Y.Z")
    return tag.lstrip("v")


def download_crossdep(
    version: str,
    dest_dir: Path,
    base_url: str | None = None,
    fetch: Callable[[str], bytes] = _fetch,
    system: str | None = None,
    machine: str | None = None,
) -> Path:
    """Download one crossdep release archive, check its SHA-256 against the release's
    checksums.txt, and write only the `crossdep` binary from it into DEST_DIR."""
    base = (base_url or os.environ.get("SARATHI_CROSSDEP_RELEASES") or RELEASES).rstrip("/")
    asset = asset_name(version, system, machine)
    root = f"{base}/v{version}"
    try:
        sums = fetch(f"{root}/checksums.txt").decode()
        blob = fetch(f"{root}/{asset}")
    except Exception as exc:  # noqa: BLE001
        raise SetupError(f"download of crossdep {version} failed ({exc})") from exc
    want = next((ln.split()[0] for ln in sums.splitlines() if ln.split()[-1:] == [asset]), None)
    if want is None:
        raise SetupError(f"{asset} is not listed in crossdep {version}'s checksums.txt")
    got = hashlib.sha256(blob).hexdigest()
    if got != want.lower():
        raise SetupError(f"checksum mismatch for {asset}: expected {want}, got {got}; nothing was installed")
    exe = "crossdep.exe" if asset.endswith(".zip") else "crossdep"
    data = _member(blob, asset, exe)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / exe
    tmp = dest.with_name(exe + ".part")
    tmp.write_bytes(data)
    tmp.chmod(0o755)
    tmp.replace(dest)
    return dest


def _member(blob: bytes, asset: str, exe: str) -> bytes:
    """Read the binary out of the archive without extracting anything else."""
    if asset.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            names = [n for n in z.namelist() if Path(n).name == exe and not n.endswith("/")]
            if names:
                return z.read(names[0])
    else:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as t:
            for m in t.getmembers():
                if m.isfile() and Path(m.name).name == exe:
                    f = t.extractfile(m)
                    if f is not None:
                        return f.read()
    raise SetupError(f"{asset} has no {exe} in it")


def ensure_crossdep(
    cfg: Config,
    explicit: str | None = None,
    version: str = CROSSDEP_VERSION,
    download: bool = True,
    fetch: Callable[[str], bytes] = _fetch,
) -> tuple[str, str, str]:
    """Returns (binary, version text, how it was found). Order: --crossdep, PATH,
    the copy an earlier init downloaded, then a fresh download."""
    tried: list[str] = []
    candidates = [
        ("given with --crossdep", explicit),
        ("found on PATH", shutil.which("crossdep")),
        ("downloaded earlier", cfg.crossdep_bin),
        ("downloaded earlier", str(home() / "bin" / "crossdep")),
    ]
    for how, cand in candidates:
        if not cand or not Path(cand).exists():
            continue
        text = crossdep_version(cand)
        v = parse_version(text or "")
        if text is None or (v is not None and v < MIN_CROSSDEP):
            tried.append(f"{cand} does not run" if text is None else f"{cand} is {text}, older than {_vs(MIN_CROSSDEP)}")
            if how == "given with --crossdep":
                raise SetupError("; ".join(tried))
            continue
        if how == "downloaded earlier" and version != "latest" and v != parse_version(version):
            tried.append(f"{cand} is {text}, not the pinned {version}")
            continue
        return str(Path(cand).resolve()), text, how
    if not download:
        raise SetupError(
            "crossdep not found and downloads are off (--no-download). "
            + ("; ".join(tried) + ". " if tried else "")
            + "Install it (go install github.com/vaibhav1805/crossdep/cmd/crossdep@latest) and pass --crossdep PATH."
        )
    if version == "latest":
        version = latest_crossdep(fetch)
    binary = download_crossdep(version, home() / "bin", fetch=fetch)
    text = crossdep_version(str(binary))
    if text is None:
        raise SetupError(f"downloaded {binary}, but it does not run on this machine")
    return str(binary), text, f"downloaded release v{version}, checksum verified"


def scan(binary: str, roots: list[Path], db: Path, docs_dir: Path | None = None) -> dict:
    db.parent.mkdir(parents=True, exist_ok=True)
    cmd = [binary, "scan", *map(str, roots), "--db", str(db), "--json"]
    if docs_dir is not None and docs_dir.is_dir():
        cmd += ["--docs", str(docs_dir)]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if out.returncode != 0:
        raise SetupError(f"crossdep scan failed: {(out.stderr or out.stdout).strip()[:800]}")
    try:
        return json.loads(out.stdout)
    except ValueError as exc:
        raise SetupError(f"crossdep scan printed no JSON: {out.stdout[:300]}") from exc


def model_env() -> tuple[dict[str, str], str] | None:
    """Environment for crossdep's model pass, and how the model is reached; None when no model is configured."""
    env = dict(os.environ)
    llm = env.get("CROSSDEP_LLM", "")
    if llm == "command" and env.get("CROSSDEP_LLM_COMMAND"):
        return env, "CROSSDEP_LLM_COMMAND"
    if llm == "bedrock" and env.get("CROSSDEP_MODEL"):
        return env, "Amazon Bedrock (CROSSDEP_MODEL)"
    if env.get("CROSSDEP_MODEL") and any(env.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE")):
        return env, "Anthropic API (CROSSDEP_MODEL)"
    claude = os.environ.get("SARATHI_CLAUDE_CLI") or shutil.which("claude")
    if claude:
        env["CROSSDEP_LLM"] = "command"
        env["CROSSDEP_LLM_COMMAND"] = f"'{claude}' -p --max-turns 1"
        return env, "your Claude Code (claude -p)"
    return None


def model_pass(binary: str, roots: list[Path], docs_dir: Path) -> str:
    """crossdep docs + yaml: one structure doc per service, then crossdeps.yaml checked by the readers."""
    found = model_env()
    if found is None:
        raise SetupError("no model configured for crossdep's model pass (set CROSSDEP_MODEL and a key, or install Claude Code)")
    env, how = found
    docs_dir.mkdir(parents=True, exist_ok=True)
    d = subprocess.run(
        [binary, "docs", *map(str, roots), "--out", str(docs_dir)], capture_output=True, text=True, env=env, timeout=7200
    )
    if d.returncode != 0:
        raise SetupError(f"crossdep docs failed: {(d.stderr or d.stdout).strip()[-800:]}")
    check = [a for r in roots for a in ("--check", str(r))]
    y = subprocess.run([binary, "yaml", str(docs_dir), *check], capture_output=True, text=True, env=env, timeout=1800)
    if y.returncode != 0:
        raise SetupError(f"crossdep yaml failed: {(y.stderr or y.stdout).strip()[-800:]}")
    first = next((ln for ln in d.stdout.splitlines() if ln.startswith("wrote")), "docs written")
    return f"{first} (model: {how})"


# --------------------------------------------------------------------------- Claude Code


def claude_cli() -> str | None:
    return os.environ.get("SARATHI_CLAUDE_CLI") or shutil.which("claude")


def check_claude() -> list[Step]:
    steps: list[Step] = []
    cli = claude_cli()
    if cli:
        try:
            v = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            v = ""
        steps.append(Step("Claude Code", "ok" if v else "warn", f"{cli} {v}".strip()))
    else:
        steps.append(
            Step(
                "Claude Code",
                "warn",
                "not on PATH. Runs still work through the CLI bundled with the Agent SDK, "
                "but to start Sarathi from Claude Code, install it: https://code.claude.com/docs",
            )
        )
    from_env = [k for k in MODEL_ENV if os.environ.get(k)]
    if from_env:
        steps.append(Step("model access", "ok", "from " + ", ".join(from_env) + " (values are never read or stored)"))
        return steps
    if cli:
        try:
            out = subprocess.run([cli, "auth", "status", "--json"], capture_output=True, text=True, timeout=30)
            st = json.loads(out.stdout or "{}")
        except (OSError, subprocess.TimeoutExpired, ValueError):
            st = {}
        if st.get("loggedIn"):
            steps.append(Step("model access", "ok", f"Claude Code is signed in ({st.get('authMethod', 'unknown method')})"))
            return steps
    steps.append(
        Step(
            "model access",
            "warn",
            "Claude Code is not signed in and no ANTHROPIC_API_KEY or gateway is set; "
            "run `claude auth login` or see docs/model-access.md. init itself needs no model.",
        )
    )
    return steps


def mcp_command() -> list[str]:
    exe = shutil.which("sarathi")
    return [exe, "mcp"] if exe else [sys.executable, "-m", "sarathi", "mcp"]


def _git_out(folder: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True)


def _keep_out_of_git(folder: Path, name: str) -> str | None:
    """If FOLDER is a git repo, list NAME in .git/info/exclude so no commit picks it up.

    Returns a note for the report, or None when FOLDER is not a repo. Raises
    SetupError when NAME is already tracked: then the file is part of the repo.
    """
    top = _git_out(folder, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return None
    rel = (folder / name).resolve().relative_to(Path(top.stdout.strip()).resolve()).as_posix()
    if _git_out(folder, "ls-files", "--error-unmatch", "--", name).returncode == 0:
        raise SetupError(f"{name} is tracked in this repo")
    exclude = (folder / _git_out(folder, "rev-parse", "--git-path", "info/exclude").stdout.strip()).resolve()
    line = "/" + rel
    text = exclude.read_text() if exclude.exists() else ""
    if line not in text.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        sep = "\n" if text and not text.endswith("\n") else ""
        exclude.write_text(f"{text}{sep}# added by sarathi init: local setup, never committed\n{line}\n")
    return "listed in .git/info/exclude so a run never commits it"


def register_project(folder: Path) -> Step:
    """Add Sarathi to FOLDER/.mcp.json (Claude Code's project-scope MCP file), keeping other servers.

    When FOLDER is itself a git repo (a one-repo workspace), the file would be
    committed by the next run's delivery. Sarathi then keeps it out of git with
    .git/info/exclude, and leaves a .mcp.json the repo already tracks alone.
    """
    path = folder / ".mcp.json"
    try:
        git_note = _keep_out_of_git(folder, ".mcp.json")
    except SetupError:
        return Step(
            "Claude Code entry",
            "warn",
            f"{path} is part of the repo, so Sarathi left it alone (a run would commit your local setup). "
            "Use --claude-code plugin or user, or run init on the folder that holds your repos",
        )
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except ValueError:
            return Step("Claude Code entry", "warn", f"{path} is not valid JSON; left it alone")
    cmd = mcp_command()
    entry = {"command": cmd[0], "args": cmd[1:]}
    servers = data.setdefault("mcpServers", {})
    if servers.get("sarathi") == entry:
        return Step("Claude Code entry", "ok", f"already in {path}")
    servers["sarathi"] = entry
    path.write_text(json.dumps(data, indent=2) + "\n")
    return Step("Claude Code entry", "ok", f"wrote the sarathi MCP server to {path}" + (f"; {git_note}" if git_note else ""))


def register_user(confirm: Confirm) -> Step:
    cli = claude_cli()
    if not cli:
        return Step("Claude Code entry", "failed", "`claude` is not on PATH, so it can't be registered globally")
    cmd = mcp_command()
    if not confirm("Add Sarathi to your global Claude Code settings (claude mcp add --scope user sarathi)?"):
        return Step("Claude Code entry", "skipped", "you said no to changing global settings")
    out = subprocess.run([cli, "mcp", "add", "--scope", "user", "sarathi", "--", *cmd], capture_output=True, text=True)
    if out.returncode != 0:
        msg = (out.stderr or out.stdout).strip()
        if "already exists" in msg:
            return Step("Claude Code entry", "ok", "already registered at user scope")
        return Step("Claude Code entry", "failed", msg[:300])
    return Step("Claude Code entry", "ok", "registered at user scope: every Claude Code project can start Sarathi")


def install_plugin(confirm: Confirm, marketplace: str = "vaibhav1805/sarathi") -> Step:
    cli = claude_cli()
    if not cli:
        return Step("Claude Code plugin", "failed", "`claude` is not on PATH")
    if not shutil.which("sarathi"):
        # The plugin's MCP server and approval hook run a bare `sarathi`, so it must be on PATH
        # when Claude Code starts. A virtualenv that is not activated does not put it there.
        return Step(
            "Claude Code plugin",
            "failed",
            "the plugin runs `sarathi` from your PATH, and it is not there (a virtualenv that is not activated?). "
            "Install it with `pipx install sarathi-agent` and run init again, or use `--claude-code project` or "
            "`--claude-code user`, which point Claude Code at this install's full path",
        )
    if not confirm(f"Install the Sarathi plugin for Claude Code from {marketplace} into your user settings?"):
        return Step("Claude Code plugin", "skipped", "you said no to changing global settings")
    out = subprocess.run([cli, "plugin", "install", "sarathi", "--marketplace", marketplace], capture_output=True, text=True)
    if out.returncode != 0:
        return Step("Claude Code plugin", "failed", (out.stderr or out.stdout).strip()[:300])
    return Step("Claude Code plugin", "ok", "installed; restart Claude Code, then use /sarathi:run")


# --------------------------------------------------------------------------- init / refresh


def _scan_workspace(cfg: Config, ws: Workspace, report: Report, echo: Callable[[str], None]) -> None:
    roots = [Path(r) for r in ws.repos]
    docs = Path(ws.docs_dir) if ws.docs_dir else None
    t0 = time.time()
    summ = scan(cfg.crossdep_bin or "crossdep", roots, Path(ws.crossdep_db), docs)
    s = summ.get("summary", {})
    ws.summary = s
    ws.heads = {r: repo_state(r) for r in ws.repos}
    ws.scanned_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report.add(
        Step(
            "crossdep scan",
            "ok",
            f"{len(roots)} repo(s): {s.get('services', 0)} services, {s.get('edges', 0)} edges "
            f"({s.get('flagged_edges', 0)} flagged) in {time.time() - t0:.1f}s -> {ws.crossdep_db}",
        ),
        echo,
    )
    for w in s.get("warnings") or []:
        report.add(Step("crossdep scan", "warn", w), echo)
    if len(roots) > 1:
        from .impact import CrossdepGraph

        cg = CrossdepGraph(cfg.crossdep_bin or "crossdep", ws.crossdep_db, roots[0])
        split = cg.qualified_names()
        if split:
            shown = sorted(split)[:SPLIT_NAMES_SHOWN]
            more = len(split) - len(shown)
            names = ", ".join(shown) + (f" and {more} more" if more else "")
            example = split[shown[0]]
            report.add(
                Step(
                    "crossdep scan",
                    "ok",
                    f"{len(split)} name(s) appear in more than one repo and are kept apart per repo "
                    f"(for example {' and '.join(example[:2])}): {names}",
                ),
                echo,
            )
        clashes = {} if split else cg.name_collisions()
        if clashes:
            names = ", ".join(f"{svc} (also in {', '.join(r)})" for svc, r in sorted(clashes.items())[:8])
            report.add(
                Step(
                    "crossdep scan",
                    "warn",
                    f"same service names in more than one repo: {names}. crossdep may join their edges; Sarathi "
                    "sets aside callers evidenced only in the other repo. Use --exclude to leave a repo out",
                ),
                echo,
            )


def init(
    workspace: str | Path = ".",
    *,
    crossdep: str | None = None,
    crossdep_version_pin: str = CROSSDEP_VERSION,
    download: bool = True,
    docs: bool = False,
    depth: int = 2,
    claude_code: str = "project",
    exclude: list[str] | None = None,
    confirm: Confirm = lambda q: False,
    echo: Callable[[str], None] = print,
    fetch: Callable[[str], bytes] = _fetch,
) -> Report:
    report = Report()
    root = Path(workspace).expanduser().resolve()
    if not root.is_dir():
        report.add(Step("workspace", "failed", f"{root} is not a folder"), echo)
        return report
    cfg = Config.load()

    # 1. repos
    cfg_prev = next((w for w in cfg.workspaces if w.root == str(root)), None)
    exclude = list(exclude) if exclude is not None else list(cfg_prev.exclude if cfg_prev else [])
    skipped: list[Path] = []
    repos = find_repos(root, depth, exclude, skipped)
    if skipped:
        report.add(Step("workspace", "ok", _skipped_note(skipped)), echo)
    if not repos:
        report.add(Step("workspace", "failed", f"no git repos in {root} (looked {depth} levels down; try --depth)"), echo)
        return report
    names = ", ".join(r.name for r in repos[:8]) + (f", +{len(repos) - 8} more" if len(repos) > 8 else "")
    kind = "one repo" if repos == [root] else f"{len(repos)} repos under it"
    report.add(Step("workspace", "ok", f"{root}: {kind} ({names})"), echo)

    # 2. crossdep
    try:
        binary, text, how = ensure_crossdep(cfg, crossdep, crossdep_version_pin, download, fetch)
    except SetupError as exc:
        report.add(Step("crossdep", "failed", str(exc)), echo)
        return report
    cfg.crossdep_bin, cfg.crossdep_version = binary, text
    report.add(Step("crossdep", "ok", f"{text} at {binary} ({how})"), echo)

    # 3. database (+ optional model pass)
    wdir = workspace_dir(root)
    prev = next((w for w in cfg.workspaces if w.root == str(root)), None)
    ws = Workspace(
        root=str(root),
        repos=[str(r) for r in repos],
        crossdep_db=str(wdir / "crossdep.db"),
        docs_dir=prev.docs_dir if prev else None,
        exclude=exclude,
        depth=depth,
    )
    if docs:
        try:
            ws.docs_dir = str(wdir / "docs")
            report.add(Step("model pass", "ok", model_pass(binary, repos, Path(ws.docs_dir))), echo)
        except SetupError as exc:
            ws.docs_dir = prev.docs_dir if prev else None
            report.add(Step("model pass", "warn", f"{exc}; continuing with the offline scan"), echo)
    elif ws.docs_dir:
        report.add(Step("model pass", "skipped", f"reusing structure docs in {ws.docs_dir} (no model call)"), echo)
    else:
        report.add(
            Step(
                "model pass",
                "skipped",
                "offline readers only. Structure docs and semantic search need a model: run `sarathi init --docs` to add them",
            ),
            echo,
        )
    try:
        _scan_workspace(cfg, ws, report, echo)
    except SetupError as exc:
        report.add(Step("crossdep scan", "failed", str(exc)), echo)
        return report
    _note_behind(ws, report, echo)

    # 4. Claude Code + model access
    for st in check_claude():
        report.add(st, echo)

    # 5. config
    cfg.put(ws)
    report.workspace = ws
    report.add(Step("config", "ok", str(cfg.save())), echo)

    # 6. Claude Code entry point
    if claude_code == "project":
        report.add(register_project(root), echo)
    elif claude_code == "user":
        report.add(register_user(confirm), echo)
    elif claude_code == "plugin":
        report.add(install_plugin(confirm), echo)
    else:
        report.add(Step("Claude Code entry", "skipped", "--claude-code none"), echo)

    report.next_steps = _next_steps(root, repos, claude_code)
    return report


def _skipped_note(skipped: list[Path]) -> str:
    parts = [f"{p.name} (Sarathi itself)" if is_sarathi_checkout(p) else f"{p.name} (--exclude)" for p in skipped]
    return "left out: " + ", ".join(parts)


def _next_steps(root: Path, repos: list[Path], mode: str) -> list[str]:
    out = []
    if mode == "project":
        out.append(f"Open Claude Code in {root} and ask it to hand a task to Sarathi (it will show you the contract first).")
        if repos != [root]:
            out.append(
                "Claude Code reads .mcp.json from the folder you open it in. To start Sarathi from inside one repo too, "
                "run `sarathi init --claude-code plugin` (asks first; adds /sarathi:run everywhere)."
            )
    elif mode in ("user", "plugin"):
        out.append("Restart Claude Code, then ask it to hand a task to Sarathi, or type /sarathi:run <task> with the plugin.")
    out.append(
        'From a terminal: sarathi run "<task>" --repo <repo>. Runs rescan on their own when code changes; '
        "`sarathi refresh` also fetches and says which repos are behind upstream."
    )
    return out


def _fetch_all(ws: Workspace, repos: list[str], report: Report, echo: Callable[[str], None]) -> None:
    """`git fetch` every repo in REPOS (remote-tracking refs only; nothing in the work tree changes)."""
    failed = []
    for r in repos:
        why = fetch(r)
        if why:
            failed.append(f"{Path(r).name} ({why})")
    ws.fetched_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if failed:
        report.add(
            Step(
                "git fetch", "warn", "could not fetch " + "; ".join(failed[:6]) + ". Their behind counts are from the last fetch"
            ),
            echo,
        )
    else:
        report.add(Step("git fetch", "ok", f"{len(repos)} repo(s); only remote-tracking branches were updated"), echo)


def _note_behind(ws: Workspace, report: Report, echo: Callable[[str], None]) -> None:
    """Record which repos lag their upstream. The map is of your local checkout, so it lags too."""
    ws.behind = {}
    for r in ws.repos:
        n = behind_upstream(r)
        if n:
            ws.behind[r] = n
    if ws.behind:
        report.add(Step("upstream", "warn", behind_text(ws) + ". The map shows your local code; pull to include them"), echo)


def behind_text(ws: Workspace) -> str:
    return lag_text({Path(r).name: n for r, n in ws.behind.items()}, ws.fetched_at)


def workspace_changes(ws: Workspace) -> tuple[list[str], list[str], list[str]]:
    """(repos whose code changed, repos new under the root, repos gone) since the last scan."""
    current = [str(r) for r in find_repos(ws.root, ws.depth, ws.exclude, [])] or ws.repos
    added = sorted(set(current) - set(ws.repos))
    gone = sorted(set(ws.repos) - set(current))
    return ws.stale_repos(), added, gone


def refresh(
    path: str | Path = ".",
    echo: Callable[[str], None] = print,
    only_if_stale: bool = False,
    fetch_remotes: bool = True,
) -> Report:
    """Rescan the workspace that holds PATH. No model call.

    New repos under the root are picked up and removed ones dropped (`--exclude` still
    applies). With FETCH_REMOTES, every repo gets a `git fetch` first so Sarathi can say
    which repos are behind their upstream; it never pulls, merges or checks out. Edits not
    committed yet count as changes. crossdep has no per-repo rescan, so a change in any
    repo rescans the whole workspace (offline readers only; seconds for a few repos).
    """
    report = Report()
    cfg = Config.load()
    ws = cfg.workspace_for(path)
    if ws is None:
        report.add(Step("workspace", "failed", f"{Path(path).resolve()} is in no workspace; run `sarathi init` first"), echo)
        return report
    report.workspace = ws
    skipped: list[Path] = []
    current = [str(r) for r in find_repos(ws.root, ws.depth, ws.exclude, skipped)] or ws.repos
    stale = ws.stale_repos()
    if fetch_remotes:
        _fetch_all(ws, current, report, echo)  # the current list, so repos added on this refresh are fetched too
    if only_if_stale and not stale and current == ws.repos and Path(ws.crossdep_db).exists():
        _note_behind(ws, report, echo)
        cfg.put(ws)
        cfg.save()
        return report
    if not cfg.crossdep_bin or crossdep_version(cfg.crossdep_bin) is None:
        report.add(Step("crossdep", "failed", "crossdep from the last init is gone; run `sarathi init` again"), echo)
        return report
    added = sorted(set(current) - set(ws.repos))
    gone = sorted(set(ws.repos) - set(current))
    ws.repos = current
    parts = []
    if added:
        parts.append("new repos: " + ", ".join(Path(a).name for a in added))
    if gone:
        parts.append("gone: " + ", ".join(Path(g).name for g in gone))
    changed = [r for r in stale if r in current and r not in added]
    if changed:
        parts.append("changed: " + ", ".join(Path(r).name for r in changed))
    report.add(Step("workspace", "ok", f"{ws.root} ({'; '.join(parts) or 'rescan'})"), echo)
    if skipped:
        report.add(Step("workspace", "ok", _skipped_note(skipped)), echo)
    try:
        _scan_workspace(cfg, ws, report, echo)
    except SetupError as exc:
        report.add(Step("crossdep scan", "failed", str(exc)), echo)
        return report
    _note_behind(ws, report, echo)
    cfg.put(ws)
    cfg.save()
    return report


def crossdep_for(repo: str | Path, echo: Callable[[str], None] = print, auto_refresh: bool = True) -> tuple[str, str] | None:
    """(database, binary) for a repo inside an initialised workspace, rescanning first when its code moved."""
    cfg = Config.load()
    ws = cfg.workspace_for(repo)
    if ws is None or not cfg.crossdep_bin:
        return None
    if auto_refresh:
        changed, added, gone = workspace_changes(ws)
        if changed or added or gone or not Path(ws.crossdep_db).exists():
            why = []
            if changed:
                why.append("code changed in " + ", ".join(Path(r).name for r in changed[:6]))
            if added:
                why.append("new repo(s) " + ", ".join(Path(r).name for r in added[:6]))
            if gone:
                why.append("repo(s) gone " + ", ".join(Path(r).name for r in gone[:6]))
            echo(f"service map is out of date ({'; '.join(why) or 'no database'}); rescanning (offline, no model)")
            rep = refresh(repo, echo=echo, fetch_remotes=False)
            if not rep.ok:
                echo("warning: rescan failed; using the older database")
            ws = Config.load().workspace_for(repo) or ws
    return (ws.crossdep_db, cfg.crossdep_bin) if Path(ws.crossdep_db).exists() else None
