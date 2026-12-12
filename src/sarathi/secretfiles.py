"""Files and lines that must never reach a model.

Discovery skips these files and masks lines that look like credentials. The
deriving agent's Read/Grep/Glob calls on these paths are refused by a hook.
This is a guard, not a sandbox: keep real secrets out of the container Sarathi
runs in (see the README).
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import PurePosixPath

SECRET_NAMES = [
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "credentials",
    "credentials.*",
    "*credentials*.json",
    "secrets.*",
    "*.secret",
    "*.secrets",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    "kubeconfig",
    "*.kubeconfig",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
]
SAFE_NAMES = [".env.example", ".env.sample", ".env.template", "*.example", "*.sample"]
SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".docker", "secrets"}

_SECRET_LINE = re.compile(
    r"(AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@"  # credentials inside a URL
    r"|(?i:bearer\s+[A-Za-z0-9._~+/=-]{16,})"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}"  # JWT
    r"|(?i:(client[_-]?secret|access[_-]?key|session[_-]?token|auth)\s*[:=]\s*['\"]?[^\s'\"]{12,})"
    r"|(?i:(password|passwd|secret|token|api[_-]?key|private[_-]?key)\s*[:=]\s*['\"]?[^\s'\"]{8,}))"
)


def is_secret_path(path: str) -> bool:
    p = PurePosixPath(path.replace("\\", "/"))
    name = p.name
    if any(fnmatch.fnmatch(name, s) for s in SAFE_NAMES):
        return False
    if any(part in SECRET_DIRS for part in p.parts):  # inside one, or the folder itself (~/.aws)
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in SECRET_NAMES)


def is_secret_line(line: str) -> bool:
    return bool(_SECRET_LINE.search(line))


def mask(text: str) -> str:
    return "\n".join("[line hidden: looks like a credential]" if is_secret_line(ln) else ln for ln in text.split("\n"))
