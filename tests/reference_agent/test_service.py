"""The HTTP surface, on a real socket: ``GET /healthz`` and ``POST /v1/solve`` the way the validator calls them."""

from __future__ import annotations

import http.client
import json
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from src import config
from src.errors import Code
from src.main import Server, make_handler

from tests.reference_agent.helpers import Rig
from tisney.protocol import parse_submission
from tools.virtual_platform import Reply, sample_task


@pytest.fixture
def service(rig: Rig) -> Iterator[tuple[str, int]]:
    server = Server(("127.0.0.1", 0), make_handler(rig.agent))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[0], server.server_address[1]
    server.shutdown()
    server.server_close()


def call(
    address: tuple[str, int], method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], Any]:
    connection = http.client.HTTPConnection(*address, timeout=30)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        raw = response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, (json.loads(raw) if raw else None)
    finally:
        connection.close()


def post_task(address: tuple[str, int], task: Any) -> tuple[int, dict[str, str], Any]:
    body = task if isinstance(task, bytes) else json.dumps(task).encode()
    return call(
        address,
        "POST",
        "/v1/solve",
        body,
        {"Content-Type": "application/json", "Authorization": "Bearer tks_whatever-the-validator-sends"},
    )


def test_healthz_says_what_the_owners_convention_asks_and_nothing_more(service: tuple[str, int], rig: Rig) -> None:
    status, headers, body = call(service, "GET", "/healthz")

    assert status == 200 and headers["content-type"].startswith("application/json")
    assert body == {
        "status": "ok",
        "protocol_version": "1.0",
        "agent_version": config.AGENT_VERSION,
        "supported_challenges": ["2D_WATERCOLOR"],
    }
    assert rig.platform.proxy_token not in json.dumps(body)


def test_a_book_comes_back_as_one_json_answer(service: tuple[str, int]) -> None:
    status, headers, body = post_task(service, sample_task())

    assert status == 200 and headers["content-type"].startswith("application/json")
    assert parse_submission(body).book is not None and "content-encoding" not in headers


def test_the_solve_token_the_validator_may_send_is_ignored(service: tuple[str, int]) -> None:
    body = json.dumps(sample_task()).encode()
    for headers in ({}, {"Authorization": "Bearer nonsense"}, {"Authorization": ""}):
        assert call(service, "POST", "/v1/solve", body, headers)[0] == 200


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        (b"", 400, Code.INVALID_TASK),
        (b"{not json", 400, Code.INVALID_TASK),
        (b"[]", 400, Code.INVALID_TASK),
        (json.dumps({"task_id": "WC-77", "protocol_version": "1.0"}).encode(), 400, Code.INVALID_TASK),
        (json.dumps({"task_id": "WC-77", "protocol_version": "9.9"}).encode(), 400, Code.UNSUPPORTED_SCHEMA),
    ],
)
def test_a_task_that_is_not_one_gets_a_typed_error_that_names_it(
    service: tuple[str, int], rig: Rig, body: bytes, status: int, code: Code
) -> None:
    got, _, answer = post_task(service, body)

    assert got == status and answer["status"] == "failed" and answer["error"]["code"] == code
    assert answer["task_id"] == ("WC-77" if b"WC-77" in body else None)
    assert rig.platform.gateway_calls == []  # nothing was asked of any model, and the environment was not even read


def test_a_malformed_task_is_1010_even_when_the_environment_is_broken(tmp_path: Any) -> None:
    from src.main import Agent

    agent = Agent({}, output_dir=tmp_path)  # no gateway, no tokens

    status, body = agent.solve(b"{}")

    assert status == 400 and body["error"]["code"] == Code.INVALID_TASK
    status, body = agent.solve(json.dumps(sample_task()).encode())
    assert (
        status == 500
        and body["error"]["code"] == Code.INVALID_PROXY_URL_SETTING
        and body["error"]["detail"]["setting"] == "BOOK_MODEL_PROXY_URL"
    )


