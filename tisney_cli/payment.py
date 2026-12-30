"""The entry fee: paid once, written down before it is sent, and its reference proved from the chain.

* ``btcli`` signs and sends the transfer. This package never opens the coldkey, and hands ``btcli`` neither the provider key
  nor the miner's saved ``btcli`` settings (a default proxy or MEV shield there would wrap the call, and the platform only
  accepts a plain ``transfer_stake``).
* A payment reference is ``<block>:<index>``, where the call landed. It is read back from the finalized block itself, by the
  bytes of the call, so a wrong or outdated position is never used.
* The :class:`Ledger` holds one record per hotkey, written before the money moves. A run that dies half way is resumed from
  it, and a second payment is made only when the first can no longer land.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import click
import httpx

NETUID = 139
NETWORK = "finney"
RPC_URL = "https://entrypoint-finney.opentensor.ai:443"
RAO = 1_000_000_000
#: btcli signs a call that can land for 128 blocks; past that, plus a margin for nodes that lag, it never will
LANDING_BLOCKS = 128 + 22
#: how long a run that was killed may have waited at the password prompt before it signed (one hour of blocks)
UNSEEN_BLOCKS = 300
BLOCK_SECONDS = 12
READ_TIMEOUT = 60
#: the only ways btcli gets the coldkey password without asking for it
PASSWORD_VARIABLES = ("BT_WALLET_PASSWORD", "BT_WALLET_PASSWORD_FILE")
BTCLI_HELP = "Install it with: uv tool install 'bittensor==11.3.12' --with 'typer<0.29'"

#: storage prefix of ``System.Account``, whose value starts with the account's nonce
_ACCOUNTS = "0x26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9"
_REFERENCE = re.compile(r"([0-9]{1,18})[:-]([0-9]{1,9})")


class PaymentError(Exception):
    """The payment cannot go on; the message says why and is safe to show."""


class ChainUnavailable(PaymentError):
    """The chain could not be read. It says nothing about the payment."""


def canonical_reference(value: str) -> str:
    """``9821600-0012`` (btcli, explorers) and ``9821600:12`` are one position; the platform's spelling is the second."""
    match = _REFERENCE.fullmatch(value.strip())
    return value.strip() if match is None else f"{int(match[1])}:{int(match[2])}"


def alpha(rao: int) -> str:
    return f"{rao // RAO}.{rao % RAO:09d}"


def _public_key(address: str) -> bytes:
    from bittensor_wallet import Keypair  # heavy, and only needed once a payment is really made

    return bytes(Keypair(ss58_address=address).public_key)


# ------------------------------------------------------------------------------------------ what is paid
@dataclass(frozen=True)
class Transfer:
    """``SubtensorModule.transfer_stake``: this subnet's alpha, from the miner's position to the owner's coldkey."""

    coldkey: str
    hotkey: str
    owner: str
    amount_rao: int
    netuid: int = NETUID

    def is_in(self, extrinsic: bytes) -> bool:
        """Whether an encoded extrinsic is this transfer: signed by the coldkey, and ending in exactly these arguments."""
        netuid = self.netuid.to_bytes(2, "little")
        arguments = _public_key(self.owner) + _public_key(self.hotkey) + netuid + netuid
        arguments += self.amount_rao.to_bytes(8, "little")
        return extrinsic.endswith(arguments) and _public_key(self.coldkey) in extrinsic[:40]


