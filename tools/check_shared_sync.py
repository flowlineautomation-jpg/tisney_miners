#!/usr/bin/env python3
"""Check that the code the miner and validator repositories share is still identical.

The two repositories are independent, so each carries its own copy of what it needs from the other side: today the book
contract (`tisney/protocol.py` and its package marker), the shared test helpers (`tests/tisney/helpers.py`) and this script. A copy is
only worth having while it is identical, so this check fails when one drifts.

The rule is deliberately simple: a file that exists, at the same path, in both repositories must have the same
bytes. The exceptions are the files that are different on purpose (PER_REPO). (The validator no longer carries a pinned copy of the
miners' reference agent: a miner's agent is a container with an HTTP service that the validator never imports.)

This script lives, identical, in both repositories. Check the two out side by side and run it from either one:

    python tools/check_shared_sync.py                        # the other repository is looked for next to this one
    python tools/check_shared_sync.py --other ../the-other-repository   # or say where it is

Exit status: 0 in sync, 1 drifted, 2 the other repository could not be found.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

THIS = Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    ".github",
    ".venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "docs",
}
SKIP_SUFFIXES = (".pyc", ".pyo")
SKIP_SUFFIX_DIRS = (".egg-info",)

# Files that are different in each repository on purpose.
PER_REPO = {
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "llms.txt",
    "Makefile",
    ".gitignore",
    ".dockerignore",
    ".env.example",
    ".pre-commit-config.yaml",
    "tests/conftest.py",
}


def kind(root: Path) -> str | None:
    """Which repository is this: the miner toolkit or the validator?"""
    if (root / "reference_agent" / "agent_manifest.yaml").is_file():
        return "miner"
    if (root / "validator" / "executor" / "app.py").is_file():
        return "validator"
    return None


def find_other(this_kind: str) -> Path | None:
    wanted = "validator" if this_kind == "miner" else "miner"
    for sibling in sorted(THIS.parent.iterdir()):
        if sibling != THIS and sibling.is_dir() and kind(sibling) == wanted:
            return sibling
    return None


def files_of(root: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    stack = [root]
    while stack:
        directory = stack.pop()
        for entry in directory.iterdir():
            if entry.is_dir():
                if entry.name in SKIP_DIRS or entry.name.endswith(SKIP_SUFFIX_DIRS):
                    continue
                stack.append(entry)
            elif entry.is_file() and not entry.name.endswith(SKIP_SUFFIXES):
                found[entry.relative_to(root).as_posix()] = entry
    return found


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check that the code the miner and validator repositories share is identical."
    )
    parser.add_argument("--other", type=Path, help="path to the other repository (default: look next to this one)")
    args = parser.parse_args()

    this_kind = kind(THIS)
    if this_kind is None:
        print(f"{THIS} is neither the miner nor the validator repository")
        return 2
    other = args.other.resolve() if args.other else find_other(this_kind)
    if other is None or kind(other) is None or kind(other) == this_kind:
        wanted = "validator" if this_kind == "miner" else "miner"
        print(f"could not find the {wanted} repository; check it out next to this one or pass --other PATH")
        return 2

    mine, theirs = files_of(THIS), files_of(other)
    drifted: list[str] = []
    compared = 0

    for rel in sorted(set(mine) & set(theirs)):
        if rel in PER_REPO:
            continue
        compared += 1
        if mine[rel].read_bytes() != theirs[rel].read_bytes():
            drifted.append(f"{rel} differs between the two repositories")

    if drifted:
        print(f"{len(drifted)} shared file(s) drifted apart:")
        for line in drifted:
            print(f"  {line}")
        print("Make the copies identical again: edit the original, then copy it over the other repository.")
        return 1
    print(f"shared code in sync: {compared} files that both repositories carry are identical")
    return 0


if __name__ == "__main__":
    sys.exit(main())
