"""``tisney submit``: check everything that is free to check, pay the entry fee, prove the payment, upload.

The order is the point. Nothing is paid until the package, the key, the round, the cooldown, the balance and the platform's
own payment check are known to be good; nothing is uploaded until the platform itself says the payment reference is usable.
A run that stops after paying is finished by running the same command again: the payment is on record and is not made twice.
"""

from __future__ import annotations

import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path

import click
import httpx

from tisney_cli.archive import MANIFEST, Package
from tisney_cli.client import PlatformClient, check_payment_ref, may_carry_a_key
from tisney_cli.commands import (
    API_KEY_ENV,
    _api_key,
    _api_key_option,
    _describe,
    _expect,
    _explain,
    _items,
    _json_object,
    _load_hotkey,
    _load_package,
    _local_errors,
    _reaching_server,
    _say,
    _send,
    _server,
    _server_options,
    _warn_of_a_visible_key,
)
from tisney_cli.payment import (
    BLOCK_SECONDS,
    NETUID,
    RAO,
    Btcli,
    Chain,
    Ledger,
    PaymentError,
    Record,
    Transfer,
    alpha,
    canonical_reference,
    locate,
    settle,
)

#: the platform's upload limit (provisional); checked here so that nobody pays for an upload that is certain to be refused
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
REQUIRED_FILES = (MANIFEST, "Dockerfile")
PROVIDERS = {"sk-or-v1-": "OpenRouter", "cpk_": "Chutes"}
#: how often, and how many times, the platform is asked about a payment (it allows 30 such questions an hour)
CONFIRM_PAUSE = 30
CONFIRM_ATTEMPTS = 20
#: how often a payment is tried when btcli cannot reach the chain (nothing is signed then), and the pause between
PAY_ATTEMPTS = 4
PAY_PAUSE = 10
#: a well-formed reference that is no payment: the answer shows whether the platform can check payments now
PROBE = "0:0"


# ------------------------------------------------------------------------------------------ before anything is paid
def _check_package(package: Package) -> None:
    size = len(package.data)
    if size > MAX_ARCHIVE_BYTES:
        raise click.ClickException(f"The package is {size} bytes; the platform takes at most {MAX_ARCHIVE_BYTES}.")
    names = {file.name for file in package.files}
    if package.files and (missing := [name for name in REQUIRED_FILES if name not in names]):
        raise click.ClickException(f"The package has no {' and no '.join(missing)} at its root.")
    _say(f"  size: ok, {size / 1024:.1f} KiB of {MAX_ARCHIVE_BYTES // (1024 * 1024)} MiB")


def _check_key(key: str, package: Package) -> None:
    provider = next((name for prefix, name in PROVIDERS.items() if key.startswith(prefix)), None)
    if provider is None:
        raise click.ClickException(
            f"The API key is not an OpenRouter (sk-or-v1-...) or Chutes (cpk_...) key. Check --api-key or ${API_KEY_ENV}."
        )
    if holders := package.files_holding(key):
        raise click.ClickException(
            f"Your API key is inside the package ({', '.join(holders)}). Remove it from the files."
        )
    _say(f"api key: present, {provider} (the platform tests it at the upload, before the fee is used up)")


def _check_platform(client: PlatformClient, max_fee: int) -> int:
    """The fee, once the platform is known to take an upload from this hotkey now."""
    body = _expect(client.cooldown(), "eligible")
    current = body.get("round")
    if "round" in body and not (isinstance(current, dict) and current.get("uploads_open")):
        opens = current.get("opens_at") if isinstance(current, dict) else None
        raise PaymentError(f"No round is open for uploads now{f'; the next opens at {opens}' if opens else ''}.")
    if not body["eligible"]:
        raise PaymentError(
            f"This hotkey is in its cooldown: the next upload is possible in {body.get('retry_after_seconds')} s."
        )
    fee = body.get("fee_alpha_rao")
    if not isinstance(fee, int) or isinstance(fee, bool) or fee <= 0:
        raise PaymentError("The platform did not say what an upload costs.")
    if fee > max_fee:
        raise PaymentError(f"The fee is {alpha(fee)} alpha, more than --max-fee allows ({alpha(max_fee)}).")
    until = f" until {current.get('closes_at')}" if isinstance(current, dict) else ""
    _say(f"platform: uploads are open{until}, no cooldown, fee {alpha(fee)} alpha")
    return fee