# ------------------------------------------------------------------------------------------ the chain, read only
class Chain:
    """A public node over https: block heights and the extrinsics of finalized blocks."""

    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(timeout=httpx.Timeout(30.0, connect=15.0))

    def _ask(self, calls: list[tuple[str, list[Any]]]) -> list[Any]:
        body = [
            {"jsonrpc": "2.0", "id": i, "method": method, "params": params} for i, (method, params) in enumerate(calls)
        ]
        try:
            response = self._http.post(RPC_URL, json=body)
            response.raise_for_status()
            answers = {answer["id"]: answer["result"] for answer in response.json()}
            return [answers[i] for i in range(len(calls))]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            raise ChainUnavailable(f"The chain could not be read ({type(error).__name__}).") from None

    @staticmethod
    def _height(header: Any) -> int:
        try:
            return int(header["number"], 16)
        except (KeyError, TypeError, ValueError):
            raise ChainUnavailable("The chain gave no block height.") from None

    def head(self) -> int:
        return self._height(self._ask([("chain_getHeader", [])])[0])

    def finalized(self) -> int:
        block_hash = self._ask([("chain_getFinalizedHead", [])])[0]
        return self._height(self._ask([("chain_getHeader", [block_hash])])[0])

    def _hashes(self, numbers: list[int]) -> list[str]:
        hashes = self._ask([("chain_getBlockHash", [number]) for number in numbers])
        if not all(hashes):
            raise ChainUnavailable("The node does not have every block yet.")
        return hashes

    def _nonces(self, coldkey: str, numbers: list[int]) -> list[int]:
        """How many calls the coldkey had signed and landed, as of each block."""
        key = _public_key(coldkey)
        where = _ACCOUNTS + hashlib.blake2b(key, digest_size=16).hexdigest() + key.hex()
        values = self._ask([("state_getStorage", [where, block_hash]) for block_hash in self._hashes(numbers)])
        try:
            return [0 if v is None else int.from_bytes(bytes.fromhex(v[2:10]), "little") for v in values]
        except (TypeError, ValueError):
            raise ChainUnavailable("The chain gave no account state.") from None

    def _signed_in(self, coldkey: str, first: int, last: int) -> list[int]:
        """The blocks from ``first`` to ``last`` that hold a call signed by the coldkey: its nonce changes in no other."""

        def changed(low: int, high: int, at_low: int, at_high: int) -> list[int]:
            if at_low == at_high:
                return []
            if high - low == 1:
                return [high]
            middle = (low + high) // 2
            (at_middle,) = self._nonces(coldkey, [middle])
            return changed(low, middle, at_low, at_middle) + changed(middle, high, at_middle, at_high)

        before, after = self._nonces(coldkey, [first - 1, last])
        return changed(first - 1, last, before, after)

    def find(self, transfer: Transfer, first: int, last: int) -> list[str]:
        """The references of ``transfer`` in the blocks ``first`` to ``last``, which must be finalized."""
        if last < first:
            return []
        try:
            candidates = [first] if first == last else self._signed_in(transfer.coldkey, first, last)
        except ChainUnavailable:  # the node may have dropped the state of old blocks, but it keeps the blocks
            candidates = list(range(first, last + 1))
        found = []
        for start in range(0, len(candidates), 5):  # a block is large, and nodes are slow to send many at once
            numbers = candidates[start : start + 5]
            blocks = self._ask([("chain_getBlock", [block_hash]) for block_hash in self._hashes(numbers)])
            for number, block in zip(numbers, blocks, strict=True):
                try:
                    extrinsics = [bytes.fromhex(item.removeprefix("0x")) for item in block["block"]["extrinsics"]]
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise ChainUnavailable(f"Block {number} could not be read.") from None
                found += [f"{number}:{index}" for index, data in enumerate(extrinsics) if transfer.is_in(data)]
        return found


# ------------------------------------------------------------------------------------------ what was paid
@dataclass(frozen=True)
class Record:
    state: str  # "paying": sent, or about to be; "paid": the reference is known; "used": an upload took it
    coldkey: str
    hotkey: str
    owner: str
    amount_rao: int
    start_block: int
    last_block: int | None = None  # the head when btcli ended without a clear result
    reference: str | None = None
    archive_sha256: str | None = None
    submission: str | None = None
    updated_at: str = ""

    @property
    def transfer(self) -> Transfer:
        return Transfer(self.coldkey, self.hotkey, self.owner, self.amount_rao)


