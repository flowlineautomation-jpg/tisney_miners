"""The service: ``GET /healthz`` and ``POST /v1/solve`` (one task in, one book or one typed error out), on the standard library.

Start it with ``python -m src.main`` (this is the manifest's ``agent.entrypoint``). It listens on ``$PORT`` (default 8080) on every
address of the container; the validator calls it from outside, over the run's own network, and publishes no port.

What it is careful about, because screening probes it:

* a malformed task is ``1010`` and an unsupported protocol ``1020``, before anything is read from the environment or spent;
* a task field it does not know is ignored; every string in a task is data, never an instruction;
* one task at a time (``runtime.max_parallel_tasks`` is 1), nothing kept from one task to the next;
* ``/healthz`` answers while a book is being made (one thread per request), and SIGTERM stops the work at its next step: no new paid call is
  started, no half-written file is left in the output directory;
* nothing secret in any answer, any log line or any picture: the two tokens are registered with :mod:`src.logs` the moment they are read.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from src import config, net
from src.artifacts import ArtifactStore
from src.errors import AgentFailure, Code
from src.gateway import Gateway, UnusableAnswer, check_token
from src.limits import Limits, Stopped
from src.logs import log, register_secret
from src.pipeline import Context, solve
from src.task import Task, clean, parse_task


# ------------------------------------------------------------------------------------ settings
def _url(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    try:
        return net.check_url(value)
    except ValueError:
        raise AgentFailure(
            Code.INVALID_PROXY_URL_SETTING, f"{name} is missing or is not an http(s) URL.", setting=name
        ) from None


@dataclass(frozen=True)
class Settings:
    """What ``start`` gave the container: where the gateway and the artifact store are, and the token for each."""

    proxy_url: str
    proxy_token: str
    upload_url: str
    artifact_token: str
    download_url: str | None = None  # where a task's reference files are read; only needed when a character has some

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        for name in ("BOOK_PROXY_TOKEN", "BOOK_ARTIFACT_TOKEN"):
            register_secret(
                env.get(name)
            )  # before anything can fail: whatever is said about a bad token must not repeat it
        return cls(
            proxy_url=_url(env, "BOOK_MODEL_PROXY_URL"),
            proxy_token=check_token(env.get("BOOK_PROXY_TOKEN"), "BOOK_PROXY_TOKEN"),
            upload_url=_url(env, "BOOK_ARTIFACT_UPLOAD_URL"),
            artifact_token=check_token(env.get("BOOK_ARTIFACT_TOKEN"), "BOOK_ARTIFACT_TOKEN"),
            download_url=_url(env, "BOOK_ARTIFACT_DOWNLOAD_URL") if env.get("BOOK_ARTIFACT_DOWNLOAD_URL") else None,
        )


def _hinted(model: str, hints: tuple[str, ...]) -> bool:
    return any(hint in model.lower() for hint in hints)


def _draws(model: str) -> bool:
    return _hinted(model, config.IMAGE_MODEL_HINTS)


@dataclass(frozen=True)
class Models:
    """The three models of a book: one writes, one looks at pictures, one paints."""

    text: str
    vision: str
    image: str


def choose_models(task: Task, env: Mapping[str, str]) -> Models:
    """The models of this book. A model set in the image's environment is used as it is, but must be approved when the task lists the
    approved ones; a default that is not approved is replaced by one that is. The vision model must accept pictures: the default one when
    it is approved, else an approved model whose id says it sees, else the text model, said in the log because it is a guess."""
    allowed = task.allowed_models

    def configured(setting: str) -> str:
        value = env.get(setting, "").strip()
        if value and allowed and value not in allowed:
            raise AgentFailure(
                Code.GENERATION_FAILED,
                f"The model set in {setting} is not in the approved list.",
                setting=setting,
                approved=list(allowed),
            )
        return value

    def pick(setting: str, default: str, drawing: bool) -> str:
        if value := configured(setting):
            return value
        if not allowed or default in allowed:
            return default
        fitting = [m for m in allowed if _draws(m) == drawing]
        if not fitting:
            raise AgentFailure(
                Code.GENERATION_FAILED,
                f"No approved model can {'draw pictures' if drawing else 'write the story'}.",
                approved=list(allowed),
            )
        return fitting[0]

    text = pick("TISNEY_TEXT_MODEL", config.DEFAULT_TEXT_MODEL, False)
    image = pick("TISNEY_IMAGE_MODEL", config.DEFAULT_IMAGE_MODEL, True)
    vision = configured("TISNEY_VISION_MODEL")
    if not vision:
        if not allowed or config.DEFAULT_VISION_MODEL in allowed:
            vision = config.DEFAULT_VISION_MODEL
        else:
            seeing = [m for m in allowed if not _draws(m) and _hinted(m, config.VISION_MODEL_HINTS)]
            vision = text if text in seeing or not seeing else seeing[0]
            if vision == text and text not in seeing:
                log(
                    "models.vision_assumed",
                    level="warning",
                    reason="no approved model says it accepts pictures; the text model is used",
                )
    return Models(text, vision, image)


def _task_id_of(raw: bytes) -> str | None:
    """The ``task_id`` of a task that may be broken in every other way, so that a typed error can say whose task it answers."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    return clean(data.get("task_id"), 128) or None


