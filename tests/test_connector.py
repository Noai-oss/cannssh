import base64
import gzip
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, redirect_stdout
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.error import URLError
from zipfile import ZipFile

import httpx
import ntsecuritycon
import win32api
import win32con
import win32security

import cannssh.control_server as control_api
import cannssh.helper as runtime
from cannssh import cli
from cannssh.cloud import Cloud, _require_https, connect_url
from cannssh.config import Environment, parse_config, save_config, write_ssh
from cannssh.errors import ConnectError, RetryableError
from cannssh.helper import Helper, port_free, probe_ssh
from cannssh.local_runtime import (
    dpapi,
    process_alive,
    secure_directory,
)
from cannssh.manager import EnvironmentWorker, Manager

TOKEN = "test_token_not_a_real_credential"
KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nTEST\n-----END OPENSSH PRIVATE KEY-----\n"


@contextmanager
def platform_server(reply: Callable[[BaseHTTPRequestHandler], None]) -> Iterator[None]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            reply(self)

        def handle(self) -> None:
            try:
                super().handle()
            except ConnectionError:
                self.close_connection = True
                # Size limits and timeouts deliberately close the connection.

        def log_message(self, *_: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            client_type = httpx.Client

            def allow_test_server(request: httpx.Request) -> None:
                if (
                    request.url.scheme == "http"
                    and request.url.host == "127.0.0.1"
                    and request.url.port == server.server_port
                ):
                    return
                _require_https(request)

            # Only allow HTTP for this loopback fixture. All other production
            # client settings, including redirects and timeouts, remain in use.
            with (
                patch(
                    "cannssh.cloud.INSTANCES",
                    f"http://127.0.0.1:{server.server_port}",
                ),
                patch("cannssh.cloud._require_https", side_effect=allow_test_server),
                patch(
                    "cannssh.cloud.httpx.Client",
                    side_effect=lambda **options: client_type(
                        trust_env=False, **options
                    ),
                ),
            ):
                yield
        finally:
            server.shutdown()
            thread.join(timeout=3)


def api_reply(
    handler: BaseHTTPRequestHandler,
    data: bytes,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(data)))
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(data)


def helper_vsix(script: bytes, **metadata: str) -> bytes:
    output = BytesIO()
    package = {
        "publisher": "atomgit-cloudenv",
        "name": "CANNLabDevSpace",
        "version": runtime.HELPER_VERSION,
        **metadata,
    }
    with ZipFile(output, "w") as archive:
        archive.writestr("extension/package.json", json.dumps(package))
        archive.writestr("extension/dist/src/helper/port-forward-hub.js", script)
        archive.writestr("../unwanted.txt", "must not be extracted")
    return output.getvalue()


class ConnectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="cannssh-test-")
        self.addCleanup(self.temporary.cleanup)
        self.data = Path(self.temporary.name)

    def test_config_rejects_duplicate_ports_ids_aliases_and_escaping_paths(
        self,
    ) -> None:
        first = {"name": "cpu", "devenvId": "abc", "localPort": 22222}
        for second in [
            {"name": "gpu", "devenvId": "xyz", "localPort": 22222},
            {"name": "gpu", "devenvId": "abc", "localPort": 22223},
            {"name": "cpu", "devenvId": "xyz", "localPort": 22223},
            {"name": "CPU", "devenvId": "xyz", "localPort": 22223},
            {"name": "gpu", "devenvId": "ABC", "localPort": 22223},
        ]:
            with self.assertRaises(ConnectError):
                parse_config({"environments": [first, second]})
        for value in [0, 65536, True, "22222"]:
            with self.assertRaises(ConnectError):
                parse_config({"environments": [{**first, "localPort": value}]})
        with self.assertRaises(ConnectError):
            parse_config({"environments": [{**first, "devenvId": "../../escape"}]})

    def test_cli_redirected_output_is_utf8_and_errors_have_exit_codes(self) -> None:
        env = {
            **os.environ,
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": "ascii",
            "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]),
        }
        for args, expected_code, expected_text in [
            (["--help"], 0, "非官方 CANNLab SSH"),
            (["start", ":invalid-alias"], 1, "未找到配置的环境"),
            (["unknown-command"], 2, "invalid choice"),
        ]:
            result = subprocess.run(
                [sys.executable, "-m", "cannssh.cli", *args],
                cwd=self.data,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(result.returncode, expected_code)
            output = result.stdout + result.stderr
            self.assertIn(expected_text, output)
            self.assertNotIn("Traceback", output)

    def test_user_directory_is_independent_of_source_and_working_directory(
        self,
    ) -> None:
        profile = self.data / "user"
        data = profile / ".cannssh"
        data.mkdir(parents=True)
        saved = {"name": "saved", "devenvId": "abc", "localPort": 22222}
        (data / "config.json").write_text(json.dumps({"environments": [saved]}))
        cwd = self.data / "elsewhere"
        cwd.mkdir()
        (cwd / "config.json").write_text("this must not be read")
        env = {
            **os.environ,
            "USERPROFILE": str(profile),
            "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]),
        }
        code = (
            "import json; from cannssh import config; e=config.load_config()[0]; "
            "print(json.dumps({'data':str(config.DATA), 'name':e.name, "
            "'key':str(e.key_path(config.DATA)), 'ssh':str(e.ssh_path(config.DATA))}))"
        )
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", code],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(Path(output["data"]), data)
        self.assertEqual(output["name"], "saved")
        self.assertEqual(Path(output["key"]), data / "keys/abc")
        self.assertEqual(Path(output["ssh"]), data / "runtime/ssh-saved.conf")

    def test_keys_and_ssh_configs_are_separate_per_environment(self) -> None:
        environments = parse_config(
            {
                "environments": [
                    {"name": "cpu", "devenvId": "abc", "localPort": 22222},
                    {"name": "gpu", "devenvId": "xyz", "localPort": 22223},
                ]
            }
        )
        self.assertEqual(environments[0].key_path(self.data), self.data / "keys/abc")
        self.assertEqual(environments[1].key_path(self.data), self.data / "keys/xyz")
        for environment in environments:
            write_ssh(environment, "developer", self.data)
            content = environment.ssh_path(self.data).read_text(encoding="utf-8")
            self.assertIn(f"Port {environment.port}", content)
            self.assertIn(
                f'IdentityFile "{environment.key_path(self.data).as_posix()}"', content
            )
        self.assertNotEqual(
            environments[0].ssh_path(self.data), environments[1].ssh_path(self.data)
        )

    def test_openssh_uses_environment_identity_when_a_port_is_reused(self) -> None:
        ssh = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"

        def host_key_alias(environment: Environment) -> str:
            write_ssh(environment, "developer", self.data)
            result = subprocess.run(
                [
                    str(ssh),
                    "-G",
                    "-F",
                    str(environment.ssh_path(self.data)),
                    environment.name,
                ],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            options = dict(line.split(" ", 1) for line in result.stdout.splitlines())
            self.assertEqual(options["stricthostkeychecking"], "accept-new")
            return options["hostkeyalias"]

        first = host_key_alias(Environment("cpu", "abc", 22222))
        self.assertNotEqual(first, host_key_alias(Environment("cpu", "xyz", 22222)))
        self.assertEqual(first, host_key_alias(Environment("renamed", "abc", 22223)))

    def test_environment_list_rejects_malformed_entries(self) -> None:
        valid = {"devstage_id": "abc", "id": 42, "name": "cpu", "status": "2"}
        with Cloud(TOKEN) as cloud, patch.object(cloud, "get") as get:
            get.return_value = {"content": [valid.copy()]}
            self.assertEqual(cloud.list(), [valid])
            for entry in (
                None,
                {},
                valid | {"devstage_id": []},
                valid | {"name": None},
                valid | {"status": None},
                valid | {"id": ""},
            ):
                with self.subTest(entry=entry):
                    get.return_value = {"content": [valid.copy(), entry]}
                    with self.assertRaisesRegex(ConnectError, "环境列表格式无效"):
                        cloud.list()

    def test_api_uses_instance_id_and_sends_token_only_in_header(self) -> None:
        urls = []
        connections = []
        headers = []

        def transport(handler: BaseHTTPRequestHandler) -> None:
            url = handler.path
            urls.append(url)
            connections.append(handler.client_address)
            headers.append(handler.headers.get("access-token"))
            if url.endswith("?devenv_type=1"):
                item = {
                    "id": "api-id",
                    "devstage_id": "abc",
                    "name": "cpu",
                    "status": 2,
                }
                result = {"content": [item]}
            elif "/private-keys/" in url:
                result = base64.b64encode(KEY.encode()).decode()
            elif "/connect-urls/" in url:
                result = {"connect_url": "wss://upstream.example/connect?sign=test"}
            else:
                result = {"content": json.dumps({"content": {"username": "developer"}})}
            api_reply(
                handler,
                json.dumps({"error_code": "0000", "result": result}).encode(),
            )

        with platform_server(transport), Cloud(TOKEN) as cloud:
            username, key, url = cloud.connection("abc")
        self.assertEqual((username, key), ("developer", KEY))
        self.assertEqual(
            url, "wss://dev.gitcode.com/api/v1/proxy/vscode/connect?sign=test"
        )
        self.assertTrue(all("api-id" in url for url in urls[1:]))
        self.assertTrue(all(TOKEN not in url for url in urls))
        self.assertEqual(headers, [TOKEN] * 4)
        self.assertEqual(len(set(connections)), 1)

    def test_api_errors_do_not_echo_credentials_or_server_bodies(self) -> None:
        cases = [
            (401, TOKEN),
            (302, TOKEN),
            (200, TOKEN),
            (200, "[]"),
            (200, '{"error_code":"0000"}'),
        ]
        for code, body in cases:
            seen = []

            def reply(
                handler: BaseHTTPRequestHandler,
                seen: list[str] = seen,
                body: str = body,
                code: int = code,
            ) -> None:
                seen.append(handler.path)
                api_reply(
                    handler, body.encode(), code, {"Location": "/must-not-follow"}
                )

            with (
                platform_server(reply),
                Cloud(TOKEN) as cloud,
                self.assertRaises(ConnectError) as caught,
            ):
                cloud.list()
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertEqual(seen, ["/?devenv_type=1"])
        with self.assertRaises(ConnectError):
            connect_url("ws://plaintext.example/endpoint")

    def test_api_caps_decompressed_response_size(self) -> None:
        def reply(handler: BaseHTTPRequestHandler) -> None:
            api_reply(
                handler,
                gzip.compress(b" " * 2048),
                headers={"Content-Encoding": "gzip"},
            )

        with (
            platform_server(reply),
            patch("cannssh.cloud.MAX_RESPONSE_BYTES", 1024),
            Cloud(TOKEN) as cloud,
            self.assertRaisesRegex(ConnectError, "4 MiB"),
        ):
            cloud.list()

    def test_api_classifies_temporary_and_actionable_failures(self) -> None:
        for status in (401, 403, 404, 408, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                reply = partial(api_reply, data=TOKEN.encode(), status=status)
                with (
                    platform_server(reply),
                    Cloud(TOKEN) as cloud,
                    self.assertRaises(ConnectError) as caught,
                ):
                    cloud.list()
                self.assertEqual(
                    isinstance(caught.exception, RetryableError),
                    status in (408, 429, 500, 502, 503, 504),
                )
                self.assertNotIn(TOKEN, str(caught.exception))

    def test_api_read_timeout_rejects_stalled_response_body(self) -> None:
        def reply(handler: BaseHTTPRequestHandler) -> None:
            body = b'{"error_code":"0000","result":{"content":[]}}'
            handler.send_response(200)
            handler.send_header("Content-Length", str(1 + len(body)))
            handler.end_headers()
            handler.wfile.write(b" ")
            handler.wfile.flush()
            time.sleep(0.5)
            handler.wfile.write(body)

        with platform_server(reply), Cloud(TOKEN) as cloud:
            cloud.client.timeout = httpx.Timeout(2.0, read=0.1)
            start = time.monotonic()
            with self.assertRaises(RetryableError):
                cloud.list()
            self.assertLess(time.monotonic() - start, 1.5)

    def test_api_read_timeout_allows_timely_chunks_past_timeout_duration(self) -> None:
        def reply(handler: BaseHTTPRequestHandler) -> None:
            body = b'{"error_code":"0000","result":{"content":[]}}'
            handler.send_response(200)
            handler.send_header("Content-Length", str(8 + len(body)))
            handler.end_headers()
            for _ in range(8):
                handler.wfile.write(b" ")
                handler.wfile.flush()
                time.sleep(0.05)
            handler.wfile.write(body)

        with platform_server(reply), Cloud(TOKEN) as cloud:
            cloud.client.timeout = httpx.Timeout(2.0, read=0.25)
            start = time.monotonic()
            self.assertEqual(cloud.list(), [])
            self.assertGreater(time.monotonic() - start, 0.25)

    def test_api_network_errors_do_not_echo_credentials(self) -> None:
        with (
            Cloud(TOKEN) as cloud,
            patch.object(cloud.client, "stream", side_effect=httpx.ConnectError(TOKEN)),
            self.assertRaises(RetryableError) as caught,
        ):
            cloud.list()
        self.assertFalse(TOKEN in str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_api_debug_logs_do_not_echo_credentials_or_response_bodies(self) -> None:
        def reply(handler: BaseHTTPRequestHandler) -> None:
            api_reply(handler, TOKEN.encode(), 401)

        with (
            self.assertLogs("httpx", level="DEBUG") as httpx_logs,
            self.assertLogs("httpcore", level="DEBUG") as httpcore_logs,
            platform_server(reply),
            Cloud(TOKEN) as cloud,
            self.assertRaises(ConnectError),
        ):
            cloud.list()
        logs = "\n".join(httpx_logs.output + httpcore_logs.output)
        self.assertFalse(TOKEN in logs)

    def test_api_rejects_plain_http_outside_test_transport(self) -> None:
        with (
            patch("cannssh.cloud.INSTANCES", "http://127.0.0.1:1"),
            Cloud(TOKEN) as cloud,
            self.assertRaisesRegex(ConnectError, "只允许 HTTPS"),
        ):
            cloud.list()

    def test_stopped_environment_does_not_fetch_keys(self) -> None:
        with Cloud(TOKEN) as cloud:
            item = {"devstage_id": "abc", "id": "api", "name": "cpu", "status": 0}
            cloud.get = Mock(return_value={"content": [item]})
            with self.assertRaisesRegex(ConnectError, "环境未运行"):
                cloud.connection("abc")
            cloud.get.assert_called_once()

    def test_process_query_does_not_kill_a_live_process(self) -> None:
        process = subprocess.Popen(
            [sys.executable, "-c", "import time;time.sleep(30)"],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            self.assertTrue(process_alive(process.pid))
            self.assertIsNone(process.poll())
        finally:
            process.terminate()
            process.wait(timeout=5)
        self.assertFalse(process_alive(process.pid))

    def test_dpapi_roundtrip(self) -> None:
        plain = b"fake-test-only-do-not-use"
        encrypted = dpapi(plain)
        self.assertNotEqual(encrypted, plain)
        self.assertEqual(dpapi(encrypted, decrypt=True), plain)

    def test_secure_directory_removes_extra_explicit_access(self) -> None:
        directory = self.data / "private"
        directory.mkdir()
        extra = win32security.ACL()
        extra.AddAccessAllowedAceEx(
            win32security.ACL_REVISION,
            win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE,
            ntsecuritycon.FILE_GENERIC_READ,
            win32security.CreateWellKnownSid(win32security.WinWorldSid),
        )
        win32security.SetNamedSecurityInfo(
            str(directory),
            win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION,
            None,
            None,
            extra,
            None,
        )
        secure_directory(directory)
        key = directory / "key"
        key.write_text("fake private file")
        with closing(
            win32security.OpenProcessToken(
                win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
            )
        ) as token:
            sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        for path in (directory, key):
            security = win32security.GetNamedSecurityInfo(
                str(path),
                win32security.SE_FILE_OBJECT,
                win32security.DACL_SECURITY_INFORMATION,
            )
            acl = security.GetSecurityDescriptorDacl()
            self.assertEqual(acl.GetAceCount(), 1)
            self.assertEqual(acl.GetAce(0)[2], sid)
            self.assertEqual(acl.GetAce(0)[1], ntsecuritycon.FILE_ALL_ACCESS)
        security = win32security.GetNamedSecurityInfo(
            str(directory),
            win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION,
        )
        self.assertTrue(
            security.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED
        )

    def test_ssh_probe_sends_first_and_reports_occupied_port(self) -> None:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            received = []

            def reply() -> None:
                with server.accept()[0] as client:
                    received.append(client.recv(512))
                    client.sendall(b"SSH-2.0-Test\r\n")

            thread = threading.Thread(target=reply)
            thread.start()
            probe_ssh(port)
            thread.join(timeout=2)
            self.assertTrue(received[0].startswith(b"SSH-2.0-"))
            with self.assertRaises(ConnectError):
                port_free(port)

    def test_recovery_refreshes_url_keeps_port_and_does_not_touch_other_environment(
        self,
    ) -> None:
        helper = Mock(spec=Helper)
        worker = EnvironmentWorker(Environment("cpu", "abc", 22222), helper, self.data)
        connection = Mock(
            side_effect=[
                ("developer", KEY, "wss://one"),
                ("developer", KEY, "wss://two"),
            ]
        )
        with (
            patch("cannssh.manager.other_forward", return_value=[]),
            patch("cannssh.manager.read_pat", return_value=TOKEN),
            patch("cannssh.manager.port_free"),
            patch("cannssh.manager.probe_ssh"),
            patch("cannssh.manager.Cloud") as api,
        ):
            api.return_value.__enter__.return_value.connection = connection
            worker.connect()
            worker.connect()
        self.assertEqual(
            [call.args for call in helper.forward.call_args_list],
            [("abc", 22222), ("abc", 22222)],
        )
        self.assertEqual(
            [call.args for call in helper.create.call_args_list],
            [("abc", "wss://one"), ("abc", "wss://two")],
        )
        self.assertEqual(helper.remove.call_args_list, [call("abc"), call("abc")])
        helper.close.assert_not_called()

    def test_healthy_checks_do_not_call_forwarding_or_platform_apis(self) -> None:
        helper = Mock(spec=Helper)
        worker = EnvironmentWorker(Environment("cpu", "abc", 22222), helper, self.data)
        worker.next_probe = 60
        with (
            patch("cannssh.manager.time.monotonic", return_value=5) as clock,
            patch("cannssh.manager.probe_ssh") as probe,
            patch("cannssh.manager.Cloud") as api,
            patch("cannssh.manager.other_forward") as other,
        ):
            worker.check()
            probe.assert_not_called()
            clock.return_value = 60
            worker.check()
            probe.assert_called_once_with(22222)
        self.assertEqual(helper.mock_calls, [call.is_running(), call.is_running()])
        api.assert_not_called()
        other.assert_not_called()

    def test_transient_failure_recovers_without_rebuilding_and_resets_grace(
        self,
    ) -> None:
        helper = Mock(spec=Helper)
        worker = EnvironmentWorker(Environment("cpu", "abc", 22222), helper, self.data)
        with (
            patch("cannssh.manager.time.monotonic", return_value=60) as clock,
            patch(
                "cannssh.manager.probe_ssh",
                side_effect=[
                    RetryableError("offline"),
                    None,
                    RetryableError("offline"),
                ],
            ) as probe,
            patch("cannssh.manager.Cloud") as api,
            patch("cannssh.manager.other_forward") as other,
        ):
            worker.check()
            self.assertEqual(worker.state["phase"], "recovering")
            clock.return_value = 65
            worker.check()
            self.assertEqual(probe.call_count, 1)
            clock.return_value = 75
            worker.check()
            self.assertEqual(worker.state["phase"], "ready")
            self.assertIsNone(worker.unhealthy_since)
            clock.return_value = 180
            worker.check()
            self.assertEqual(worker.unhealthy_since, 180)
            self.assertEqual(worker.state["phase"], "recovering")
        self.assertEqual(helper.mock_calls, [call.is_running()] * 4)
        api.assert_not_called()
        other.assert_not_called()

    def test_persistent_failure_waits_full_grace_before_refreshing_fixed_port(
        self,
    ) -> None:
        helper = Mock(spec=Helper)
        worker = EnvironmentWorker(Environment("cpu", "abc", 22222), helper, self.data)
        with (
            patch("cannssh.manager.time.monotonic", return_value=60) as clock,
            patch(
                "cannssh.manager.probe_ssh", side_effect=RetryableError("offline")
            ) as probe,
            patch("cannssh.manager.Cloud") as api,
            patch("cannssh.manager.read_pat", return_value=TOKEN),
            patch("cannssh.manager.other_forward", return_value=[]),
            patch("cannssh.manager.port_free") as free,
        ):
            for instant in (60, 75, 90, 105, 120, 135):
                clock.return_value = instant
                worker.check()
            self.assertEqual(helper.mock_calls, [call.is_running()] * 6)
            api.assert_not_called()
            clock.return_value = 150
            with self.assertRaisesRegex(RetryableError, "持续不可用"):
                worker.check()
            api.return_value.__enter__.return_value.connection.return_value = (
                "developer",
                KEY,
                "wss://fresh",
            )
            probe.side_effect = None
            worker.connect()
            free.assert_called_once_with(22222)
        helper.remove.assert_called_once_with("abc")
        helper.create.assert_called_once_with("abc", "wss://fresh")
        helper.forward.assert_called_once_with("abc", 22222)
        helper.close.assert_not_called()
        self.assertEqual(worker.state["phase"], "ready")
        self.assertIsNone(worker.unhealthy_since)

    def test_success_at_grace_deadline_keeps_existing_forward(self) -> None:
        helper = Mock(spec=Helper)
        worker = EnvironmentWorker(Environment("cpu", "abc", 22222), helper, self.data)
        with (
            patch("cannssh.manager.time.monotonic", return_value=60) as clock,
            patch(
                "cannssh.manager.probe_ssh",
                side_effect=[RetryableError("offline"), None],
            ),
        ):
            worker.check()
            clock.return_value = 150
            worker.check()
        self.assertEqual(worker.state["phase"], "ready")
        self.assertEqual(helper.mock_calls, [call.is_running(), call.is_running()])

    def test_helper_exit_does_not_wait_for_probe_or_recovery_grace(self) -> None:
        helper = Mock(spec=Helper)
        helper.is_running.return_value = False
        worker = EnvironmentWorker(Environment("cpu", "abc", 22222), helper, self.data)
        worker.next_probe = 100
        worker.unhealthy_since = 1
        with (
            patch("cannssh.manager.time.monotonic", return_value=5),
            patch("cannssh.manager.probe_ssh") as probe,
            self.assertRaisesRegex(RetryableError, "helper 已退出"),
        ):
            worker.check()
        probe.assert_not_called()

    def test_occupied_port_aborts_rebuild_without_fetching_credentials(self) -> None:
        helper = Mock(spec=Helper)
        worker = EnvironmentWorker(Environment("cpu", "abc", 22222), helper, self.data)
        with (
            patch("cannssh.manager.other_forward", return_value=[]),
            patch("cannssh.manager.port_free", side_effect=ConnectError("occupied")),
            patch("cannssh.manager.Cloud") as api,
            self.assertRaisesRegex(ConnectError, "occupied"),
        ):
            worker.connect()
        helper.remove.assert_called_once_with("abc")
        helper.create.assert_not_called()
        helper.forward.assert_not_called()
        helper.close.assert_not_called()
        api.assert_not_called()

    def test_conflict_releases_only_affected_hub_without_calling_cloud(self) -> None:
        helper = Mock()
        worker = EnvironmentWorker(Environment("cpu", "abc", 22222), helper, self.data)
        with (
            patch("cannssh.manager.other_forward", return_value=[43917]),
            patch("cannssh.manager.Cloud") as api,
            self.assertRaises(RetryableError),
        ):
            worker.connect()
        helper.remove.assert_called_once_with("abc")
        helper.close.assert_not_called()
        api.assert_not_called()

    def test_stopping_one_worker_does_not_stop_others_or_global_helper(self) -> None:
        with patch("cannssh.manager.Helper"):
            manager = Manager(self.data)
        manager.helper.may_have_inherited_hubs.return_value = False
        first = EnvironmentWorker(
            Environment("cpu", "abc", 22222), manager.helper, self.data
        )
        second = EnvironmentWorker(
            Environment("gpu", "xyz", 22223), manager.helper, self.data
        )
        manager.workers = {"cpu": first, "gpu": second}
        manager.action("stop", "cpu")
        self.assertTrue(first.stop_event.is_set())
        self.assertFalse(second.stop_event.is_set())
        self.assertFalse(manager.stop_event.is_set())
        manager.helper.close.assert_not_called()

    def test_fixed_port_mismatch_is_rejected_and_hub_removed(self) -> None:
        helper = object.__new__(Helper)
        helper.port = 9999
        helper.remove = Mock()
        with (
            patch(
                "cannssh.helper.local_http",
                return_value={"success": True, "localPort": 33333},
            ),
            self.assertRaises(ConnectError),
        ):
            helper.forward("abc", 22222)
        helper.remove.assert_called_once_with("abc")

    def test_install_helper_downloads_verified_package_and_reuses_cache(self) -> None:
        script = "// 测试\r\nconsole.log('helper');\n".encode()
        digest = hashlib.sha256(script).hexdigest()
        for compressed in (False, True):
            with self.subTest(gzip=compressed):
                root = self.data / ("gzip" if compressed else "plain")
                package = helper_vsix(script)
                response = BytesIO(gzip.compress(package) if compressed else package)
                response.headers = {"Content-Encoding": "gzip"} if compressed else {}
                with (
                    patch("cannssh.helper.urlopen", return_value=response) as download,
                    patch("cannssh.helper.HELPER_SHA256", digest),
                    patch("cannssh.helper.HELPER_RUNTIME_SHA256", digest),
                    patch("cannssh.helper.patched_helper", return_value=script),
                    patch(
                        "cannssh.helper.Path.home",
                        side_effect=AssertionError("Must not look for VS Code"),
                    ),
                    redirect_stdout(StringIO()),
                ):
                    runtime.install_helper(root)
                    runtime.install_helper(root)
                    Helper(root)  # The installed metadata is accepted by the runtime.
                download.assert_called_once_with(runtime.HELPER_URL, timeout=30)
                self.assertNotIn("/latest/", runtime.HELPER_URL)
                self.assertEqual(
                    (root / "helper/port-forward-hub.cjs").read_bytes(), script
                )
                manifest = json.loads((root / "helper/manifest.json").read_text())
                self.assertEqual(manifest["sha256"], digest)
                self.assertFalse((self.data / "unwanted.txt").exists())

    def test_install_helper_rejects_failed_downloads_without_overwriting_cache(
        self,
    ) -> None:
        directory = self.data / "helper"
        directory.mkdir()
        script_path = directory / "port-forward-hub.cjs"
        manifest_path = directory / "manifest.json"
        script_path.write_bytes(b"previous-helper")
        manifest_path.write_bytes(b"previous-manifest")
        current = b"expected-helper"
        cases = [
            helper_vsix(current, version="0.0.0"),
            helper_vsix(b"wrong-helper"),
            b"not-a-zip",
            URLError("offline"),
        ]
        for case in cases:
            with self.subTest(case=type(case).__name__):
                response = BytesIO(case) if isinstance(case, bytes) else None
                if response:
                    response.headers = {}
                with (
                    patch(
                        "cannssh.helper.urlopen",
                        return_value=response,
                        side_effect=case if isinstance(case, Exception) else None,
                    ),
                    patch(
                        "cannssh.helper.HELPER_SHA256",
                        hashlib.sha256(current).hexdigest(),
                    ),
                    redirect_stdout(StringIO()),
                    self.assertRaises(ConnectError),
                ):
                    runtime.install_helper(self.data)
                self.assertEqual(script_path.read_bytes(), b"previous-helper")
                self.assertEqual(manifest_path.read_bytes(), b"previous-manifest")

    def test_manager_control_and_os_lock(self) -> None:
        data = self.data
        save_config(
            [Environment("cpu", "abc", 22222), Environment("gpu", "xyz", 22223)],
            data,
        )
        helper = Mock()

        def run_worker(worker: EnvironmentWorker) -> None:
            worker.update("ready", "test ready")
            worker.stop_event.wait()
            worker.update("stopped", "test stopped")

        with (
            patch("cannssh.manager.Helper", return_value=helper),
            patch.object(EnvironmentWorker, "run", run_worker),
        ):
            manager = Manager(self.data)
            thread = threading.Thread(target=manager.run)
            thread.start()
            try:
                for _ in range(100):
                    status = control_api.control(data=data)
                    if status and len(status["environments"]) == 2:
                        break
                    time.sleep(0.02)
                self.assertEqual(
                    {e["name"] for e in status["environments"]}, {"cpu", "gpu"}
                )
                with self.assertRaises(ConnectError):
                    Manager(self.data).run()
                info = json.loads((data / "runtime/control.json").read_text())
                from cannssh.local_http import local_http

                with self.assertRaises(ConnectError):
                    local_http(info["port"], "/stop", {}, token="wrong")
                control_api.control("stop", data=data)
            finally:
                manager.stop_event.set()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertFalse((data / "runtime/control.json").exists())
            helper.close.assert_called()


if __name__ == "__main__":
    unittest.main()