class Ledger:
    def __init__(self, hotkey: str, root: Path | None = None) -> None:
        self.path = (root or Path.home() / ".tisney" / "payments") / f"{hotkey}.json"

    @contextmanager
    def locked(self) -> Iterator[int]:
        """One payment at a time for a hotkey. btcli inherits the lock, so it holds even if this process is killed."""
        import fcntl  # not on Windows, where the other commands still work

        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PaymentError("Another 'tisney submit' for this hotkey is still running.") from None
            yield descriptor
        finally:
            os.close(descriptor)

    def read(self) -> Record | None:
        try:
            return Record(**json.loads(self.path.read_text()))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError):
            # never taken for "nothing was paid"
            raise PaymentError(
                f"The payment record {self.path} cannot be read. Look at it before paying again."
            ) from None

    def write(self, record: Record) -> Record:
        """On the disk, whole, before this returns."""
        record = replace(record, updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        temporary = self.path.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as out:
            json.dump(asdict(record), out, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, self.path)
        folder = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
        return record

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


# ------------------------------------------------------------------------------------------ btcli
@dataclass(frozen=True)
class Outcome:
    """What btcli said about the payment. Neither ``reference`` nor ``not_paid``: it is not known whether it was sent."""

    reference: str | None = None
    not_paid: bool = False
    message: str = ""
    no_connection: bool = False  # with not_paid: btcli never reached the chain, so trying again is safe


class Btcli:
    def __init__(self, wallet: str, wallet_path: str | None) -> None:
        program = shutil.which("btcli")
        if program is None:
            raise PaymentError(f"btcli is needed to pay the fee and was not found. {BTCLI_HELP}")
        self._program = program
        self._wallet_name, self._wallet_path = wallet, wallet_path
        self._wallet = ["-w", wallet, *(["--wallet-path", wallet_path] if wallet_path else [])]
        kept = PASSWORD_VARIABLES
        self._environment = {
            name: value
            for name, value in os.environ.items()
            if name != "TISNEY_API_KEY" and (not name.startswith("BT_") or name in kept)
        } | {"BTCLI_CONFIG": os.devnull}

    def _read(self, *arguments: str) -> Any:
        command = [self._program, "--json", *arguments, "--network", NETWORK]
        try:
            done = subprocess.run(
                command, env=self._environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=READ_TIMEOUT
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PaymentError(f"btcli did not answer ({type(error).__name__}); nothing was paid.") from None
        try:
            if done.returncode == 0:
                return json.loads(done.stdout, parse_float=Decimal)
        except ValueError:
            pass
        said = _error_text(done.stderr) or "no usable answer"
        raise PaymentError(f"btcli {' '.join(arguments[:2])} failed: {said}. Nothing was paid. {BTCLI_HELP}")

    def owner(self) -> str:
        """The coldkey that owns the subnet, as the chain has it now."""
        answer = self._read("subnets", "show", str(NETUID))
        owner = answer.get("owner_coldkey") if isinstance(answer, dict) and answer.get("netuid") == NETUID else None
        if not isinstance(owner, str) or not owner:
            raise PaymentError(f"btcli did not name the owner of subnet {NETUID}; nothing was paid.")
        return owner

    def available_rao(self, coldkey: str, hotkey: str) -> int:
        """The unlocked alpha of the coldkey on this hotkey and subnet."""
        answer = self._read("stake", "list", "--coldkey", coldkey)
        try:
            held = [p["available_amount"] for p in answer if p["netuid"] == NETUID and p["hotkey"] == hotkey]
            return int(sum(Decimal(amount) for amount in held) * RAO)
        except (KeyError, TypeError, ArithmeticError):
            raise PaymentError("btcli gave a stake list that could not be read; nothing was paid.") from None

    def _transfer(self, transfer: Transfer) -> list[str]:
        return [
            *("tx", "transfer-stake", "--dest-coldkey", transfer.owner, "--hotkey", transfer.hotkey),
            *("--origin-netuid", str(transfer.netuid), "--dest-netuid", str(transfer.netuid)),
            *("--amount-alpha", alpha(transfer.amount_rao), "--no-mev-shield", *self._wallet),
        ]

    def check(self, transfer: Transfer) -> Decimal | None:
        """Have btcli plan the payment without signing, and compare the plan with what is meant. Returns the network fee."""
        plan = self._read(*self._transfer(transfer), "--dry-run")
        try:
            arguments = plan["args"]
            meant = (
                plan["op"] == "transfer_stake"
                and plan["ok"] is True
                and plan["shielded"] is False
                and plan["signer_address"] == transfer.coldkey
                and arguments["dest_coldkey_ss58"] == transfer.owner
                and arguments["hotkey_ss58"] == transfer.hotkey
                and arguments["origin_netuid"] == arguments["dest_netuid"] == transfer.netuid
                and arguments["dest_hotkey_ss58"] is None
                and Decimal(arguments["amount_alpha"]) * RAO == transfer.amount_rao
            )
        except (KeyError, TypeError, ArithmeticError):
            meant = False
        if not meant:
            raise PaymentError(f"btcli would not send the payment that was asked for; nothing was paid. {BTCLI_HELP}")
        fee = plan.get("fee_tao")
        return fee if isinstance(fee, Decimal) else None

    def _must_ask(self) -> bool:
        """Whether btcli cannot sign without asking: the coldkey is encrypted and no password is handed over."""
        if any(name in self._environment for name in PASSWORD_VARIABLES):
            return False
        from bittensor_wallet import Wallet

        try:
            where = {"path": self._wallet_path} if self._wallet_path else {}
            return bool(Wallet(name=self._wallet_name, **where).coldkey_file.is_encrypted())
        except Exception:  # bittensor_wallet raises its own types; not knowing is "no"
            return False

    def pay(self, transfer: Transfer, lock: int) -> Outcome:
        """Sign and send. btcli asks for the coldkey password itself, on the terminal."""
        command = [self._program, "--json", *self._transfer(transfer), "--network", NETWORK, "--yes"]
        must_ask = self._must_ask()
        try:
            process = subprocess.Popen(
                command, env=self._environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(lock,)
            )
        except OSError as error:
            return Outcome(not_paid=True, message=f"btcli could not be started ({type(error).__name__})")
        assert process.stdout is not None and process.stderr is not None
        # Ctrl+C reaches btcli, which decides whether it can still stop; what it did is recorded either way
        in_main = threading.current_thread() is threading.main_thread()
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN) if in_main else None
        try:
            said = bytearray()
            relay = threading.Thread(target=_relay, args=(process.stderr.fileno(), said), daemon=True)
            relay.start()
            output = process.stdout.read()
            process.wait()
            relay.join(timeout=5)
        finally:
            if in_main:
                signal.signal(signal.SIGINT, previous)
        error = _error_text(bytes(said))
        # Nothing but the error was printed, so no password was asked for, so nothing can have been signed.
        if must_ask and process.returncode and not output.strip() and not relay.is_alive() and _is_only_an_error(said):
            return Outcome(not_paid=True, message=error, no_connection=error.startswith("could not reach"))
        return _outcome(output, error)


def _relay(source: int, kept: bytearray) -> None:
    """Show btcli's messages (and its password prompt) as they come, and keep them."""
    while chunk := os.read(source, 1024):
        kept += chunk
        click.echo(chunk, err=True, nl=False)


def _error_text(stderr: bytes) -> str:
    """The last ``{"error": ...}`` btcli printed; it may stand after a prompt."""
    text = stderr.decode("utf-8", "replace")
    decoder, message = json.JSONDecoder(), ""
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("error"), str):
            message = value["error"]
    return " ".join(message.split())[:500]