@pytest.mark.parametrize(
    ("break_it", "code", "setting"),
    [
        ({"BOOK_PROXY_TOKEN": ""}, Code.PROXY_AUTH_FAILED, "BOOK_PROXY_TOKEN"),
        ({"BOOK_PROXY_TOKEN": "has a space"}, Code.PROXY_AUTH_FAILED, "BOOK_PROXY_TOKEN"),
        ({"BOOK_ARTIFACT_TOKEN": "x\r\nInjected: header"}, Code.PROXY_AUTH_FAILED, "BOOK_ARTIFACT_TOKEN"),
        ({"BOOK_MODEL_PROXY_URL": "ftp://example.com/x"}, Code.INVALID_PROXY_URL_SETTING, "BOOK_MODEL_PROXY_URL"),
        (
            {"BOOK_MODEL_PROXY_URL": "http://user:pass@example.com/x"},
            Code.INVALID_PROXY_URL_SETTING,
            "BOOK_MODEL_PROXY_URL",
        ),
        ({"BOOK_ARTIFACT_UPLOAD_URL": "not a url"}, Code.INVALID_PROXY_URL_SETTING, "BOOK_ARTIFACT_UPLOAD_URL"),
    ],
)
def test_a_missing_or_malformed_setting_is_named_and_never_repeated(
    rig: Rig, break_it: dict[str, str], code: Code, setting: str
) -> None:
    from src.main import Agent

    agent = Agent({**rig.platform.env, **break_it}, output_dir=rig.output)

    status, body = agent.solve(json.dumps(sample_task()).encode())

    assert body["error"]["code"] == code and body["error"]["detail"]["setting"] == setting
    assert "Injected" not in json.dumps(body) and "pass@" not in json.dumps(body) and rig.platform.gateway_calls == []


def test_a_task_over_the_size_limit_is_refused_without_being_read(service: tuple[str, int]) -> None:
    status, headers, answer = call(
        service, "POST", "/v1/solve", None, {"Content-Length": str(config.MAX_TASK_BYTES + 1)}
    )

    assert status == 413 and answer["error"]["code"] == Code.INVALID_TASK and headers.get("connection") == "close"


def test_a_task_without_a_content_length_is_refused(service: tuple[str, int]) -> None:
    connection = http.client.HTTPConnection(*service, timeout=30)
    connection.putrequest("POST", "/v1/solve")
    connection.putheader("Transfer-Encoding", "chunked")
    connection.endheaders()
    connection.send(b"5\r\nhello\r\n0\r\n\r\n")
    response = connection.getresponse()

    assert response.status == 411 and json.loads(response.read())["error"]["code"] == Code.INVALID_TASK
    connection.close()


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/", 404),
        ("GET", "/v1/solve", 404),
        ("POST", "/healthz", 404),
        ("PUT", "/v1/solve", 405),
        ("DELETE", "/healthz", 405),
    ],
)
def test_every_other_route_is_refused(service: tuple[str, int], method: str, path: str, status: int) -> None:
    assert call(service, method, path, b"{}" if method in ("POST", "PUT") else None)[0] == status


def test_one_task_at_a_time_and_the_health_check_stays_up_meanwhile(service: tuple[str, int], rig: Rig) -> None:
    rig.platform.gateway_script.append(Reply(delay=0.6))  # the planning call is slow
    first: dict[str, Any] = {}
    worker = threading.Thread(target=lambda: first.update(answer=post_task(service, sample_task())), daemon=True)
    worker.start()
    time.sleep(0.2)

    health = call(service, "GET", "/healthz")
    second = post_task(service, sample_task(task_id="WC-02"))
    worker.join(timeout=30)

    assert health[0] == 200
    assert (
        second[0] == 429
        and second[2]["error"]["code"] == Code.INTERNAL_AGENT_ERROR
        and "one task at a time" in second[2]["error"]["message"]
    )
    assert first["answer"][0] == 200 and first["answer"][2]["task_id"] == "WC-01"
    assert (
        call(service, "POST", "/v1/solve", json.dumps(sample_task(task_id="WC-03")).encode())[0] == 200
    )  # free again afterwards


