"""``tisney upload``, ``status``, ``checks``, ``cooldown``, ``payment`` and ``credits``: the miner's side of the platform.

Exit status: 0 done; 1 the platform refused, or the answer is bad news (screening failed, payment not usable); 2 the command
line was wrong or the server could not be reached.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import time
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import click
import httpx

from tisney_cli.archive import Package, build_package, read_archive
from tisney_cli.client import (
    ClientError,
    PlatformClient,
    Signer,
    check_payment_ref,
    check_submission_id,
    may_carry_a_key,
    parse_server_url,
)

API_KEY_ENV = "TISNEY_API_KEY"
URL_ENV = "TISNEY_URL"
#: ``screening_status`` values after which ``--wait`` stops. ``PRESCREEN_PASSED`` is not one of them: it only says
#: that the static checks passed, and a validator has still to build and run the agent.
SETTLED = frozenset({"PASSED", "FAILED", "MANUAL_REVIEW", "ON_HOLD"})
POLL_SECONDS = 10
#: ``--wait`` gives up after this many failed polls in a row
MAX_FAILED_POLLS = 10
RERUN_ADVICE = (
    "Run the same command again with the same --payment-ref and unchanged files: if the upload had been accepted you get "
    "it back ('already accepted') and are not charged twice."
)


def _server_options(command: Callable[..., Any]) -> Callable[..., Any]:
    options = (
        click.option("--url", envvar=URL_ENV, help=f"The platform's address, or ${URL_ENV}. There is no default."),
        click.option("--wallet", default="default", show_default=True, help="Coldkey (wallet) name."),
        click.option("--hotkey", default="default", show_default=True, help="Hotkey name; it signs the request."),
        click.option("--wallet-path", type=click.Path(file_okay=False), help="Default: ~/.bittensor/wallets."),
    )
    for option in reversed(options):
        command = option(command)
    return command


_api_key_option = click.option(
    "--api_key",
    "--api-key",
    "api_key",
    metavar="KEY",
    help=f"Provider key. Visible in process listings and shell history: prefer ${API_KEY_ENV} or the prompt.",
)


# ------------------------------------------------------------------------------------------ what is needed first
@contextmanager
def _local_errors() -> Iterator[None]:
    try:
        yield
    except ClientError as error:
        raise click.UsageError(str(error)) from None


def _server(url: str | None) -> httpx.URL:
    if not url:
        raise click.UsageError(f"Give --url or set {URL_ENV}: there is no default server.")
    with _local_errors():
        return parse_server_url(url)


def _load_hotkey(wallet: str, hotkey: str, wallet_path: str | None) -> Signer:
    """Only the hotkey is read: the coldkey is never needed."""
    from bittensor_wallet import Wallet  # heavy, and only needed once a request is really made

    try:
        options = {"path": wallet_path} if wallet_path else {}
        return Wallet(name=wallet, hotkey=hotkey, **options).hotkey
    except Exception as error:  # bittensor_wallet raises its own types; a wrong name is the usual cause
        raise click.ClickException(f"Cannot load hotkey '{hotkey}' of wallet '{wallet}': {error}") from None


def _client(url: str | None, wallet: str, hotkey: str, wallet_path: str | None) -> PlatformClient:
    server = _server(url)
    return PlatformClient(server, _load_hotkey(wallet, hotkey, wallet_path))


def _api_key(flag: str | None) -> str:
    """``--api_key``, else ``$TISNEY_API_KEY``, else a hidden prompt. The key is never echoed."""
    key = flag if flag is not None else os.environ.get(API_KEY_ENV) or _prompt_api_key()
    key = key.strip()
    if not key or len(key) > 512:
        raise click.UsageError("The API key is empty or longer than 512 characters.")
    return key


def _warn_of_a_visible_key(flag: str | None) -> None:
    if flag is not None:
        click.echo(
            f"warning: --api_key is visible in process listings and shell history; prefer ${API_KEY_ENV} or the prompt.",
            err=True,
        )


def _prompt_api_key() -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)  # raised before anything would be read with echo on
        try:
            return getpass.getpass("Provider API key (input is hidden): ")
        except (getpass.GetPassWarning, EOFError):
            raise click.UsageError(f"No hidden input is possible here: set {API_KEY_ENV}.") from None


# ------------------------------------------------------------------------------------------ printing
def _safe(value: Any, secret: str | None = None) -> str:
    """Text from the server, fit for a terminal: no control codes, and never the API key even if it is sent back."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if secret:
        text = text.replace(secret, "[redacted]")
    return "".join(char if char.isprintable() else " " for char in text)


