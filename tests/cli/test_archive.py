"""The archive built from a package directory: what goes in, what never does, and that the bytes are repeatable."""

from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path

import pytest

from tisney_cli.archive import build_package, read_archive
from tisney_cli.client import ClientError

PACKAGE = {
    "agent_manifest.yaml": "agent: {}\n",
    "Dockerfile": "FROM scratch\n",
    "requirements.lock": "",
    "src/__init__.py": "",
    "src/main.py": "print('hello')\n",
    "src/hotkeys/list.py": "# code about hotkeys, not a key\n",
    "src/keys.json": json.dumps({"ss58Address": "public only"}),
    "docs/pem.md": "A line that mentions -----BEGIN PRIVATE KEY----- in passing.\n",
}
KEYFILE = json.dumps({"secretPhrase": "abandon " * 11 + "about", "ss58Address": "5..."})


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def names_in(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.namelist()


def test_the_package_holds_the_files_as_they_are(tmp_path: Path) -> None:
    package = build_package(write(tmp_path, PACKAGE))

    assert sorted(names_in(package.data)) == sorted(PACKAGE) and package.left_out == ()
    with zipfile.ZipFile(io.BytesIO(package.data)) as archive:
        assert all(archive.read(name).decode() == text for name, text in PACKAGE.items())


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        ".env.miner",
        "src/.ENV.local",
        "config/prod.env",
        ".envrc",
        ".git/config",
        "src/__pycache__/main.cpython-312.pyc",
        "src/main.pyc",
        ".pytest_cache/v/cache",
        ".ruff_cache/x",
        ".venv/lib/site.py",
        "venv/bin/python",
        "node_modules/x/index.js",
        ".idea/workspace.xml",
        ".DS_Store",
        "__MACOSX/x",
        "pkg.egg-info/PKG-INFO",
        "server.pem",
        "secrets/openrouter.key",
        "id_rsa",
        "id_ed25519.pub",
        ".netrc",
        ".ssh/config",
        ".bittensor/wallets/x",
        "coldkey",
        "coldkeypub.txt",
    ],
)
def test_caches_env_files_keys_and_wallets_are_left_out(tmp_path: Path, name: str) -> None:
    package = build_package(write(tmp_path, {**PACKAGE, name: "secret or junk"}))

    assert sorted(names_in(package.data)) == sorted(PACKAGE)
    assert b"secret or junk" not in b"".join(f.data for f in package.files)
    assert len(package.left_out) == 1 and name.startswith(package.left_out[0][0])


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("default", KEYFILE),
        ("src/miner1.json", KEYFILE),
        ("src/miner2", json.dumps({"privateKey": "0x00", "publicKey": "0x00"})),
        ("src/encrypted", "$NACL\x00\x01\x02"),
        ("src/vaulted", "$ANSIBLE_VAULT;1.1;AES256\n00"),
        ("src/identity", "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n"),
    ],
)
def test_key_material_is_left_out_whatever_the_file_is_called(tmp_path: Path, name: str, content: str) -> None:
    package = build_package(write(tmp_path, {**PACKAGE, name: content}))

    assert sorted(names_in(package.data)) == sorted(PACKAGE)
    assert package.left_out == ((name, "key or credential"),)


def test_a_wallet_folder_and_a_virtual_environment_are_left_out_under_any_name(tmp_path: Path) -> None:
    extra = {"mine/coldkeypub.txt": "{}", "mine/hotkeys/h": "x", "env311/pyvenv.cfg": "", "env311/lib/a.py": ""}
    package = build_package(write(tmp_path, {**PACKAGE, **extra}))

    assert sorted(names_in(package.data)) == sorted(PACKAGE)
    assert sorted(package.left_out) == [("env311/", "virtual environment"), ("mine/", "wallet")]


def test_the_same_files_give_the_same_bytes(tmp_path: Path) -> None:
    first = build_package(write(tmp_path / "a", PACKAGE))
    other = write(tmp_path / "b", dict(reversed(list(PACKAGE.items()))))
    os.utime(other / "src/main.py", (1_000_000_000, 1_000_000_000))

    assert build_package(other).data == first.data
    (other / "src/main.py").write_text("print('changed')\n")
    assert build_package(other).data != first.data


def test_a_folder_without_a_manifest_is_not_taken_for_a_package(tmp_path: Path) -> None:
    write(tmp_path, {"inner/agent_manifest.yaml": "", "notes.txt": "private"})

    with pytest.raises(ClientError, match="no agent_manifest.yaml"):
        build_package(tmp_path)


def test_a_link_is_refused_and_never_followed(tmp_path: Path) -> None:
    outside = write(tmp_path / "outside", {"secret.txt": "private"})
    package = write(tmp_path / "pkg", PACKAGE)
    (package / "src/link.txt").symlink_to(outside / "secret.txt")

    with pytest.raises(ClientError, match="symbolic link"):
        build_package(package)


def test_a_link_that_would_be_left_out_anyway_does_not_stop_the_build(tmp_path: Path) -> None:
    package = write(tmp_path / "pkg", PACKAGE)
    (package / ".venv").symlink_to(tmp_path)
    (package / ".env").symlink_to(tmp_path / "nowhere")

    assert sorted(names_in(build_package(package).data)) == sorted(PACKAGE)


def test_the_archive_being_saved_inside_the_folder_does_not_go_into_itself(tmp_path: Path) -> None:
    write(tmp_path, {**PACKAGE, "agent.zip": "PK old"})

    assert "agent.zip" not in names_in(build_package(tmp_path, skip=tmp_path / "agent.zip").data)


def test_a_key_in_a_file_is_found(tmp_path: Path) -> None:
    key = "sk-or-v1-" + "a" * 64
    package = build_package(write(tmp_path, {**PACKAGE, "src/config.py": f'KEY = "{key}"\n'}))

    assert package.files_holding(key) == ["src/config.py"]


@pytest.mark.parametrize("data", [b"PK\x03\x04rest", b"\x1f\x8b\x08rest"])
def test_an_archive_is_sent_as_it_is(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "mine.tar.gz"
    path.write_bytes(data)

    package = read_archive(path)
    assert (package.data, package.filename, package.files) == (data, "mine.tar.gz", ())


@pytest.mark.parametrize("content", [KEYFILE, "TISNEY_API_KEY=x\n", "", "PK\x05\x06"])
def test_a_file_that_is_not_an_archive_is_never_sent(tmp_path: Path, content: str) -> None:
    path = tmp_path / "default"
    path.write_text(content)

    with pytest.raises(ClientError, match="not a .zip or .tar.gz"):
        read_archive(path)
