"""End-to-end demo on examples/sample-repo.

    python examples/demo.py            # offline, scripted worker (no model, no cost)
    python examples/demo.py --real     # real Claude Code worker; needs model env vars
    python examples/demo.py --out DIR  # also keep the run's scorecard.json in DIR (outside the repo)

The request is deliberately vague: "slugs break for accented titles".
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from sarathi import scorecard
from sarathi.backends import ClaudeBackend, FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.store import Store

HERE = Path(__file__).resolve().parent
PROMPT = "slugs break for accented titles like 'Crème Brûlée', fix it"

# What a good commander derives from that prompt. The real backend writes its
# own; this is the scripted one used offline and in CI.
FAKE_CONTRACT = {
    "goal": "slugify transliterates accented Latin letters to ASCII instead of dropping them",
    "criteria": [
        {
            "id": "existing-tests",
            "description": "Existing test suite still passes",
            "kind": "command",
            "run": "python -m pytest -q tests/test_slugify.py",
            "blocking": True,
        },
        {
            "id": "accent-test-exists",
            "description": "A regression test for accented titles exists",
            "kind": "file_exists",
            "path": "tests/test_unicode.py",
            "blocking": True,
        },
        {
            "id": "accents-fixed",
            "description": "'Crème Brûlée' becomes 'creme-brulee'",
            "kind": "command",
            "run": "python -c \"from textkit import slugify; assert slugify('Crème Brûlée') == 'creme-brulee', "
            "slugify('Crème Brûlée')\"",
            "blocking": True,
        },
        {
            "id": "full-suite",
            "description": "Whole suite incl. the new test passes",
            "kind": "command",
            "run": "python -m pytest -q",
            "blocking": True,
        },
        {
            "id": "readable",
            "description": "The fix is easy to read",
            "kind": "review",
            "question": "Is the change minimal and idiomatic?",
            "blocking": False,
        },
    ],
    "assumptions": ["Only Latin accents need transliteration; other scripts may still be dropped"],
    "out_of_scope": ["Non-Latin transliteration (Cyrillic, CJK)"],
    "protected_paths": ["tests/test_slugify.py"],
}

NEW_TEST = """from textkit import slugify


def test_accents():
    assert slugify("Crème Brûlée") == "creme-brulee"
"""

WRONG_FIX = '''import re


def slugify(text: str) -> str:
    """Turn a title into a URL slug: 'Hello World' -> 'hello-world'."""
    text = text.lower().replace("è", "e")
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")
'''

RIGHT_FIX = '''import re
import unicodedata


def slugify(text: str) -> str:
    """Turn a title into a URL slug: 'Crème Brûlée' -> 'creme-brulee'."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "-", text.lower())
    return text.strip("-")
'''


def step_partial(repo: Path, _: int) -> None:
    """First try: adds the test but only special-cases one letter."""
    (repo / "tests" / "test_unicode.py").write_text(NEW_TEST)
    (repo / "textkit" / "slug.py").write_text(WRONG_FIX)


def step_right(repo: Path, _: int) -> None:
    (repo / "textkit" / "slug.py").write_text(RIGHT_FIX)


def make_workspace() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="sarathi-demo-"))
    repo = tmp / "textkit"
    shutil.copytree(HERE / "sample-repo", repo)
    run = lambda *a: subprocess.run(a, cwd=repo, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    run("git", "add", "-A")
    run("git", "-c", "user.name=demo", "-c", "user.email=demo@example.invalid", "commit", "-qm", "initial")
    return repo


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true", help="use Claude Code via the Agent SDK")
    ap.add_argument("--budget", type=float, default=1.0)
    ap.add_argument("--stop-blocks", type=int, default=3)
    ap.add_argument("--out", default=None, help="also write the run's scorecard.json to this directory (outside the repo)")
    args = ap.parse_args()

    repo = make_workspace()
    store = Store(repo.parent / "sarathi.db")
    backend = ClaudeBackend() if args.real else FakeBackend(contract=FAKE_CONTRACT, steps=[step_partial, step_right])
    cfg = RunConfig(budget_usd=args.budget, max_attempts=3, stop_blocks=args.stop_blocks)
    out = Commander(backend, store, cfg, echo=print).run(PROMPT, repo)

    print("\n=== plan graph ===")
    print(store.render(out.run_id))
    print("\n=== progress log ===")
    for e in store.events(out.run_id):
        print(f"[{e['kind']}] {e['message']}")
    if out.delivery:
        print(f"\ndelivery: {out.delivery.note}")
        print(subprocess.run(["git", "log", "--oneline", "-3"], cwd=repo, capture_output=True, text=True).stdout)
    for w in out.warnings:
        print(f"warning: {w}")
    # the scorecard sits in the run store, beside the state file and outside the repo the run changed
    card, path = scorecard.write(store, out.run_id, extra_dir=args.out)
    print("\n=== scorecard ===")
    print(scorecard.render(card))
    print(f"scorecard: {path}" + (f" (and {Path(args.out) / scorecard.FILE})" if args.out else ""))
    return 0 if out.status == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
