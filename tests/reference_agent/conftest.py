"""Fixtures for the reference agent's tests: a virtual platform (gateway + artifact store) on a real local socket, and an agent pointed at it."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
for path in (
    ROOT,
    ROOT / "reference_agent",
):  # the package is imported as ``src`` (its entrypoint is ``python -m src.main``)
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from src import logs  # noqa: E402

from tests.reference_agent.helpers import Rig  # noqa: E402
from tools.virtual_platform import VirtualPlatform  # noqa: E402


@pytest.fixture(autouse=True)
def _no_secrets_left_over() -> Iterator[None]:
    logs.forget_secrets()
    yield
    logs.forget_secrets()


@pytest.fixture
def make_rig(tmp_path: Path) -> Iterator[Callable[..., Rig]]:
    """``make_rig(budget="0.10", ...)``: a fresh virtual platform (keyword arguments as for ``VirtualPlatform``) with an agent in front of it."""
    started: list[VirtualPlatform] = []

    def make(**options: Any) -> Rig:
        platform = VirtualPlatform(**options).start()
        started.append(platform)
        return Rig(platform, tmp_path / f"output-{len(started)}")

    yield make
    for platform in started:
        platform.stop()


@pytest.fixture
def rig(make_rig: Callable[..., Rig]) -> Rig:
    return make_rig()
