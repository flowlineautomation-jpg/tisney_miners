"""``tisney upload`` and the read commands, run as a miner runs them: a real wallet on disk and a stand-in server on a socket."""

from __future__ import annotations

import getpass
import hashlib
import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from bittensor_wallet import Keypair, Wallet
from click.testing import CliRunner, Result

import tisney_cli.commands as submission_module
from tisney_cli import cli

KEY = "sk-or-v1-" + "7" * 64
OTHER_KEY = "cpk_" + "9" * 40
SUBMISSION = "3ecf2b49-ff3c-4605-a94f-42bef163eccb"


@dataclass
class Received:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def form(self) -> dict[str, bytes]:
        head = b"Content-Type: " + self.headers["content-type"].encode() + b"\r\n\r\n"
        message = BytesParser(policy=HTTP).parsebytes(head + self.body)
        return {
            part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in message.iter_parts()
        }


class Stub:
    """A server that answers with what a test put in ``answers``, one per request, and keeps what it was sent."""

    def __init__(self) -> None:
        self.received: list[Received] = []
        self.answers: list[tuple[int, Any] | tuple[int, Any, dict[str, str]]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                headers = {k.lower(): v for k, v in self.headers.items()}
                stub.received.append(Received(self.command, self.path, headers, body))
                status, answer, *extra = stub.answers.pop(0) if stub.answers else (500, {"detail": "no answer set"})
                payload = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                for name, value in (extra[0] if extra else {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _serve  # noqa: N815

            def log_message(self, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub() -> Iterator[Stub]:
    server = Stub()
    yield server
    server.close()


@pytest.fixture(scope="module")
def wallets(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("wallets")
    Wallet(name="w", hotkey="h", path=str(path)).create_new_hotkey(use_password=False, overwrite=True, suppress=True)
    return path


@pytest.fixture(scope="module")
def address(wallets: Path) -> str:
    return Wallet(name="w", hotkey="h", path=str(wallets)).hotkey.ss58_address


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TISNEY_URL", raising=False)
    monkeypatch.delenv("TISNEY_API_KEY", raising=False)

    def no_prompt(*_: object) -> str:
        raise AssertionError("a test prompted for a key without expecting to")

    monkeypatch.setattr(getpass, "getpass", no_prompt)


@pytest.fixture
def package(tmp_path: Path) -> Path:
    folder = tmp_path / "pkg"
    (folder / "src").mkdir(parents=True)
    (folder / "agent_manifest.yaml").write_text("agent: {}\n")
    (folder / "src/main.py").write_text("print('hi')\n")
    (folder / ".env").write_text(f"TISNEY_API_KEY={KEY}\n")
    return folder


@pytest.fixture
def tisney(wallets: Path, stub: Stub) -> Callable[..., Result]:
    def run(*args: str, url: str | None = None, env: dict[str, str] | None = None) -> Result:
        server = ["--url", url if url is not None else stub.url]
        wallet = ["--wallet", "w", "--hotkey", "h", "--wallet-path", str(wallets)]
        return CliRunner().invoke(cli, [*args, *server, *wallet], env=env)

    return run


def accepted(replayed: bool = False) -> dict[str, Any]:
    return {
        "status": "accepted",
        "replayed": replayed,
        "submission": {"id": SUBMISSION, "state": "SOURCE_DIGEST_LOCKED", "screening_status": "QUEUED"},
        "warnings": [{"check_id": "cred.preflight", "message": "headroom is unknown"}],
    }


def submission(screening: str, report: dict[str, Any] | None = None, state: str = "SCREENING") -> dict[str, Any]:
    return {"submission": {"id": SUBMISSION, "state": state, "screening_status": screening}, "report": report}


REJECTION = {
    "status": "rejected",
    "error": {"code": 7010, "name": "SCREENING_FAILED", "message": "Field required", "retryable": False},
    "report": {
        "summary": "Upload not accepted.",
        "outcome": "failed",
        "attribution": "miner",
        "reasons": [
            {
                "code": 7010,
                "name": "SCREENING_FAILED",
                "scope": "manifest:agent",
                "check_id": "pkg.manifest.valid",
                "message": "Field required " + "x" * 600 + " END-OF-FIRST",
                "evidence": {"field": "agent"},
            },
            {
                "code": 2050,
                "name": "UNKNOWN_KEY_PREFIX",
                "scope": "credential",
                "check_id": "cred.key.provider",
                "message": "The API key prefix is not recognised.",
                "evidence": {"allowed_providers": ["openrouter", "chutes"]},
            },
        ],
        "next_step": "Nothing was charged and no cooldown slot was used.",
    },
}


# ------------------------------------------------------------------------------------------ upload
def test_upload_builds_signs_and_sends_the_package(tisney, stub: Stub, package: Path, address: str) -> None:
    stub.answers = [(201, accepted())]

    result = tisney("upload", str(package), "--payment-ref", "dev-1", env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 0, result.output
    assert "accepted" in result.output and f"submission {SUBMISSION}" in result.output
    assert "warning [cred.preflight]: headroom is unknown" in result.output and "left out: .env" in result.output
    assert KEY not in result.output and "--api_key is visible" not in result.output
    [request] = stub.received
    form = request.form()
    assert (request.method, request.path) == ("POST", "/v1/submissions")
    assert form["api_key"] == KEY.encode() and form["hotkey"] == address.encode()
    assert form["archive_sha256"].decode() == hashlib.sha256(form["archive"]).hexdigest()
    assert KEY.encode() not in form["archive"]
    fields = ("hotkey", "archive_sha256", "challenge_id", "payment_ref", "nonce", "timestamp")
    line = "|".join(["tisney-upload:v1", *(form[name].decode() for name in fields)])
    assert Keypair(ss58_address=address).verify(line.encode(), bytes.fromhex(form["signature"].decode()))


def test_the_url_may_come_from_the_environment(tisney, stub: Stub, package: Path, wallets: Path) -> None:
    stub.answers = [(200, accepted(replayed=True))]

    result = CliRunner().invoke(
        cli,
        ["upload", str(package), "--payment-ref", "r", "--wallet", "w", "--hotkey", "h", "--wallet-path", str(wallets)],
        env={"TISNEY_URL": stub.url, "TISNEY_API_KEY": KEY},
    )

    assert result.exit_code == 0 and "already accepted earlier (not charged again)" in result.output


def test_the_flag_wins_over_the_environment_and_warns(tisney, stub: Stub, package: Path) -> None:
    stub.answers = [(201, accepted())]

    result = tisney("upload", str(package), "--payment-ref", "r", "--api_key", OTHER_KEY, env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 0 and "visible in process listings" in result.output
    assert OTHER_KEY not in result.output and stub.received[0].form()["api_key"] == OTHER_KEY.encode()


def test_without_flag_or_variable_the_key_is_asked_for_hidden(
    tisney, stub: Stub, package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(getpass, "getpass", lambda prompt: prompts.append(prompt) or f"  {OTHER_KEY}\n")
    stub.answers = [(201, accepted())]

    result = tisney("upload", str(package), "--payment-ref", "r")

    assert result.exit_code == 0 and len(prompts) == 1 and OTHER_KEY not in result.output
    assert stub.received[0].form()["api_key"] == OTHER_KEY.encode()


def test_a_prompt_that_cannot_hide_the_input_reads_nothing(
    tisney, stub: Stub, package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def echoing(prompt: str) -> str:
        import warnings

        warnings.warn("echo", getpass.GetPassWarning, stacklevel=2)
        raise AssertionError("read with echo on")

    monkeypatch.setattr(getpass, "getpass", echoing)

    result = tisney("upload", str(package), "--payment-ref", "r")

    assert result.exit_code == 2 and "set TISNEY_API_KEY" in result.output and stub.received == []


def test_there_is_no_default_server_and_no_prompt_without_one(tisney, stub: Stub, package: Path) -> None:
    result = tisney("upload", str(package), "--payment-ref", "r", url="")

    assert result.exit_code == 2 and "there is no default server" in result.output and stub.received == []


def test_a_key_is_not_sent_over_plain_http_to_a_public_host(tisney, package: Path) -> None:
    result = tisney("upload", str(package), "--payment-ref", "r", url="http://platform.test")

    assert result.exit_code == 2 and "plain http" in result.output  # refused before the prompt, which would fail


def test_a_dotenv_file_cannot_say_where_the_key_goes(
    stub: Stub, package: Path, wallets: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(f"TISNEY_URL={stub.url}\n")
    monkeypatch.chdir(tmp_path)
    where = ["--wallet", "w", "--hotkey", "h", "--wallet-path", str(wallets)]

    result = CliRunner().invoke(cli, ["upload", str(package), "--payment-ref", "r", *where])

    assert result.exit_code == 2 and "Give --url or set TISNEY_URL" in result.output
    assert stub.received == []


def test_a_rejection_is_shown_in_full_and_an_echoed_key_is_hidden(tisney, stub: Stub, package: Path) -> None:
    body = json.loads(json.dumps(REJECTION))
    body["report"]["reasons"][1]["evidence"]["echo"] = KEY
    body["report"]["reasons"].append({"code": 7010, "message": f"third \x1b[2J {KEY}", "scope": "archive"})
    stub.answers = [(422, body)]

    result = tisney("upload", str(package), "--payment-ref", "r", env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 1
    for wanted in (
        "HTTP 422: 7010 SCREENING_FAILED: Field required",
        "[7010 SCREENING_FAILED] manifest:agent (check pkg.manifest.valid): Field required",
        "END-OF-FIRST",
        'evidence: {"field": "agent"}',
        "[2050 UNKNOWN_KEY_PREFIX] credential",
        '"allowed_providers": ["openrouter", "chutes"]',
        "third",
        "Nothing was charged and no cooldown slot was used.",
    ):
        assert wanted in result.output, wanted
    assert KEY not in result.output and "[redacted]" in result.output and "\x1b" not in result.output


@pytest.mark.parametrize("command", [("upload", "PACKAGE", "--payment-ref", "r"), ("cooldown",)])
def test_a_web_server_403_says_it_is_the_closed_test_and_not_the_miner(
    tisney, stub: Stub, package: Path, command: tuple[str, ...]
) -> None:
    page = "<html><head><title>403 Forbidden</title></head><body><center><h1>403 Forbidden</h1></center><hr>nginx</body></html>"
    stub.answers = [(403, page)]
    args = [str(package) if part == "PACKAGE" else part for part in command]

    result = tisney(*args, env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 1
    assert "HTTP 403: the web server refused this address" in result.output
    assert "closed test" in result.output and "approved miners" in result.output
    assert "<html>" not in result.output and "nginx" not in result.output


def test_a_403_from_the_platform_itself_keeps_its_own_words(tisney, stub: Stub, package: Path) -> None:
    error = {"code": 5050, "name": "HOTKEY_NOT_REGISTERED", "message": "This hotkey is not registered."}
    stub.answers = [(403, {"error": error})]

    result = tisney("upload", str(package), "--payment-ref", "r", env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 1
    assert "HTTP 403: 5050 HOTKEY_NOT_REGISTERED: This hotkey is not registered." in result.output
    assert "closed test" not in result.output


def test_malformed_fields_and_the_wait_are_shown(tisney, stub: Stub, package: Path) -> None:
    error = {"code": 5070, "name": "MALFORMED_UPLOAD", "message": "The request is malformed."}
    fields = [{"field": "nonce", "problem": "too short"}, {"field": "timestamp", "problem": "not a number"}]
    stub.answers = [(400, {"error": error, "fields": fields}, {"Retry-After": "90"})]

    result = tisney("upload", str(package), "--payment-ref", "r", env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 1
    assert "field nonce: too short" in result.output and "field timestamp: not a number" in result.output
    assert "retry after 90 s" in result.output


def test_a_redirect_is_reported_and_not_followed(tisney, stub: Stub, package: Path) -> None:
    stub.answers = [(307, {}, {"Location": f"{stub.url}/elsewhere"})]

    result = tisney("upload", str(package), "--payment-ref", "r", env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 1 and "was not followed" in result.output and len(stub.received) == 1


def test_a_key_inside_the_package_stops_the_upload(tisney, stub: Stub, package: Path) -> None:
    (package / "src/settings.py").write_text(f'KEY = "{KEY}"\n')

    result = tisney("upload", str(package), "--payment-ref", "r", env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 1 and "src/settings.py" in result.output and "nothing was sent" in result.output
    assert KEY not in result.output and stub.received == []


def test_an_unreachable_server_is_said_to_have_received_nothing(tisney, package: Path) -> None:
    result = tisney("upload", str(package), "--payment-ref", "r", url="http://127.0.0.1:1", env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 2 and "nothing was sent" in result.output and KEY not in result.output


def test_a_server_fault_says_how_to_repeat_the_attempt_safely(tisney, stub: Stub, package: Path) -> None:
    stub.answers = [(503, {"error": {"code": 9030, "name": "SERVICE_UNAVAILABLE", "message": "later"}})]

    result = tisney("upload", str(package), "--payment-ref", "r", env={"TISNEY_API_KEY": KEY})

    assert result.exit_code == 1 and "not charged twice" in result.output


def test_a_dry_run_needs_no_server_wallet_or_key(tmp_path: Path, package: Path) -> None:
    saved = tmp_path / "agent.zip"

    result = CliRunner().invoke(cli, ["upload", str(package), "--dry-run", "--save-archive", str(saved)])

    assert result.exit_code == 0, result.output
    assert "src/main.py" in result.output and "nothing was sent" in result.output
    assert hashlib.sha256(saved.read_bytes()).hexdigest() in result.output
    again = CliRunner().invoke(cli, ["upload", str(saved), "--dry-run"])
    assert again.exit_code == 0 and "your archive, sent as it is" in again.output


def test_saving_the_archive_does_not_overwrite_another_file(package: Path) -> None:
    target = package / "src/main.py"

    result = CliRunner().invoke(cli, ["upload", str(package), "--dry-run", "--save-archive", str(target)])

    assert result.exit_code == 2 and target.read_text() == "print('hi')\n"


# ------------------------------------------------------------------------------------------ reads
def test_status_shows_every_reason_of_a_failed_screening(tisney, stub: Stub) -> None:
    stub.answers = [(200, submission("FAILED", REJECTION["report"], "SCREENING_FAILED"))]

    result = tisney("status", SUBMISSION)

    assert result.exit_code == 1 and "screening FAILED" in result.output
    assert "END-OF-FIRST" in result.output and "UNKNOWN_KEY_PREFIX" in result.output
    assert stub.received[0].path == f"/v1/submissions/{SUBMISSION}"


def test_status_wait_polls_through_faults_until_screening_settles(
    tisney, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(submission_module.time, "sleep", waits.append)
    stub.answers = [
        (200, submission("QUEUED")),
        (503, {"detail": "busy"}, {"Retry-After": "30"}),
        (200, submission("RUNNING")),
        (200, submission("RETRY_SCHEDULED")),
        (200, submission("PRESCREEN_PASSED")),
        (200, submission("PRESCREEN_PASSED")),
        (200, submission("PASSED")),
    ]

    result = tisney("status", SUBMISSION, "--wait")

    assert result.exit_code == 0, result.output
    assert waits == [10, 30, 10, 10, 10, 10] and len(stub.received) == 7
    assert "screening PRESCREEN_PASSED" in result.output and "screening PASSED" in result.output
    assert result.output.count("Waiting for a validator") == 1
    assert "still has to build and run" not in result.output


def test_status_without_wait_says_what_prescreen_passed_means(tisney, stub: Stub) -> None:
    stub.answers = [(200, submission("PRESCREEN_PASSED"))]

    result = tisney("status", SUBMISSION)

    assert result.exit_code == 0 and len(stub.received) == 1
    assert "still has to build and run" in result.output and "Waiting for a validator" not in result.output


def test_status_wait_does_not_wait_out_a_refusal(tisney, stub: Stub) -> None:
    stub.answers = [(404, {"detail": "submission not found"})]

    result = tisney("status", SUBMISSION, "--wait")

    assert result.exit_code == 1 and "submission not found" in result.output and len(stub.received) == 1


def test_checks_lists_every_check_with_its_findings(tisney, stub: Stub) -> None:
    finding = {
        "scope": "task:malformed",
        "message": "expected 1010",
        "level": "FAIL",
        "code": 1010,
        "evidence": {"g": 4},
    }
    checks = [
        {"check_id": "rob.malformed", "status": "FAILED", "summary": "wrong code", "findings": [finding]},
        {"check_id": "rt.start", "status": "SKIPPED", "skip_reason": "no validator yet", "findings": []},
    ]
    run = {"attempt": 1, "status": "COMPLETED", "outcome": "FAIL", "checks": checks, "review": None}
    stub.answers = [(200, {**submission("FAILED", REJECTION["report"]), "runs": [run]})]

    result = tisney("checks", SUBMISSION)

    assert result.exit_code == 0, result.output
    for wanted in ("rob.malformed", "expected 1010", "[1010]", '{"g": 4}', "rt.start", "no validator yet"):
        assert wanted in result.output, wanted
    assert "END-OF-FIRST" in result.output


def test_cooldown_names_a_credit_that_skips_it(tisney, stub: Stub, address: str) -> None:
    cooling = {"fee_alpha_rao": 10_000_000_000, "cooldown_hours": 12, "eligible": False, "retry_after_seconds": 3600}
    owned = [
        {"reference": "credit:skip", "amount_alpha_rao": 10_000_000_000, "bypasses_cooldown": True},
        {"reference": "credit:wait", "amount_alpha_rao": 10_000_000_000, "bypasses_cooldown": False},
    ]
    stub.answers = [(200, cooling), (200, {"credits": owned})]

    result = tisney("cooldown")

    assert result.exit_code == 0, result.output
    assert address in result.output and "next upload possible in 3600 s" in result.output
    assert "credit:skip" in result.output and "credit:wait" not in result.output
    assert stub.received[0].path == f"/v1/hotkeys/{address}/cooldown?challenge_id=2D_WATERCOLOR"


@pytest.mark.parametrize(("usable", "code"), [(True, 0), (False, 1)])
def test_payment_says_whether_the_reference_can_be_used(tisney, stub: Stub, usable: bool, code: int) -> None:
    answer = {
        "usable": usable,
        "reason": None if usable else "pending",
        "message": "m",
        "amount_alpha_rao": 10_000_000_000,
    }
    stub.answers = [(200, {**answer, "retry_after_seconds": None if usable else 60, "consumed_by": None})]

    result = tisney("payment", "ref-9")

    assert result.exit_code == code and ("usable: yes" if usable else "usable: no (pending)") in result.output
    assert ("ask again in 60 s" in result.output) is not usable


def test_credits_are_listed(tisney, stub: Stub) -> None:
    credit = {
        "reference": "credit:a",
        "amount_alpha_rao": 10_000_000_000,
        "bypasses_cooldown": True,
        "issued_at": "2026-12-12",
    }
    stub.answers = [(200, {"credits": [credit]}), (200, {"credits": []})]

    assert "credit:a  10.000000000 alpha  skips the cooldown" in tisney("credits").output
    assert "no credits" in tisney("credits").output


def test_a_wallet_that_cannot_be_loaded_is_said_plainly(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli, ["credits", "--url", "https://platform.test", "--wallet-path", str(tmp_path)])

    assert result.exit_code == 1 and "Cannot load hotkey 'default' of wallet 'default'" in result.output


@pytest.mark.parametrize("command", ["prepare-upload", "resume-upload", "team-upload", "balance"])
def test_the_commands_of_the_old_payment_flow_are_gone(command: str) -> None:
    result = CliRunner().invoke(cli, [command])

    assert result.exit_code == 2 and "No such command" in result.output
