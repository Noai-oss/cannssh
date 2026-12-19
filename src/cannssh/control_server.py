"""Authenticated loopback control API and CLI client discovery."""

import hmac
import json
import os
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from .config import DATA, atomic_write
from .errors import ConnectError, RetryableError
from .local_http import local_http
from .local_runtime import try_manager_lock

CONTROL_REQUEST_TIMEOUT = 3.0
CONTROL_POLL_INTERVAL = 0.5
MAX_CONTROL_BODY_BYTES = 4096


@contextmanager
def serve_control(
    runtime: Path,
    status: Callable[[], dict[str, Any]],
    action: Callable[[str, str | None], None],
) -> Iterator[HTTPServer]:
    """Publish a control endpoint; the manager handles one request at a time."""
    token = secrets.token_hex(32)

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(CONTROL_REQUEST_TIMEOUT)

        def log_message(self, *_: object) -> None:
            pass

        def respond(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def authorized(self) -> bool:
            return hmac.compare_digest(
                self.headers.get("Authorization", "").encode("utf-8"),
                ("Bearer " + token).encode("ascii"),
            )

        def discard_body(self) -> None:
            # Closing with unread request bytes makes Windows reset the
            # connection, so a rejected request could lose its response.
            try:
                size = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                self.close_connection = True
                return
            if 0 < size <= MAX_CONTROL_BODY_BYTES:
                self.rfile.read(size)

        def do_GET(self) -> None:
            self.discard_body()
            if not self.authorized():
                self.respond(403, {})
            elif self.path == "/status":
                self.respond(200, status())
            else:
                self.respond(404, {})

        def do_POST(self) -> None:
            if not self.authorized():
                self.discard_body()
                self.respond(403, {})
                return
            if self.path not in ("/start", "/stop", "/check-remove"):
                self.discard_body()
                self.respond(404, {})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= MAX_CONTROL_BODY_BYTES:
                    raise ValueError()
                body = json.loads(self.rfile.read(size))
                name = body.get("name")
                if name is not None and not isinstance(name, str):
                    raise ValueError()
                if self.path == "/check-remove" and not name:
                    raise ValueError()
                action(self.path[1:], name)
                self.respond(200, {"success": True})
            except ConnectError as error:
                self.respond(200, {"success": False, "message": str(error)})
            except (ValueError, AttributeError):
                self.respond(400, {})

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = CONTROL_POLL_INTERVAL
        discovery = runtime / "control.json"
        atomic_write(
            discovery,
            json.dumps(
                {"pid": os.getpid(), "port": server.server_port, "token": token}
            ),
        )
        try:
            yield server
        finally:
            discovery.unlink(missing_ok=True)


def control(
    action: str = "status", name: str | None = None, data: Path = DATA
) -> dict[str, Any] | None:
    try:
        info = json.loads((data / "runtime/control.json").read_text())
    except FileNotFoundError:
        if action == "status":
            return None
        raise ConnectError("后台控制接口已关闭，无法提交请求。") from None
    with try_manager_lock(data) as offline:
        if offline:
            if action == "status":
                return None
            raise ConnectError("后台控制接口已关闭，无法提交请求。")
    try:
        return local_http(
            info["port"],
            "/" + action,
            None if action == "status" else {"name": name},
            token=info["token"],
            timeout=CONTROL_REQUEST_TIMEOUT,
        )
    except ConnectError:
        if action != "status":
            raise
        raise RetryableError("无法获取后台状态，请稍后重试。") from None
