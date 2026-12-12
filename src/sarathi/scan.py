"""Local security scanners for the security stage, used only when already installed.

Sarathi installs nothing. When bandit, gitleaks or semgrep is on PATH it runs
it on the files the run changed and hands a short summary to the security
seat, which judges it (scanners report false positives). Nothing here sends
code anywhere:

- bandit runs on changed Python files;
- gitleaks runs with --redact on a copy of the changed files, and Sarathi
  keeps only the rule, file and line, never the matched text;
- semgrep runs only with a rules file the repo itself has (.semgrep.yml,
  .semgrep.yaml or .semgrep/), with metrics off, so it never fetches rules.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

TIMEOUT = 120
MAX_SHOWN = 20


@dataclass
class Finding:
    tool: str
    level: str  # high | medium | low
    rule: str
    path: str
    line: int
    issue: str

    def line_text(self) -> str:
        return f"[{self.tool} {self.level}] {self.path}:{self.line} {self.rule}: {self.issue}"


@dataclass
class ScanResult:
    ran: list[str]
    findings: list[Finding]
    errors: list[str]

    def render(self) -> str:
        if not self.ran:
            return ""
        head = f"Scanners run on the changed files: {', '.join(self.ran)}."
        if not self.findings:
            return head + " They found nothing."
        shown = self.findings[:MAX_SHOWN]
        more = len(self.findings) - len(shown)
        return "\n".join([head, *[f.line_text() for f in shown], *([f"... and {more} more"] if more > 0 else [])])

    def to_dict(self) -> dict:
        return {"ran": self.ran, "findings": [asdict(f) for f in self.findings], "errors": self.errors}


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _bandit(repo: Path, files: list[str], out: ScanResult) -> None:
    py = [f for f in files if f.endswith(".py")]
    exe = shutil.which("bandit")
    if not py or not exe:
        return
    res = _run([exe, "-q", "-f", "json", *py], repo)
    out.ran.append("bandit")
    try:
        data = json.loads(res.stdout) if res is not None else {}
    except json.JSONDecodeError:
        out.errors.append("bandit: unreadable output")
        return
    for r in data.get("results", []):
        out.findings.append(
            Finding(
                "bandit",
                str(r.get("issue_severity", "low")).lower(),
                str(r.get("test_id", "")),
                str(r.get("filename", "")),
                int(r.get("line_number") or 0),
                str(r.get("issue_text", "")),
            )
        )


def _gitleaks(repo: Path, files: list[str], out: ScanResult) -> None:
    exe = shutil.which("gitleaks")
    if not files or not exe:
        return
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "src"
        for f in files:
            src = repo / f
            if src.is_file():
                dst = copy / f
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
        report = Path(tmp) / "report.json"
        cmd = [exe, "detect", "--no-git", "--redact", "--no-banner", "--source", str(copy)]
        res = _run([*cmd, "--report-format", "json", "--report-path", str(report)], repo)
        out.ran.append("gitleaks")
        if res is None or not report.exists():
            out.errors.append("gitleaks: no report")
            return
        try:
            data = json.loads(report.read_text() or "[]")
        except json.JSONDecodeError:
            out.errors.append("gitleaks: unreadable report")
            return
        for r in data if isinstance(data, list) else []:
            # never keep Secret or Match: the seat needs where, not what
            path = str(r.get("File", ""))
            try:
                path = str((copy / path).resolve().relative_to(copy.resolve()))
            except ValueError:
                pass
            out.findings.append(
                Finding("gitleaks", "high", str(r.get("RuleID", "secret")), path, int(r.get("StartLine") or 0), "possible secret")
            )


def _semgrep(repo: Path, files: list[str], out: ScanResult) -> None:
    exe = shutil.which("semgrep")
    config = next((repo / n for n in (".semgrep.yml", ".semgrep.yaml", ".semgrep") if (repo / n).exists()), None)
    if not files or not exe or config is None:
        return
    res = _run([exe, "scan", "--config", str(config), "--json", "--metrics", "off", "--disable-version-check", *files], repo)
    out.ran.append("semgrep")
    try:
        data = json.loads(res.stdout) if res is not None else {}
    except json.JSONDecodeError:
        out.errors.append("semgrep: unreadable output")
        return
    levels = {"ERROR": "high", "WARNING": "medium", "INFO": "low"}
    for r in data.get("results", []):
        extra = r.get("extra") or {}
        out.findings.append(
            Finding(
                "semgrep",
                levels.get(str(extra.get("severity", "")).upper(), "low"),
                str(r.get("check_id", "")),
                str(r.get("path", "")),
                int((r.get("start") or {}).get("line") or 0),
                str(extra.get("message", ""))[:200],
            )
        )


def scan(repo: Path, files: list[str]) -> ScanResult:
    """Run whichever scanners are installed on FILES (paths relative to REPO)."""
    out = ScanResult([], [], [])
    files = sorted({f for f in files if f and not f.startswith("../")})
    for runner in (_bandit, _gitleaks, _semgrep):
        runner(repo, files, out)
    return out