def _say(line: str, secret: str | None = None) -> None:
    click.echo(_safe(line, secret))


def _alpha(rao: Any) -> str:
    """An amount the server gave in alpha's base unit (1 alpha = 1_000_000_000), as alpha. Never USD."""
    if not isinstance(rao, int):
        return str(rao)
    return f"{rao / 1_000_000_000:.9f} alpha"


def _items(value: Any) -> list[dict[str, Any]]:
    """A list from the server as dictionaries; anything else in it is kept, as text, so that nothing is left unshown."""
    if not isinstance(value, list):
        return []
    return [item if isinstance(item, dict) else {"message": item} for item in value]


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _show_report(report: Any, secret: str | None = None) -> None:
    """A failure report in full: every reason with its evidence, and what to do next."""
    if not isinstance(report, dict):
        return
    if report.get("summary"):
        _say(f"{report['summary']}", secret)
    if report.get("outcome"):
        _say(f"outcome: {report['outcome']}  attribution: {report.get('attribution')}", secret)
    for number, reason in enumerate(_items(report.get("reasons")), start=1):
        _say(
            f"  {number}. [{reason.get('code')} {reason.get('name')}] {reason.get('scope')}"
            f" (check {reason.get('check_id')}): {reason.get('message')}",
            secret,
        )
        if reason.get("evidence"):
            _say(f"     evidence: {_safe(reason['evidence'])}", secret)
    if report.get("next_step"):
        _say(f"next step: {report['next_step']}", secret)


def _explain(response: httpx.Response, secret: str | None = None) -> None:
    """Why a request was refused: the error, every malformed field and every reason of the report."""
    if response.is_redirect:
        _say(f"HTTP {response.status_code}: a redirect to {response.headers.get('location')}; it was not followed.")
        _say("Give the server's final address with --url if you trust it.")
        return
    body = _json_object(response)
    if body is None and response.status_code == 403:
        # a web server's own refusal (not the platform's: that one is JSON with a code), so nothing is wrong with the package or the wallet
        _say("HTTP 403: the web server refused this address. Nothing is wrong with your package, wallet or key.")
        _say("While the subnet is in its closed test, the platform accepts uploads only from approved miners.")
        _say(
            "Ask the subnet owner to approve your address, and see the status note at the top of MINER_GUIDE.md for when entries open."
        )
        return
    if body is None:
        _say(f"HTTP {response.status_code}: {response.text[:2000] or '(empty answer)'}", secret)
        return
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    if error:
        _say(
            f"HTTP {response.status_code}: {error.get('code')} {error.get('name')}: {error.get('message')}",
            secret,
        )
    else:
        _say(f"HTTP {response.status_code}: {_safe(body.get('detail', body))}", secret)
    if error.get("detail"):
        _say(f"detail: {_safe(error['detail'])}", secret)
    for item in _items(body.get("fields")):
        _say(f"  - field {item.get('field')}: {item.get('problem') or item.get('message')}", secret)
    _show_report(body.get("report"), secret)
    if retry_after := response.headers.get("retry-after"):
        _say(f"retry after {retry_after} s")
    if error.get("code") == 5060:
        _say(
            "A signature or timestamp problem: check that this machine's clock is right and the hotkey is the one meant."
        )


def _expect(response: httpx.Response, key: str) -> dict[str, Any]:
    """The body of a successful read, which must hold ``key``; anything else is explained and ends the command."""
    body = _json_object(response) if response.status_code == 200 else None
    if body is None or key not in body:
        if response.status_code == 200:
            _say(f"Unexpected answer from the server: {response.text[:2000]}")
        else:
            _explain(response)
        raise click.exceptions.Exit(1)
    return body