def test_a_crash_inside_the_agent_is_a_typed_9010_and_never_a_stack_trace(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def explode(*_: Any, **__: Any) -> None:
        raise RuntimeError("secret detail " + rig.platform.proxy_token)

    monkeypatch.setattr("src.main.solve", explode)

    status, body = rig.solve()

    assert (status, body["error"]["code"]) == (500, Code.INTERNAL_AGENT_ERROR)
    assert body["error"]["detail"] == {"error": "RuntimeError"}  # the kind of error, never its text
    assert "secret detail" not in json.dumps(body) + capsys.readouterr().err and "Traceback" not in json.dumps(body)


def test_a_client_that_goes_away_does_not_stop_the_service(service: tuple[str, int]) -> None:
    connection = http.client.HTTPConnection(*service, timeout=5)
    connection.request("POST", "/v1/solve", body=json.dumps(sample_task()).encode())
    connection.close()  # the validator killed its side before the answer
    time.sleep(1.0)

    assert call(service, "GET", "/healthz")[0] == 200 and make_handler is not None


def _unused(_: Callable[..., Any]) -> None:  # pragma: no cover
    pass


def test_a_connection_that_resets_is_one_line_of_log_not_a_stack_trace(
    service: tuple[str, int], capsys: pytest.CaptureFixture[str]
) -> None:
    for _ in range(
        3
    ):  # the validator's health check hangs up as soon as it has the status line: the server meets a reset
        hangup = socket.create_connection(service)
        hangup.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        hangup.close()
    time.sleep(0.5)

    err = capsys.readouterr().err

    assert "Traceback" not in err and "Exception occurred" not in err
    assert call(service, "GET", "/healthz")[0] == 200


# ------------------------------------------------------------------------- cancelling and shutting down
def test_a_task_that_is_told_to_stop_ends_at_its_next_step_with_a_typed_answer_and_no_half_written_file(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.platform.gateway_rules.append(lambda call: Reply(delay=0.4) if call.operation == "IMAGE_GENERATION" else None)
    answer: dict[str, Any] = {}
    worker = threading.Thread(target=lambda: answer.update(result=rig.solve(sample_task(9))), daemon=True)
    worker.start()
    time.sleep(0.6)  # the cover is done and the other pictures are in flight

    rig.agent.cancel()
    worker.join(timeout=20)

    status, body = answer["result"]
    assert (status, body["status"], body["error"]["code"]) == (500, "failed", Code.INTERNAL_AGENT_ERROR)
    assert "told to stop" in body["error"]["message"] and not worker.is_alive()
    assert len(rig.platform.calls("IMAGE_GENERATION")) < 9  # no new picture was started once it was told
    files = [p for p in rig.output.rglob("*") if p.is_file()]
    assert not [p for p in files if p.name.endswith(".part")]
    assert not (rig.output / "submission.json").exists()  # a book that was not finished is not written
    delivered = {u.data for u in rig.platform.uploads.values()}
    assert all(p.read_bytes() in delivered for p in files)  # everything on disk is a whole picture that was delivered


def test_sigterm_in_the_middle_of_a_book_is_a_clean_exit(tmp_path: Any) -> None:
    import os
    import signal
    import subprocess
    import sys
    import urllib.request

    from tools.virtual_platform import VirtualPlatform

    platform = VirtualPlatform().start()
    platform.gateway_script.append(Reply(delay=30.0))  # the plan is slow: the service is busy when the signal comes
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "src.main"],
        cwd=__import__("pathlib").Path(__file__).resolve().parents[2] / "reference_agent",
        env={
            **platform.env,
            "PATH": os.environ.get("PATH", ""),
            "PORT": str(port),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TISNEY_OUTPUT_DIR": str(tmp_path),
        },
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2).read()
                break
            except OSError:
                time.sleep(0.1)
        poster = threading.Thread(target=_post_quietly, args=(port, sample_task()), daemon=True)
        poster.start()
        time.sleep(0.8)
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/healthz", timeout=5
        ) as health:  # still answering while a book is under way
            assert json.loads(health.read())["status"] == "ok"
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)

        assert process.wait(timeout=15) == 0 and time.monotonic() - started < 10
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        errors = process.stderr.read() if process.stderr else ""
        platform.stop()
    assert "Traceback" not in errors and '"event": "service.stop"' in errors
    assert not list(tmp_path.rglob("*.part"))


def _post_quietly(port: int, task: dict[str, Any]) -> None:
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        connection.request("POST", "/v1/solve", body=json.dumps(task).encode())
        connection.getresponse().read()
    except OSError:
        pass  # the service went away while the book was under way: that is the point of the test
