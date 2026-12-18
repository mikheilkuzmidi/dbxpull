"""The version command must be safe to run in a pipe or a clean directory."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from dbxpull import __version__


@pytest.mark.parametrize("flag", ["-v", "--version"])
def test_version_without_terminal(flag: str, tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"), HOME=str(tmp_path), NO_COLOR="1")
    result = subprocess.run(
        [sys.executable, "-m", "dbxpull", flag],
        env=env,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    metadata = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(rf'^version = "{re.escape(__version__)}"$', metadata, re.MULTILINE)
    assert result.stdout == __version__ + "\n"
    assert result.stderr == ""
    assert not list(tmp_path.iterdir())