@contextmanager
def _reaching_server() -> Iterator[None]:
    try:
        yield
    except httpx.HTTPError as error:
        click.echo(f"Cannot reach the server: {type(error).__name__}")
        raise click.exceptions.Exit(2) from None


# ------------------------------------------------------------------------------------------ upload
def _load_package(path: Path, save_archive: Path | None) -> Package:
    with _local_errors():
        if not path.is_dir():
            if save_archive is not None:
                raise ClientError("--save-archive is for a package directory; you gave an archive already.")
            return read_archive(path)
        if save_archive is not None and save_archive.exists() and not save_archive.read_bytes()[:2] == b"PK":
            raise ClientError(f"{save_archive} exists and is not a zip archive; it will not be overwritten.")
        return build_package(path, skip=save_archive)


def _describe(package: Package) -> None:
    digest = hashlib.sha256(package.data).hexdigest()
    what = f"{len(package.files)} files" if package.files else "your archive, sent as it is"
    click.echo(f"package: {what}, {len(package.data)} bytes, sha256 {digest}")
    for name, why in package.left_out:
        _say(f"  left out: {name} ({why})")


def _send(server: httpx.URL, signer: Signer, package: Package, key: str, payment_ref: str) -> dict[str, Any]:
    """Upload, and say what came of it. Returns the submission; anything but an accepted upload ends the command."""
    with PlatformClient(server, signer) as client:
        _say(f"uploading to {server} as {client.hotkey}")
        try:
            response = client.upload(package.data, filename=package.filename, api_key=key, payment_ref=payment_ref)
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            click.echo(f"Cannot reach the server ({type(error).__name__}); nothing was sent.")
            raise click.exceptions.Exit(2) from None
        except httpx.HTTPError as error:
            click.echo(
                f"The connection failed ({type(error).__name__}), so it is not known whether the upload arrived."
            )
            click.echo(RERUN_ADVICE)
            raise click.exceptions.Exit(2) from None

    if response.status_code not in (200, 201):
        _explain(response, key)
        if response.status_code >= 500:
            click.echo(RERUN_ADVICE)
        raise click.exceptions.Exit(1)
    body = _json_object(response)
    submission = None if body is None else body.get("submission")
    if body is None or not isinstance(submission, dict):
        _say(f"Unexpected answer from the server (HTTP {response.status_code}): {response.text[:2000]}", key)
        click.echo(RERUN_ADVICE)
        raise click.exceptions.Exit(1)
    click.echo("already accepted earlier (not charged again)" if body.get("replayed") else "accepted")
    _say(
        f"submission {submission.get('id')}  state {submission.get('state')}"
        f"  screening {submission.get('screening_status')}",
        key,
    )
    for warning in _items(body.get("warnings")):
        _say(f"warning [{warning.get('check_id')}]: {warning.get('message')}", key)
    _say(f"follow it with: tisney status {submission.get('id')} --wait", key)
    return submission


