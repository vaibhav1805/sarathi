"""The side panel's text fitting (plugin/hooks/register.jsx) is JavaScript; its tests run under Node."""

import shutil
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parents[1] / "plugin" / "hooks" / "fit.test.mjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the panel's JavaScript tests")
def test_panel_wraps_long_entries_instead_of_cutting_them() -> None:
    ran = subprocess.run(["node", "--test", str(TESTS)], capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stdout + ran.stderr
