"""Local command-line tools the discovery agent may use, read-only, enforced in code.

The agent never gets a shell. It names a tool from this catalog and its arguments;
Sarathi checks them against the tool's rule, runs the binary directly (no shell),
with a timeout, no stdin and no pager, and masks anything credential-looking in
the output before the model sees it. Every call, allowed or refused, is recorded.

Rules are allowlists of read-only subcommands. On top of each tool's own rule:

- no flag that switches context, account, profile, project or cluster (current
  context only), and no flag that passes credentials,
- no argument naming a file that looks like a secret,
- no Kubernetes Secrets, no cloud secret stores, no commands that print tokens.

A command that is not on the list is refused, whatever the agent asks for.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .secretfiles import is_secret_path, mask

MAX_OUTPUT = 6000
TIMEOUT = 20.0


@dataclass
class Rule:
    allow: list[tuple[str, ...]] = field(default_factory=list)  # leading subcommands that may run
    deny_flags: set[str] = field(default_factory=set)  # exact flags, also as --flag=value
    deny_words: set[str] = field(default_factory=set)  # arguments (or parts split on , / .) never allowed
    check: Callable[[list[str]], str | None] | None = None  # extra rule; None = fine
    what: str = ""  # one line for the agent


def _words(args: list[str]) -> set[str]:
    out: set[str] = set()
    for a in args:
        out.add(a.lower())
        out.update(p for p in re.split(r"[,/.=:]", a.lower()) if p)
    return out


def _git_check(args: list[str]) -> str | None:
    sub, rest = args[0], args[1:]
    if any(a.startswith("--output") or a == "--ext-diff" or a.startswith("--exec") for a in rest):
        return "git output and helper flags are not allowed"
    if sub == "branch":
        listing = {"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
        reads = {"-a", "-r", "-v", "-vv", "--all", "--remotes", "--show-current", "--verbose"} | listing
        named = [a for a in rest if not a.startswith("-")]
        if any(a.split("=", 1)[0] not in reads and not a.startswith("--sort") for a in rest if a.startswith("-")):
            return "only listing branches is allowed"
        if named and not listing & {a.split("=", 1)[0] for a in rest}:
            return "naming a branch without --list would create it; only listing is allowed"
    if sub == "grep" and any(a in {"-O", "--open-files-in-pager"} or a.startswith("--open-files") for a in rest):
        return "git grep may not open a pager or editor"
    tag_reads = ("-l", "--list", "-n", "--sort", "--contains")
    if sub == "tag" and rest and not all(a.startswith(tag_reads) for a in rest):
        return "only listing tags is allowed"
    if sub == "remote" and rest not in ([], ["-v"]):
        return "only `git remote` and `git remote -v` are allowed"
    return None


def _gh_check(args: list[str]) -> str | None:
    """`gh search` asks all of GitHub; keep it to a repo or owner, so the request's words are not sent as a
    search of every public repo (and the answer is about this project, not lookalikes)."""
    if args[0] == "search" and not any(a.split("=", 1)[0] in {"--repo", "-R", "--owner"} for a in args[1:]):
        return "`gh search` must name --repo OWNER/REPO or --owner OWNER; a search of all of GitHub is not allowed"
    return None


def _aws_check(args: list[str]) -> str | None:
    if len(args) < 2:
        return "give a service and an operation, for example `ec2 describe-instances`"
    svc, op = args[0], args[1]
    if (svc, op) == ("sts", "get-caller-identity"):
        return None
    if svc in {"secretsmanager", "kms", "configure", "sso", "sso-oidc", "cognito-identity"}:
        return f"`aws {svc}` is never run: it handles secrets or credentials"
    if svc == "ssm" and op.startswith("get-parameter"):
        return "SSM parameter values can be secrets"
    if not re.match(r"^(describe|list)-", op):
        return "only describe-* and list-* operations are allowed (and sts get-caller-identity)"
    if re.search(r"password|token|secret|credential|decrypt|key-pair|access-key|login|presign|export", op):
        return f"`{op}` can return credentials"
    return None


def _gcloud_check(args: list[str]) -> str | None:
    pos = [a for a in args if not a.startswith("-")]
    if not pos:
        return "give a command group and list or describe"
    if pos[0] in {"auth", "secrets", "kms"} or (len(pos) > 2 and pos[1:3] == ["service-accounts", "keys"]):
        return f"`gcloud {pos[0]}` is never run: it handles secrets or credentials"
    if pos == ["config", "list"]:
        return None
    if pos[-1] not in {"list", "describe"}:
        return "only `... list` and `... describe` are allowed"
    return None


def _az_check(args: list[str]) -> str | None:
    pos = [a for a in args if not a.startswith("-")]
    if not pos:
        return "give a command group and list or show"
    if pos[0] in {"keyvault", "login", "logout", "ad"} or "get-access-token" in pos or "credentials" in pos:
        return f"`az {pos[0]}` is never run here: it handles secrets or credentials"
    if pos == ["account", "show"]:
        return None
    if pos[-1] not in {"list", "show"}:
        return "only `... list` and `... show` are allowed"
    return None


def _kubectl_check(args: list[str]) -> str | None:
    if args[0] == "cluster-info" and "dump" in args:
        return "`cluster-info dump` is too broad and can include secrets"
    return None


K8S_SWITCH = {
    "--context", "--kubeconfig", "--server", "-s", "--token", "--as", "--as-group", "--as-uid", "--username",
    "--password", "--user", "--cluster", "--certificate-authority", "--client-key", "--client-certificate",
    "--insecure-skip-tls-verify", "--raw", "-w", "--watch", "--watch-only", "-f", "--filename", "-k", "--kustomize",
}  # fmt: skip

CATALOG: dict[str, Rule] = {
    "kubectl": Rule(
        allow=[
            ("get",),
            ("describe",),
            ("version",),
            ("api-resources",),
            ("api-versions",),
            ("explain",),
            ("top",),
            ("cluster-info",),
            ("config", "current-context"),
            ("config", "get-contexts"),
        ],  # fmt: skip
        deny_flags=K8S_SWITCH,
        deny_words={"secret", "secrets", "serviceaccounttoken", "tokenrequest"},
        check=_kubectl_check,
        what="Kubernetes, current context only: get, describe, top, explain, api-resources, version",
    ),
    "helm": Rule(
        allow=[("list",), ("ls",), ("status",), ("history",), ("version",), ("show", "chart")],
        deny_flags=K8S_SWITCH | {"--kube-context", "--kube-token", "--kube-apiserver", "--kube-as-user"},
        what="Helm releases, current context only: list, status, history",
    ),
    "docker": Rule(
        allow=[("ps",), ("images",), ("version",), ("network", "ls"), ("volume", "ls"), ("compose", "ps"), ("compose", "ls")],
        deny_flags={"-H", "--host", "--context", "--config"},
        what="Docker: running containers, images, networks, compose services (no inspect: it shows env)",
    ),
    "git": Rule(
        allow=[
            ("log",),
            ("status",),
            ("branch",),
            ("show",),
            ("diff",),
            ("ls-files",),
            ("remote",),
            ("tag",),
            ("rev-parse",),
            ("shortlog",),
            ("blame",),
            ("grep",),
            ("version",),
        ],  # fmt: skip
        deny_flags={"-c", "-C", "--git-dir", "--work-tree", "--no-index"},
        check=_git_check,
        what="git history and state of the repo: log, show, diff, blame, grep, branch, remote -v, version",
    ),
    "gh": Rule(
        allow=[
            ("issue", "list"),
            ("issue", "view"),
            ("pr", "list"),
            ("pr", "view"),
            ("pr", "diff"),
            ("pr", "checks"),
            ("repo", "view"),
            ("run", "list"),
            ("run", "view"),
            ("release", "list"),
            ("search", "issues"),
            ("search", "prs"),
            ("search", "code"),
        ],  # fmt: skip
        deny_flags={"--web", "-w", "--hostname", "--log", "--log-failed"},
        check=_gh_check,
        what="GitHub through gh: issues, pull requests, workflow runs, and search inside one repo or owner (--repo/--owner)",
    ),
    "aws": Rule(
        deny_flags={"--profile", "--endpoint-url", "--debug", "--no-verify-ssl"},
        check=_aws_check,
        what="AWS CLI, current profile only: describe-*, list-* and safe get-* operations",
    ),
    "gcloud": Rule(
        deny_flags={"--account", "--impersonate-service-account", "--configuration", "--access-token-file", "--project"},
        check=_gcloud_check,
        what="gcloud, current project only: ... list, ... describe",
    ),
    "az": Rule(
        deny_flags={"--subscription", "--debug"},
        check=_az_check,
        what="Azure CLI, current subscription only: ... list, ... show",
    ),
    "terraform": Rule(
        allow=[("version",), ("providers",), ("workspace", "show"), ("workspace", "list")],
        what="Terraform: version, providers, workspaces (no state or outputs: they can hold secrets)",
    ),
}


def available(catalog: dict[str, Rule] | None = None, which: Callable[[str], str | None] = shutil.which) -> dict[str, str]:
    """Tools from the catalog installed here: name -> path."""
    out = {}
    for name in catalog or CATALOG:
        path = which(name)
        if path:
            out[name] = path
    return out


def check(tool: str, args: list[str], catalog: dict[str, Rule] | None = None) -> str | None:
    """None if `tool args` may run; otherwise why not."""
    rule = (catalog or CATALOG).get(tool)
    if rule is None:
        return f"`{tool}` is not one of the local tools Sarathi may use"
    if not args:
        return "give a subcommand"
    if not all(isinstance(a, str) for a in args):
        return "arguments must be strings"
    for a in args:
        flag = a.split("=", 1)[0]
        if flag in rule.deny_flags:
            return f"`{flag}` is not allowed: it switches context or passes credentials"
        if any(is_secret_path(p) for p in re.split(r"[:=]", a) if "/" in p or "." in p):
            return f"`{a}` points at a file that looks like a secret"
    bad = _words(args) & rule.deny_words
    if bad:
        return f"`{sorted(bad)[0]}` is never read"
    if args == ["--version"] and ("version",) in rule.allow:
        return None  # `git --version` is `git version`
    if rule.allow and args[0].startswith("-"):
        return "put the subcommand first, flags after it"
    if rule.allow:
        pos = [a for a in args if not a.startswith("-")]
        if not any(tuple(pos[: len(p)]) == p for p in rule.allow):
            allowed = ", ".join(" ".join(p) for p in rule.allow)
            return f"`{tool} {' '.join(pos[:2])}` is not allowed; allowed: {allowed}"
    return rule.check(args) if rule.check else None


_ENV_VALUE = re.compile(r"^(\s*-?\s*value:\s*)\S.*$", re.M)  # YAML env entries
_JSON_VALUE = re.compile(r'("value"\s*:\s*)"(?:[^"\\]|\\.)*"')  # JSON env entries (ECS and the like)
_JSON_VARS = re.compile(r'("Variables"\s*:\s*)\{[^{}]*\}')  # Lambda environment


def scrub_env(text: str) -> str:
    """Hide environment variable values, which often hold credentials, keeping their names."""
    text = _ENV_VALUE.sub(r"\1[hidden]", text)
    text = _JSON_VALUE.sub(r'\1"[hidden]"', text)
    text = _JSON_VARS.sub(r"\1{[hidden]}", text)
    out, env_indent = [], None
    for ln in text.split("\n"):  # `kubectl describe` prints an Environment: block of NAME: value lines
        indent = len(ln) - len(ln.lstrip())
        if env_indent is not None and ln.strip() and indent > env_indent and ":" in ln:
            name, _, val = ln.partition(":")
            if val.strip() and not val.strip().startswith("<set to the key"):
                ln = f"{name}:  [hidden]"
        elif env_indent is not None and ln.strip():
            env_indent = None
        if ln.strip() in ("Environment:", "Environment Variables:"):
            env_indent = indent
        out.append(ln)
    return "\n".join(out)


_DROP_ENV = re.compile(r"^(ANTHROPIC_|CLAUDE_CODE_|OPENROUTER|SARATHI_)")


def run(tool: str, args: list[str], tools: dict[str, str], cwd: str, catalog: dict[str, Rule] | None = None) -> dict[str, Any]:
    """Check and run one command. Returns what to record: allowed, exit code, masked output."""
    why = check(tool, args, catalog)
    if why is None and tool not in tools:
        why = f"`{tool}` is not installed here"
    if why:
        return {"tool": f"local:{tool}", "args": mask(" ".join(args))[:300], "allowed": False, "denied": why, "output": why}
    env = {k: v for k, v in os.environ.items() if not _DROP_ENV.match(k)}
    env.update(PAGER="cat", GIT_PAGER="cat", AWS_PAGER="", NO_COLOR="1", GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    try:
        p = subprocess.run(
            [tools[tool], *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT
        )
        text, code = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else ""), p.returncode
    except subprocess.TimeoutExpired:
        text, code = f"timed out after {TIMEOUT:g}s", -1
    except OSError as e:
        text, code = f"could not run: {e}", -1
    text = mask(scrub_env(text))
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT] + f"\n[... {len(text) - MAX_OUTPUT} more characters cut]"
    return {"tool": f"local:{tool}", "args": mask(" ".join(args))[:300], "allowed": True, "exit": code, "output": text}


def describe(tools: dict[str, str], catalog: dict[str, Rule] | None = None) -> str:
    cat = catalog or CATALOG
    return "\n".join(f"- {name}: {cat[name].what}" for name in tools) or "- none installed"