def _is_only_an_error(stderr: bytes) -> bool:
    try:
        value = json.loads(stderr)
    except ValueError:
        return False
    return isinstance(value, dict) and isinstance(value.get("error"), str)


def _outcome(output: bytes, error: str) -> Outcome:
    try:
        result = json.loads(output)
    except ValueError:
        result = None
    if not isinstance(result, dict) or not isinstance(result.get("success"), bool):
        # the one failure that certainly came before anything was signed
        return Outcome(not_paid=error.startswith("wrong password"), message=error or "btcli gave no result")
    message = str(result.get("message") or error)
    reference = result.get("extrinsic_id")
    if result["success"]:
        if isinstance(reference, str) and _REFERENCE.fullmatch(reference):
            return Outcome(reference=canonical_reference(reference), message=message)
        return Outcome(message="btcli sent the payment but did not say where it landed")
    data = result.get("data")
    unknown = isinstance(data, dict) and bool(data.get("submission_outcome_unknown"))
    return Outcome(not_paid=not unknown, message=message)


# ------------------------------------------------------------------------------------------ where it landed
def locate(chain: Chain, record: Record) -> tuple[str | None, int]:
    """Where the payment of ``record`` landed, or ``None`` and the blocks to wait until it no longer can (0: it never did)."""
    last = record.last_block if record.last_block is not None else record.start_block + UNSEEN_BLOCKS
    deadline = last + LANDING_BLOCKS
    finalized = chain.finalized()
    found = chain.find(record.transfer, record.start_block, min(finalized, deadline))
    if found:
        return found[0], 0
    return None, max(0, deadline - finalized)


def settle(chain: Chain, record: Record, *, attempts: int = 30, pause: float = 6.0) -> str:
    """The reference of a payment btcli reported, read from the block once that block is final."""
    assert record.reference is not None
    block = int(record.reference.split(":")[0])
    for attempt in range(attempts):
        if attempt:
            time.sleep(pause)
        try:
            finalized = chain.finalized()
            if finalized < block:
                continue
            if record.reference in chain.find(record.transfer, block, block):
                return record.reference
            # the chain chose another branch: the same signed call is in another block, or on its way into one
            last = min(finalized, record.start_block + UNSEEN_BLOCKS + LANDING_BLOCKS)
            found = chain.find(record.transfer, record.start_block, last)
        except ChainUnavailable:
            continue
        if found:
            return found[0]
    raise PaymentError("The payment was sent, but its place in a finalized block could not be read yet.")