@click.command(
    name="upload",
    short_help="Submit an agent package to the platform.",
    help=(
        "Submit an agent package: a package directory (the archive is built for you) or a .zip / .tar.gz.\n\n"
        "An accepted upload uses up the payment and starts the cooldown; a refused one costs nothing. The API key "
        f"is taken from --api_key, else ${API_KEY_ENV}, else a hidden prompt."
    ),
    epilog="\b\nExamples:\n  tisney upload reference_agent --dry-run\n"
    "  tisney upload reference_agent --payment-ref <reference> --url https://<platform address>",
)
@click.argument("path", type=click.Path(exists=True, path_type=Path))
@click.option("--payment-ref", help="Your payment (or credit) reference. Needed unless --dry-run.")
@_api_key_option
@click.option("--dry-run", is_flag=True, help="Build the package and list it. Nothing is signed or sent.")
@click.option(
    "--save-archive",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Also write the built archive here (to check it offline).",
)
@_server_options
def upload(
    path: Path,
    payment_ref: str | None,
    api_key: str | None,
    dry_run: bool,
    save_archive: Path | None,
    url: str | None,
    wallet: str,
    hotkey: str,
    wallet_path: str | None,
) -> None:
    _warn_of_a_visible_key(api_key)
    # Everything that can be refused without the key is refused before it is asked for.
    server = None
    if not dry_run:
        server = _server(url)
        if not may_carry_a_key(server):
            raise click.UsageError(
                "Refusing to send your API key over plain http to this host. Use https:// "
                "(plain http is allowed only for localhost and for loopback or private IP addresses)."
            )
        if not payment_ref:
            raise click.UsageError("--payment-ref is required.")
        with _local_errors():
            check_payment_ref(payment_ref)

    package = _load_package(path, save_archive)
    _describe(package)
    if save_archive is not None:
        try:
            save_archive.write_bytes(package.data)
        except OSError as error:
            raise click.ClickException(f"Cannot write {save_archive}: {error.strerror}") from None
        click.echo(f"archive written to {save_archive}")
    if server is None or payment_ref is None:
        for file in package.files:
            _say(f"  {file.name}")
        click.echo("dry run: nothing was sent")
        return

    signer = _load_hotkey(wallet, hotkey, wallet_path)
    key = _api_key(api_key)
    if holders := package.files_holding(key):
        raise click.ClickException(
            f"Your API key is inside the package ({', '.join(holders)}). Remove it from the files; nothing was sent."
        )

    _send(server, signer, package, key, payment_ref)


# ------------------------------------------------------------------------------------------ reads
@click.command(
    name="status",
    short_help="State and failure report of a submission.",
    help="State, screening status and failure report of one of your submissions.",
    epilog="\b\nExample:\n  tisney status <submission-id> --wait",
)
@click.argument("submission_id")
@click.option("--wait", is_flag=True, help=f"Poll every {POLL_SECONDS} s until screening is decided.")
@_server_options
def status(submission_id: str, wait: bool, url: str | None, wallet: str, hotkey: str, wallet_path: str | None) -> None:
    with _local_errors():
        check_submission_id(submission_id)
    with _client(url, wallet, hotkey, wallet_path) as client:
        body = _poll(client, submission_id, wait)
    submission = body["submission"]
    _show_report(body.get("report"))
    screening = submission.get("screening_status")
    if screening == "PRESCREEN_PASSED" and submission.get("state") != "CANCELLED":
        click.echo("The static checks passed; a validator still has to build and run the agent.")
    if screening == "FAILED":
        raise click.exceptions.Exit(1)


def _poll(client: PlatformClient, submission_id: str, wait: bool) -> dict[str, Any]:
    failures = 0
    shown = None
    while True:
        response = None
        try:
            response = client.submission(submission_id)
            trouble = f"HTTP {response.status_code}"
            temporary = response.status_code in (429, 500, 502, 503, 504)
        except httpx.HTTPError as error:
            trouble, temporary = f"cannot reach the server ({type(error).__name__})", True
        if wait and temporary and failures < MAX_FAILED_POLLS:
            failures += 1
            retry_after = "" if response is None else response.headers.get("retry-after", "")
            pause = max(POLL_SECONDS, int(retry_after)) if retry_after.isdigit() else POLL_SECONDS
            click.echo(f"{trouble}; trying again in {pause} s")
            time.sleep(pause)
            continue
        if response is None:
            click.echo(trouble[0].upper() + trouble[1:])
            raise click.exceptions.Exit(2)
        body = _expect(response, "submission")
        failures = 0
        submission = body["submission"]
        now = f"state {submission.get('state')}  screening {submission.get('screening_status')}"
        changed = now != shown
        if changed:
            _say(now)
            shown = now
        if not wait or submission.get("screening_status") in SETTLED or submission.get("state") == "CANCELLED":
            return body
        if changed and submission.get("screening_status") == "PRESCREEN_PASSED":
            click.echo("The static checks passed. Waiting for a validator to build and run the agent.")
            click.echo("Ctrl+C stops waiting; your submission is not affected.")
        time.sleep(POLL_SECONDS)


