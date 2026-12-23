"""The archive that is uploaded: built from a package directory, or one the miner made already.

Building from a directory leaves out what must never be sent (``.env`` files, private keys, wallets) and what a package does
not need (version control, caches, virtual environments, editor files). The same files always give the same bytes, so that
repeating an upload whose answer was lost is recognised by the platform as the same attempt and is not charged again.
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from tisney_cli.client import ClientError

MANIFEST = "agent_manifest.yaml"
#: the platform's development limits; they only stop a wrong directory from being read into memory
MAX_FILES = 5_000
MAX_UNPACKED_BYTES = 100 * 1024 * 1024

_VCS, _CACHE, _VENV, _ENV = "version control", "cache", "virtual environment", "environment file"
_EDITOR, _KEY, _WALLET = "editor or system file", "key or credential", "wallet"

_LEFT_OUT_DIRS = {
    **dict.fromkeys((".git", ".hg", ".svn"), _VCS),
    **dict.fromkeys(
        ("__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".hypothesis", ".cache", ".tox", ".nox"), _CACHE
    ),
    **dict.fromkeys((".venv", "venv"), _VENV),
    "node_modules": "installed dependencies",
    **dict.fromkeys((".idea", ".vscode", "__macosx"), _EDITOR),
    ".env": _ENV,
    **dict.fromkeys((".ssh", ".aws", ".gnupg"), _KEY),
    ".bittensor": _WALLET,
}
#: matched against the file name in lower case
_LEFT_OUT_FILES = (
    (_ENV, (".env", ".env.*", "*.env", ".envrc")),
    (
        _KEY,
        ("*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*")
        + (".netrc", ".npmrc", ".pypirc", ".git-credentials"),
    ),
    (_WALLET, ("coldkey", "coldkeypub.txt", "hotkeypub.txt")),
    (_CACHE, ("*.pyc", "*.pyo", ".coverage")),
    (_EDITOR, (".ds_store", "thumbs.db", "*.swp")),
)
_KEYFILE_FIELDS = ("secretPhrase", "secretSeed", "privateKey")


@dataclass(frozen=True)
class PackageFile:
    name: str
    data: bytes
    executable: bool


@dataclass(frozen=True)
class Package:
    data: bytes  # the bytes that are uploaded
    filename: str
    files: tuple[PackageFile, ...] = ()  # empty for an archive the miner made
    left_out: tuple[tuple[str, str], ...] = ()  # (path, why)

    def files_holding(self, secret: str) -> list[str]:
        """The files of a package built here that contain ``secret``, in their text or their name."""
        needle = secret.encode("utf-8")
        return [f.name for f in self.files if needle in f.data or secret in f.name]


def read_archive(path: Path) -> Package:
    """An archive made by the miner, sent exactly as it is. Only its kind is looked at, so that a stray file (a wallet, a
    ``.env``) is never uploaded by mistake."""
    try:
        data = path.read_bytes()
    except OSError as error:
        raise ClientError(f"Cannot read {path}: {error.strerror}") from None
    if not data.startswith((b"PK\x03\x04", b"\x1f\x8b")):
        raise ClientError(f"{path.name} is not a .zip or .tar.gz archive (give an archive or a package directory).")
    return Package(data, path.name)


def build_package(directory: Path, *, skip: Path | None = None) -> Package:
    """Zip a package directory. ``skip`` is a file that must not go in (where the archive itself is being saved)."""
    if not (directory / MANIFEST).is_file():
        raise ClientError(f"{directory} has no {MANIFEST}: give the folder of your agent package itself.")
    files: list[PackageFile] = []
    left_out: list[tuple[str, str]] = []
    skipped = None if skip is None else skip.resolve()
    total = 0

    def walk(folder: Path, prefix: str) -> None:
        nonlocal total
        with os.scandir(folder) as entries:
            found = sorted(entries, key=lambda e: e.name)
        for entry in found:
            name, path = prefix + entry.name, folder / entry.name
            if entry.is_symlink():
                reason = _LEFT_OUT_DIRS.get(entry.name.lower()) or _why_by_name(entry.name)
                if not reason:
                    raise ClientError(f"{name} is a symbolic link, which a package may not hold: put the file there.")
                left_out.append((name, reason))
            elif entry.is_dir():
                if reason := _why_folder(path):
                    left_out.append((name + "/", reason))
                else:
                    walk(path, name + "/")
            elif not entry.is_file():
                raise ClientError(f"{name} is not a regular file, which a package may not hold.")
            elif skipped is not None and path.resolve() == skipped:
                continue
            elif reason := _why_by_name(entry.name):
                left_out.append((name, reason))
            else:
                status = entry.stat()
                total += status.st_size
                if total > MAX_UNPACKED_BYTES or len(files) >= MAX_FILES:
                    raise ClientError(
                        f"{directory} holds more than {MAX_FILES} files or {MAX_UNPACKED_BYTES} bytes: "
                        "is this the folder of your agent package?"
                    )
                data = path.read_bytes()
                if _is_key_material(data):
                    left_out.append((name, _KEY))
                else:
                    files.append(PackageFile(name, data, bool(status.st_mode & 0o111)))

    try:
        walk(directory, "")
        packed = _zip(files)
    except OSError as error:
        raise ClientError(f"Cannot read {error.filename}: {error.strerror}") from None
    except UnicodeError:
        raise ClientError("A file name in the package is not valid UTF-8.") from None
    return Package(packed, "agent.zip", tuple(files), tuple(left_out))


def _why_folder(path: Path) -> str | None:
    name = path.name.lower()
    if reason := _LEFT_OUT_DIRS.get(name):
        return reason
    if name.endswith(".egg-info"):
        return "build output"
    if (path / "pyvenv.cfg").is_file():
        return _VENV
    if (path / "coldkey").is_file() or (path / "coldkeypub.txt").is_file():
        return _WALLET
    return None


def _why_by_name(name: str) -> str | None:
    lowered = name.lower()
    for reason, patterns in _LEFT_OUT_FILES:
        if any(fnmatchcase(lowered, pattern) for pattern in patterns):
            return reason
    return None


def _is_key_material(data: bytes) -> bool:
    """A wallet key file or a private key, whatever it is called: a Bittensor hotkey file is named after the hotkey."""
    head = data[:64].lstrip()
    if head.startswith((b"$NACL", b"$ANSIBLE_VAULT")):  # an encrypted wallet key
        return True
    if head.startswith(b"-----BEGIN ") and b"PRIVATE KEY" in data[:100]:
        return True
    if not head.startswith(b"{") or len(data) > 64 * 1024:
        return False
    try:
        parsed = json.loads(data)
    except (ValueError, RecursionError):
        return False
    return isinstance(parsed, dict) and any(field in parsed for field in _KEYFILE_FIELDS)


def _zip(files: list[PackageFile]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for file in files:
            info = zipfile.ZipInfo(file.name, date_time=(1980, 1, 1, 0, 0, 0))  # no clock in the bytes
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (0o100755 if file.executable else 0o100644) << 16
            archive.writestr(info, file.data)
    return buffer.getvalue()