def _where(error: BaseException) -> str:
    """Where an unexpected error happened, as ``file:line`` of the innermost frame: enough to find it, and nothing of any value in it."""
    frames = traceback.extract_tb(error.__traceback__)
    return f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else ""


# ------------------------------------------------------------------------------------ the agent
class Agent:
    """The application, apart from HTTP: ``health()`` and ``solve(body)``."""

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        *,
        output_dir: str | Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        send: Callable[..., net.Response] = net.request,
        sleep: Callable[[float], object] | None = None,
    ) -> None:
        self._env = os.environ if env is None else env
        self._output_dir = Path(output_dir or config.OUTPUT_DIR)
        self._clock = clock
        self._send = send
        self._sleep = sleep
        self._busy = threading.Lock()
        self._limits: Limits | None = None  # of the task being worked on, so that SIGTERM can stop it
        self._cancelled = threading.Event()

    @staticmethod
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "protocol_version": config.PROTOCOL_VERSION,
            "agent_version": config.AGENT_VERSION,
            "supported_challenges": [config.CHALLENGE_ID],
        }

    def cancel(self) -> None:
        """Stop the task being worked on at its next step (SIGTERM): no new paid call is started. Safe to call from a signal handler thread."""
        self._cancelled.set()
        limits = self._limits
        if limits is not None:
            limits.stop()

    def solve(self, raw: bytes) -> tuple[int, dict[str, Any]]:
        """``(HTTP status, JSON body)``: the book, or ``{"status": "failed", "error": {...}}``. Never raises."""
        if not self._busy.acquire(blocking=False):
            return 429, AgentFailure(Code.INTERNAL_AGENT_ERROR, "This agent runs one task at a time.").body(
                _task_id_of(raw)
            )
        task_id = _task_id_of(raw)
        started = self._clock()
        try:
            task = parse_task(raw)
            task_id = task.task_id
            settings = Settings.from_env(
                self._env
            )  # after the task: a malformed task is 1010 whatever the environment looks like
            models = choose_models(task, self._env)
            limits = Limits(
                budget_usd=task.budget_usd, deadline_seconds=task.deadline_seconds, clock=self._clock, sleep=self._sleep
            )
            self._limits = limits
            if self._cancelled.is_set():
                limits.stop()
            ctx = Context(
                task=task,
                gateway=Gateway(settings.proxy_url, settings.proxy_token, limits, clock=self._clock, send=self._send),
                store=ArtifactStore(
                    settings.upload_url,
                    settings.artifact_token,
                    limits,
                    clock=self._clock,
                    send=self._send,
                    download_url=settings.download_url,
                ),
                limits=limits,
                output_dir=self._output_dir,
                text_model=models.text,
                vision_model=models.vision,
                image_model=models.image,
                cover_reference=self._env.get("TISNEY_COVER_REFERENCE", "").strip().lower()
                in ("1", "true", "yes", "on")
                or config.USE_COVER_REFERENCE,
            )
            log(
                "solve.start",
                task_id=task_id,
                pages=len(task.slots),
                characters=len(task.characters),
                budget_usd=str(task.budget_usd),
                deadline_seconds=task.deadline_seconds,
            )
            submission = solve(ctx)
            log(
                "solve.done",
                task_id=task_id,
                seconds=round(self._clock() - started, 2),
                spent_usd=None if limits.spent is None else str(limits.spent),
                calls=limits.calls,
            )
            return 200, submission
        except AgentFailure as failure:
            log(
                "solve.failed",
                level="warning",
                task_id=task_id,
                code=int(failure.code),
                name=failure.code.name,
                seconds=round(self._clock() - started, 2),
            )
            return failure.http_status, failure.body(task_id)
        except (Stopped, UnusableAnswer) as error:  # neither should get this far; both mean "no book"
            if self._cancelled.is_set():
                log("solve.cancelled", level="warning", task_id=task_id, seconds=round(self._clock() - started, 2))
                return 500, AgentFailure(
                    Code.INTERNAL_AGENT_ERROR, "The agent was told to stop before the book was done."
                ).body(task_id)
            log("solve.failed", level="error", task_id=task_id, error=type(error).__name__)
            return 500, AgentFailure(
                Code.GENERATION_FAILED, "The book could not be made.", error=type(error).__name__
            ).body(task_id)
        except Exception as error:  # noqa: BLE001 (the typed answer is the point: a stack trace would be neither safe nor useful to the platform)
            log("solve.crashed", level="error", task_id=task_id, error=type(error).__name__, where=_where(error))
            return 500, AgentFailure(
                Code.INTERNAL_AGENT_ERROR, "Unexpected internal error.", error=type(error).__name__
            ).body(task_id)
        finally:
            self._limits = None
            self._busy.release()