@click.command(
    name="checks",
    short_help="Every screening check of a submission.",
    help="Every screening check of one of your submissions.",
)
@click.argument("submission_id")
@_server_options
def checks(submission_id: str, url: str | None, wallet: str, hotkey: str, wallet_path: str | None) -> None:
    with _local_errors():
        check_submission_id(submission_id)
    with _client(url, wallet, hotkey, wallet_path) as client, _reaching_server():
        body = _expect(client.screening(submission_id), "runs")
    runs = _items(body["runs"])
    if not runs:
        click.echo("No screening attempt yet.")
    for run in runs:
        _say(f"attempt {run.get('attempt')}: {run.get('status')} {run.get('outcome') or ''}")
        if isinstance(review := run.get("review"), dict):
            _say(f"  review: {review.get('decision')} {review.get('reason') or ''}")
        for check in _items(run.get("checks")):
            note = check.get("summary") or check.get("skip_reason") or ""
            _say(f"  {check.get('status')!s:<12} {check.get('check_id')!s:<26} {note}")
            for finding in _items(check.get("findings")):
                code = f" [{finding.get('code')}]" if finding.get("code") else ""
                _say(f"      - {finding.get('level') or ''} {finding.get('scope')}{code}: {finding.get('message')}")
                if finding.get("evidence"):
                    _say(f"        evidence: {_safe(finding['evidence'])}")
    _show_report(body.get("report"))


@click.command(
    name="cooldown",
    short_help="Can this hotkey upload now, and what does it cost.",
    help="Whether this hotkey can upload now, and what an upload costs.",
)
@_server_options
def cooldown(url: str | None, wallet: str, hotkey: str, wallet_path: str | None) -> None:
    with _client(url, wallet, hotkey, wallet_path) as client, _reaching_server():
        body = _expect(client.cooldown(), "eligible")
        _say(f"hotkey {client.hotkey}")
        _say(f"fee {_alpha(body.get('fee_alpha_rao'))}, cooldown {body.get('cooldown_hours')} h")
        if body["eligible"]:
            click.echo("you can upload now")
            return
        _say(f"next upload possible in {body.get('retry_after_seconds')} s")
        # The cooldown does not know about credits: one that skips it works right now.
        for credit in _items(_expect(client.credits(), "credits")["credits"]):
            if credit.get("bypasses_cooldown"):
                _say(f"but this credit skips the cooldown: {credit.get('reference')}")


@click.command(
    name="payment",
    short_help="Can this payment reference be used now.",
    help="Whether an upload with this payment reference would pass the payment check. Nothing is used up.",
)
@click.argument("reference")
@_server_options
def payment(reference: str, url: str | None, wallet: str, hotkey: str, wallet_path: str | None) -> None:
    with _local_errors():
        check_payment_ref(reference)
    with _client(url, wallet, hotkey, wallet_path) as client, _reaching_server():
        body = _expect(client.payment(reference), "usable")
    if body["usable"]:
        _say(f"usable: yes - {_alpha(body.get('amount_alpha_rao'))} - {body.get('message')}")
        return
    _say(f"usable: no ({body.get('reason')}) - {body.get('message')}")
    if body.get("retry_after_seconds"):
        _say(f"ask again in {body['retry_after_seconds']} s")
    if body.get("consumed_by"):
        _say(f"used by submission {body['consumed_by']}")
    raise click.exceptions.Exit(1)


@click.command(
    name="credits",
    short_help="Credits you can use as payment references.",
    help="Credits this hotkey can use as --payment-ref.",
)
@_server_options
def credits_command(url: str | None, wallet: str, hotkey: str, wallet_path: str | None) -> None:
    with _client(url, wallet, hotkey, wallet_path) as client, _reaching_server():
        owned = _items(_expect(client.credits(), "credits")["credits"])
    if not owned:
        click.echo("no credits")
    for credit in owned:
        cooldown_note = "skips the cooldown" if credit.get("bypasses_cooldown") else "waits for the cooldown"
        _say(
            f"{credit.get('reference')}  {_alpha(credit.get('amount_alpha_rao'))}  {cooldown_note}"
            f"  issued {credit.get('issued_at')}"
        )


SUBMISSION_COMMANDS = (upload, status, checks, cooldown, payment, credits_command)