def _check_payments_work(client: PlatformClient) -> None:
    """The hotkey is registered and the platform can read the chain; otherwise a payment could not be used."""
    response = client.payment(PROBE)
    if response.status_code != 200:
        _explain(response)
        raise PaymentError("The platform cannot check a payment of this hotkey now.")
    for credit in _items(_expect(client.credits(), "credits")["credits"]):
        raise PaymentError(
            f"You have a credit, so there is no need to pay: add --payment-ref {credit.get('reference')}"
        )


def _coldkey_address(wallet: str, wallet_path: str | None) -> str:
    """The public address only: the coldkey itself is opened by btcli and by nothing here."""
    from bittensor_wallet import Wallet

    try:
        return Wallet(name=wallet, **({"path": wallet_path} if wallet_path else {})).coldkeypub.ss58_address
    except Exception as error:  # bittensor_wallet raises its own types
        raise PaymentError(f"Cannot read the coldkey's public address of wallet '{wallet}': {error}") from None


# ------------------------------------------------------------------------------------------ the payment
def _plan(btcli: Btcli, coldkey: str, hotkey: str, fee: int) -> Transfer:
    """What would be paid, checked against the chain, and shown."""
    with ThreadPoolExecutor() as pool:
        asked_owner, asked_balance = pool.submit(btcli.owner), pool.submit(btcli.available_rao, coldkey, hotkey)
        owner, available = asked_owner.result(), asked_balance.result()
    if available < fee:
        raise PaymentError(
            f"This hotkey holds {alpha(available)} alpha that can be moved on subnet {NETUID}; the fee is {alpha(fee)}."
        )
    transfer = Transfer(coldkey, hotkey, owner, fee)
    network_fee = btcli.check(transfer)
    click.echo("payment:")
    _say(f"  amount   {alpha(fee)} alpha of subnet {NETUID} (you hold {alpha(available)})")
    _say(f"  from     {coldkey} (your coldkey)")
    _say(f"  hotkey   {hotkey}")
    _say(f"  to       {owner} (owner of subnet {NETUID}, read from the chain)")
    if network_fee is not None:
        _say(f"  network  {network_fee:f} TAO")
    return transfer


def _pay(btcli: Btcli, chain: Chain, ledger: Ledger, lock: int, transfer: Transfer) -> Record:
    record = Record("paying", transfer.coldkey, transfer.hotkey, transfer.owner, transfer.amount_rao, chain.head())
    click.echo("paying: type your coldkey password when btcli asks for it")
    for attempts_left in reversed(range(PAY_ATTEMPTS)):
        ledger.write(record)  # before the money moves
        outcome = btcli.pay(transfer, lock)
        if not outcome.no_connection or not attempts_left:
            break
        ledger.clear()  # nothing was signed: a Ctrl+C during the pause must not look like a payment
        _say(f"  no connection to the chain, so nothing was paid; trying again in {PAY_PAUSE} s")
        time.sleep(PAY_PAUSE)
    if outcome.reference is not None:
        _say(f"paid: payment reference {outcome.reference}")  # shown first: a full disk must not hide it
        return ledger.write(replace(record, state="paid", reference=outcome.reference))
    if outcome.not_paid:
        ledger.clear()
        raise PaymentError(f"Nothing was paid: {outcome.message}")
    try:
        ledger.write(replace(record, last_block=chain.head()))
    except PaymentError:
        pass  # the record stays, with the longer wait
    raise PaymentError(
        f"It is not known whether the payment was sent ({outcome.message}). Run the same command again: it looks for the "
        "payment on the chain first and does not pay twice."
    )