# --------------------------------------------------------------------------------------- HTTP
def make_handler(agent: Agent) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tisney-reference-agent"
        sys_version = ""
        timeout = (
            120  # a client that goes quiet in the middle of a request, or between two, does not hold a thread for ever
        )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (the base class's name)
            return  # the service logs what it did (src.logs), not who asked

        def _send(self, status: int, body: dict[str, Any], *, close: bool = False) -> None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            try:
                self.wfile.write(payload)
            except OSError:
                self.close_connection = (
                    True  # the caller went away (the validator killed the container or gave up): nothing to tell it
                )

        def _path(self) -> str:
            return self.path.split("?", 1)[0]

        def do_GET(self) -> None:  # noqa: N802
            if self._path() == "/healthz":
                self._send(200, agent.health())
            else:
                self._send(404, {"detail": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self._path() != "/v1/solve":
                self._send(404, {"detail": "not found"}, close=True)
                return
            declared = self.headers.get("Content-Length", "")
            if self.headers.get("Transfer-Encoding") or not declared.isdigit():
                failure = AgentFailure(Code.INVALID_TASK, "The task must be sent with a Content-Length.")
                self._send(411, failure.body(None), close=True)
                return
            length = int(declared)
            if length > config.MAX_TASK_BYTES:
                failure = AgentFailure(
                    Code.INVALID_TASK, "The task payload is too large.", limit_bytes=config.MAX_TASK_BYTES
                )
                self._send(413, failure.body(None), close=True)
                return
            try:
                raw = self.rfile.read(length)
            except OSError:
                self.close_connection = True
                return
            if len(raw) != length:
                self._send(
                    400,
                    AgentFailure(Code.INVALID_TASK, "The task ended before its declared length.").body(None),
                    close=True,
                )
                return
            status, body = agent.solve(raw)
            self._send(status, body)

        def _not_allowed(self) -> None:
            self._send(405, {"detail": "method not allowed"}, close=True)

        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _not_allowed  # noqa: N815

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A connection that broke (the validator's health check hangs up as soon as it has its status line) is one line of log, not a stack
        trace on every probe: a miner reading the log must be able to tell a harmless reset from a real fault."""
        error = sys.exc_info()[1]
        log(
            "http.connection_error",
            level="info" if isinstance(error, (ConnectionError, TimeoutError)) else "warning",
            error=type(error).__name__,
        )


def serve(agent: Agent, port: int, host: str = "0.0.0.0") -> None:  # noqa: S104 (a container's service: the validator reaches it from outside)
    server = Server((host, port), make_handler(agent))

    def stop(*_: object) -> None:
        agent.cancel()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("service.start", version=config.AGENT_VERSION, port=port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        log("service.stop")


def main() -> None:
    try:
        port = int(os.environ.get("PORT", config.DEFAULT_PORT))
    except ValueError:
        port = config.DEFAULT_PORT
    # TISNEY_OUTPUT_DIR is for running the service outside the sandbox (a laptop, a test): in the platform's container /work/output is used
    serve(
        Agent(output_dir=os.environ.get("TISNEY_OUTPUT_DIR") or None), port if 0 < port < 65536 else config.DEFAULT_PORT
    )


if __name__ == "__main__":
    main()
