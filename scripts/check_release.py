"""Check a proposed release tag locally or in Actions with Python 3.11+."""

import re
import sys
from pathlib import Path


def check_tag(tag: str, version: str) -> None:
    number = r"(?:0|[1-9][0-9]*)"
    if not re.fullmatch(rf"v{number}\.{number}\.{number}", tag) or tag != f"v{version}":
        raise SystemExit(f"Expected stable tag v{version} matching pyproject.toml")


if __name__ == "__main__":
    import tomllib

    with (Path(__file__).resolve().parents[1] / "pyproject.toml").open("rb") as source:
        check_tag(sys.argv[1], tomllib.load(source)["project"]["version"])