def _recorded(chain: Chain, ledger: Ledger) -> Record | None:
    """The payment of an earlier run that no upload has used, found on the chain if that run never learned where it is."""
    record = ledger.read()
    if record is None or record.state == "used":
        return None
    if record.state == "paid":
        _say(f"payment: using the one already made, {record.reference}")
        return record
    click.echo("payment: an earlier run may have paid; looking on the chain")
    reference, blocks = locate(chain, record)
    if reference is not None:
        _say(f"payment: found, {reference}")
        return ledger.write(replace(record, state="paid", reference=reference))
    if blocks:
        minutes = -(-blocks * BLOCK_SECONDS // 60)
        raise PaymentError(
            f"An earlier payment is not on the chain, but could still land for about {minutes} min. Nothing was paid now; "
            "run the same command again after that."
        )
    click.echo("payment: the earlier one never reached the chain, so nothing was spent")
    ledger.clear()
    return None


def _settled(chain: Chain, ledger: Ledger, record: Record) -> Record:
    click.echo("confirming on the chain: waiting for the block to be final")
    try:
        reference = settle(chain, record)
    except PaymentError as error:
        _say(f"  {error} The platform's own check decides.")
        return record
    if reference != record.reference:
        _say(f"  the payment moved to another block: {reference}")
        record = ledger.write(replace(record, reference=reference))
    _say(f"  final: {reference} is your transfer, with the right amount and receiver")
    return record


def _confirm(client: PlatformClient, reference: str, kept_in: Path | None) -> str | None:
    """Wait until the platform says the reference is usable: ``None``. A used one gives the submission that used it."""
    click.echo("confirming with the platform")
    for attempt in range(CONFIRM_ATTEMPTS):
        pause = CONFIRM_PAUSE
        try:
            response = client.payment(reference)
        except httpx.HTTPError as error:
            trouble = f"cannot reach the server ({type(error).__name__})"
        else:
            body = _json_object(response)
            if response.status_code == 200 and body is not None and "usable" in body:
                if body["usable"] is True:
                    _say(f"  payment reference {reference}: CONFIRMED, usable for one upload")
                    return None
                if body.get("reason") == "already_consumed":
                    return str(body.get("consumed_by"))
                if body.get("reason") != "pending":
                    give_up = (
                        f" Its record is {kept_in}: remove that file only to give this payment up." if kept_in else ""
                    )
                    raise PaymentError(
                        f"The platform does not accept payment reference {reference} ({body.get('reason')}): "
                        f"{body.get('message')}{give_up}"
                    )
                trouble = "not final for the platform yet"
            elif response.status_code == 429 or response.status_code >= 500:
                trouble = f"HTTP {response.status_code}"
                after = response.headers.get("retry-after", "")
                pause = max(pause, int(after)) if after.isdigit() else pause
            else:
                _explain(response)
                raise PaymentError(f"The platform refused to check payment reference {reference}.")
        if attempt + 1 < CONFIRM_ATTEMPTS and pause <= 300:
            _say(f"  {trouble}; asking again in {pause} s")
            time.sleep(pause)
        else:
            break
    raise PaymentError(f"The platform has not confirmed payment reference {reference} yet. Nothing was uploaded.")


# ------------------------------------------------------------------------------------------ the command
def _fee_limit(_: click.Context, __: click.Parameter, value: str) -> int:
    try:
        limit = Decimal(value) * RAO
        if limit > 0 and limit == int(limit):
            return int(limit)
    except (InvalidOperation, ValueError, OverflowError):
        pass
    raise click.BadParameter("give an amount of alpha, such as 10")


def _agent(path: Path | None, agent_path: Path | None) -> Path:
    """The one package that was named. There is no default: what is paid for is always said."""
    if path is not None and agent_path is not None:
        raise click.UsageError("Give the agent once: either --agent-path or PATH, not both.")
    chosen = agent_path if agent_path is not None else path
    if chosen is None:
        raise click.UsageError("Give the agent to submit: --agent-path <directory, .zip or .tar.gz>.")
    return chosen


@click.command(
    name="submit",
    short_help="Pay the entry fee, confirm the payment and upload, in one go.",
    help=(
        "Check the package and the API key, pay the entry fee to the subnet owner's coldkey, confirm the payment reference "
        "on the chain and with the platform, and upload.\n\n"
        "--agent-path is the agent: a package directory (the archive is built for you), a .zip or a .tar.gz. PATH is a short way "
        "to say the same.\n\n"
        f"The API key is taken from --api-key, else ${API_KEY_ENV}, else a hidden prompt.\n\n"
        "You are asked before anything is paid. btcli makes the payment and asks for your coldkey password. If the command "
        "stops after paying, run it again: the payment is on record in ~/.tisney/payments and is not made twice."
    ),
    epilog="\b\nExamples:\n  tisney submit --agent-path reference_agent --wallet <name> --hotkey <name> --dry-run\n"
    "  tisney submit --agent-path reference_agent --wallet <name> --hotkey <name>\n"
    "  tisney submit --agent-path reference_agent --wallet <name> --hotkey <name> --api-key <key>",
)
@click.argument("path", required=False, type=click.Path(exists=True, path_type=Path))
@click.option(
    "--agent-path",
    type=click.Path(exists=True, path_type=Path),
    help="The agent to submit: its directory, .zip or .tar.gz.",
)
@_api_key_option
@click.option("--dry-run", is_flag=True, help="Do every check and show the payment. Nothing is paid or uploaded.")
@click.option("--yes", "-y", is_flag=True, help="Pay without asking.")
@click.option(
    "--max-fee", default="10", show_default=True, callback=_fee_limit, metavar="ALPHA", help="Refuse a higher fee."
)
@click.option("--payment-ref", help="Use this payment or credit instead of paying.")
@_server_options
def submit(
    path: Path | None,
    agent_path: Path | None,
    api_key: str | None,
    dry_run: bool,
    yes: bool,
    max_fee: int,
    payment_ref: str | None,
    url: str | None,
    wallet: str,
    hotkey: str,
    wallet_path: str | None,
) -> None:
    agent = _agent(path, agent_path)
    _warn_of_a_visible_key(api_key)
    server = _server(url)
    if not may_carry_a_key(server):
        raise click.UsageError("Refusing to send your API key over plain http to this host. Use https://.")
    if payment_ref is not None:
        with _local_errors():
            payment_ref = canonical_reference(check_payment_ref(payment_ref))
    _say(f"agent: {agent.resolve()}")
    package = _load_package(agent, None)
    _describe(package)
    _check_package(package)
    key = _api_key(api_key)
    _check_key(key, package)
    signer = _load_hotkey(wallet, hotkey, wallet_path)
    digest = hashlib.sha256(package.data).hexdigest()

    try:
        with PlatformClient(server, signer) as client, _reaching_server():
            ledger = Ledger(client.hotkey)
            with ledger.locked() as lock:
                submission = _run(client, ledger, lock, digest, dry_run, yes, max_fee, payment_ref, wallet, wallet_path)
                if submission is None:
                    return
                reference, record = submission
                if record is not None:
                    record = ledger.write(replace(record, archive_sha256=digest))
                try:
                    accepted = _send(server, signer, package, key, reference)
                except click.exceptions.Exit:
                    _say(
                        f"Payment reference {reference} is kept. Run the same command again to use it; you do not pay twice."
                    )
                    raise
                if record is not None:
                    ledger.write(replace(record, state="used", submission=str(accepted.get("id"))))
    except PaymentError as error:
        raise click.ClickException(str(error)) from None


def _run(
    client: PlatformClient,
    ledger: Ledger,
    lock: int,
    digest: str,
    dry_run: bool,
    yes: bool,
    max_fee: int,
    payment_ref: str | None,
    wallet: str,
    wallet_path: str | None,
) -> tuple[str, Record | None] | None:
    """A reference the platform has confirmed, and its record if the payment was made here. ``None``: there is nothing to upload."""
    chain = Chain()
    record = None if payment_ref is not None else _recorded(chain, ledger)
    if payment_ref is None and record is None:
        fee = _check_platform(client, max_fee)
        _check_payments_work(client)
        btcli = Btcli(wallet, wallet_path)
        transfer = _plan(btcli, _coldkey_address(wallet, wallet_path), client.hotkey, fee)
        if dry_run:
            click.echo("dry run: every check passed; nothing was paid or uploaded")
            return None
        if not yes:
            click.confirm("This payment cannot be undone. Pay and upload?", abort=True)
        record = _pay(btcli, chain, ledger, lock, transfer)
    if record is not None:
        record = _settled(chain, ledger, record)
        assert record.reference is not None
        payment_ref = record.reference
    assert payment_ref is not None

    if (used_by := _confirm(client, payment_ref, None if record is None else ledger.path)) is not None:
        if record is None:
            raise PaymentError(f"Payment reference {payment_ref} was already used by submission {used_by}.")
        ledger.write(replace(record, state="used", submission=used_by))
        if record.archive_sha256 != digest:
            raise PaymentError(
                f"Payment reference {payment_ref} was already used by submission {used_by}. "
                "Run the command again to pay for a new upload."
            )
        _say(f"your earlier upload of these files was accepted: submission {used_by}")
        _say(f"follow it with: tisney status {used_by} --wait")
        return None
    if dry_run:
        click.echo("dry run: the payment is ready to use; nothing was uploaded")
        return None
    return payment_ref, record
