"""The package as a whole: the files the platform reads before it runs anything (manifest, Dockerfile, lockfile), what is in the archive,
and that the entrypoint really starts a service that answers and stops when told to.

The platform's own offline checker (``tisney-server check-package``, in its repository) is the authority for the static rules; these tests
keep the rules this package has been checked against from drifting while the code around them changes.
"""

from __future__ import annotations

import ast
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
import yaml
from src import config

PACKAGE = Path(__file__).resolve().parents[2] / "reference_agent"
FILES = sorted(p for p in PACKAGE.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
ID_PATTERN = re.compile(r"^/[A-Za-z0-9._~/\-]{1,128}$")


def manifest() -> dict:
    return yaml.safe_load((PACKAGE / "agent_manifest.yaml").read_text())


def test_the_archive_holds_what_the_platform_requires_and_nothing_it_forbids() -> None:
    names = {p.relative_to(PACKAGE).as_posix() for p in FILES}

    assert {"agent_manifest.yaml", "Dockerfile", "requirements.lock", "README.md", "src/main.py"} <= names
    assert not [
        n
        for n in names
        if n.split("/")[-1].startswith(".env") or n.endswith((".so", ".dll", ".dylib", ".exe", ".pem", ".key"))
    ]
    assert not [p for p in FILES if p.is_symlink()]
    assert all(b"\x7fELF" not in p.read_bytes()[:4] for p in FILES)
    assert (
        sum(p.stat().st_size for p in FILES) < 1_000_000
    )  # the platform's archive limit is 20 MiB; an agent this small has no excuse


def test_the_manifest_follows_the_rules_the_platform_checks() -> None:
    m = manifest()

    assert (m["manifest_version"], m["protocol"]["version"]) == ("1.0", "1.0")
    assert config.CHALLENGE_ID in m["challenges"]
    assert m["agent"]["version"] == config.AGENT_VERSION and 1 <= len(m["agent"]["name"]) <= 128
    assert m["agent"]["entrypoint"] == "python -m src.main"
    for path in (
        m["agent"]["healthcheck"],
        m["protocol"]["solve_endpoint"],
        m["runtime"]["writable_workspace"],
        m["runtime"]["output_directory"],
    ):
        assert ID_PATTERN.match(path)
    assert (m["agent"]["healthcheck"], m["protocol"]["solve_endpoint"]) == ("/healthz", "/v1/solve")
    assert m["runtime"]["output_directory"] == config.OUTPUT_DIR and m["runtime"]["output_directory"].startswith(
        m["runtime"]["writable_workspace"]
    )
    assert m["runtime"]["max_parallel_tasks"] == 1 and m["runtime"]["supports_task_cancellation"] is False


def test_the_manifest_claims_only_what_is_built_and_tested() -> None:
    """Each capability the manifest claims is tied to the code that implements it (and the tests named in the README's table of claims)."""
    from src import craft, paint, pipeline

    implemented = {
        "full_book_generation": pipeline.solve,
        "page_level_repair": paint.Painter.paint_page,
        "cross_page_consistency": paint.Painter._review_book,
        "multilingual_generation": craft.language_problem,
    }
    claims = manifest()["capabilities"]

    assert claims["full_book_generation"] is True
    assert {name for name, claimed in claims.items() if claimed} == set(
        implemented
    )  # nothing claimed that has no code behind it
    assert set(claims) == set(implemented)  # and nothing the platform knows that this manifest leaves unsaid


def test_the_dockerfile_meets_the_platforms_policy() -> None:
    lines = [
        line.strip()
        for line in (PACKAGE / "Dockerfile").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    froms = [line for line in lines if line.upper().startswith("FROM ")]

    assert froms and all(re.fullmatch(r"FROM \S+@sha256:[0-9a-f]{64}", line) for line in froms)  # DF-FROM-PIN
    users = [line.split(None, 1)[1] for line in lines if line.upper().startswith("USER ")]
    assert users and re.fullmatch(r"[1-9][0-9]*(:[1-9][0-9]*)?", users[-1])  # DF-USER: a number, and not root
    text = "\n".join(lines)
    assert "docker.sock" not in text and "--network=host" not in text and "--security=insecure" not in text
    assert not re.search(r"^(CMD|ENTRYPOINT).*(pip|apt-get|npm|uv sync)", text, re.MULTILINE)  # DF-RUNTIME-INSTALL
    assert not re.search(r"^ADD\s+(https?://|git)", text, re.MULTILINE | re.IGNORECASE)
    assert (
        json.loads(next(line for line in lines if line.startswith("CMD ")).split(None, 1)[1])
        == manifest()["agent"]["entrypoint"].split()
    )


def test_the_lockfile_pins_everything_it_lists() -> None:
    entries = [
        line.strip()
        for line in (PACKAGE / "requirements.lock").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    assert all(
        re.fullmatch(
            r"[A-Za-z0-9._\-\[\]]+==[A-Za-z0-9.!+_\-]+(\s*;.*)?(\s*--hash=sha256:[0-9a-f]{64})*",
            e.replace("\\", "").strip(),
        )
        for e in entries
    )


def test_the_service_uses_the_standard_library_alone() -> None:
    allowed = set(sys.stdlib_module_names) | {"src"}
    imported: set[str] = set()
    for path in (PACKAGE / "src").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])

    assert imported <= allowed, (
        f"third-party imports: {sorted(imported - allowed)} (add them to requirements.lock and the Dockerfile)"
    )


def test_nothing_in_the_package_looks_like_a_credential() -> None:
    patterns = [
        r"sk-or-v1-[A-Za-z0-9]{20,}",
        r"sk-ant-[A-Za-z0-9_\-]{20,}",
        r"\bcpk_[A-Za-z0-9]{16,}",
        r"\btk[pas]_[A-Za-z0-9]{12,}",
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
        r"AKIA[0-9A-Z]{16}",
    ]
    found = [
        (p.name, pattern) for p in FILES for pattern in patterns if re.search(pattern, p.read_text(errors="ignore"))
    ]

    assert found == []


def test_the_entrypoint_starts_a_service_that_answers_and_stops_when_told_to() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "src.main"],
        cwd=PACKAGE,
        env={"PATH": os.environ.get("PATH", ""), "PORT": str(port), "PYTHONDONTWRITEBYTECODE": "1"},
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        body = None
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
                    body = json.loads(response.read())
                break
            except OSError:
                time.sleep(0.1)
        assert body == {
            "status": "ok",
            "protocol_version": "1.0",
            "agent_version": config.AGENT_VERSION,
            "supported_challenges": ["2D_WATERCOLOR"],
        }
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0  # a graceful stop is a clean exit
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        errors = process.stderr.read() if process.stderr else ""
    assert "Traceback" not in errors and '"event": "service.start"' in errors and '"event": "service.stop"' in errors


@pytest.mark.parametrize("name", ["README.md"])
def test_the_readme_says_how_to_use_the_package(name: str) -> None:
    text = (PACKAGE / name).read_text()

    for needle in (
        "/healthz",
        "/v1/solve",
        "BOOK_MODEL_PROXY_URL",
        "BOOK_ARTIFACT_UPLOAD_URL",
        "virtual_platform",
        "requirements.lock",
    ):
        assert needle in text, f"{name} does not mention {needle}"
    for code in (1010, 1020, 2010, 3010, 3020, 4020, 9010):
        assert str(code) in text
