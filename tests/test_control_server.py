"""Control transport contracts, independent of Manager and cloud services."""

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from functools import partial
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from cannssh import cli
from cannssh.config import Environment, load_config, save_config
from cannssh.control_server import control, serve_control
from cannssh.errors import ConnectError
from cannssh.local_runtime import try_manager_lock
from cannssh.manager import EnvironmentWorker, Manager


class ControlServerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="cannssh-control-")
        self.addCleanup(temporary.cleanup)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.data = Path(temporary.name)
        self.runtime = self.data / "runtime"
        self.runtime.mkdir()
        self.assertTrue(stack.enter_context(try_manager_lock(self.data)))
        self.status = Mock(return_value={"pid": 1, "environments": []})
        self.action = Mock()
        self.server = stack.enter_context(
            serve_control(self.runtime, self.status, self.action)
        )
        self.info = json.loads((self.runtime / "control.json").read_text())
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def request(
        self,
        method: str,
        path: str,
        body: str | None = None,
        *,
        token: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        headers = dict(headers or {})
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        with closing(
            HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        ) as client:
            client.request(method, path, body=body, headers=headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())

    def test_authenticated_client_routes_status_and_actions(self) -> None:
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(control(data=self.data), self.status.return_value)
        self.status.assert_called_once()
        for action, name in (("start", "cpu"), ("stop", None)):
            self.assertEqual(control(action, name, self.data), {"success": True})
            self.action.assert_called_with(action, name)

    def test_unauthorized_requests_do_not_reach_callbacks(self) -> None:
        for token in (None, "incorrect-token", "\u00e9"):
            for method, path in (("GET", "/status"), ("POST", "/stop")):
                with self.subTest(token=token, method=method):
                    code, _ = self.request(method, path, "{}", token=token)
                    self.assertEqual(code, 403)
        self.status.assert_not_called()
        self.action.assert_not_called()

    def test_invalid_requests_do_not_reach_action(self) -> None:
        for body, headers in (
            ("not json", {}),
            ("[]", {}),
            ('{"name":42}', {}),
            ("", {"Content-Length": "-1"}),
            ("", {"Content-Length": "4097"}),
            ("", {"Content-Length": "invalid"}),
        ):
            with self.subTest(body=body, headers=headers):
                code, _ = self.request(
                    "POST", "/start", body, token=self.info["token"], headers=headers
                )
                self.assertEqual(code, 400)
        code, _ = self.request("POST", "/check-remove", "{}", token=self.info["token"])
        self.assertEqual(code, 400)
        for path in ("/unknown", "/reconnect", "/remove"):
            for method in ("GET", "POST"):
                code, _ = self.request(method, path, "{}", token=self.info["token"])
                self.assertEqual(code, 404)
        self.action.assert_not_called()

    def test_action_error_is_returned_to_cli(self) -> None:
        self.action.side_effect = ConnectError("请先启动环境。")
        with self.assertRaisesRegex(ConnectError, "请先启动环境"):
            control("start", "cpu", self.data)

    def test_live_manager_with_unavailable_status_blocks_stop_and_remove(self) -> None:
        environment = Environment("cpu", "exampleid", 22222)
        save_config([environment], self.data)
        key, ssh = environment.key_path(self.data), environment.ssh_path(self.data)
        key.parent.mkdir()
        key.touch()
        ssh.touch()
        (self.runtime / "control.json").write_text(
            json.dumps({**self.info, "token": "stale"})
        )
        with (
            patch.object(cli, "DATA", self.data),
            patch.object(cli, "load_config", partial(load_config, self.data)),
            patch.object(cli, "control", partial(control, data=self.data)),
        ):
            for command in ("stop", "remove"):
                with (
                    self.subTest(command=command),
                    patch("sys.argv", ["cannssh", command, "cpu"]),
                    self.assertRaises(ConnectError),
                ):
                    cli.main()
        self.action.assert_not_called()
        self.assertEqual(load_config(self.data), [environment])
        self.assertTrue(key.is_file())
        self.assertTrue(ssh.is_file())

    def test_stale_discovery_with_reused_pid_and_port_is_offline(self) -> None:
        offline = self.data / "offline"
        runtime = offline / "runtime"
        runtime.mkdir(parents=True)
        (runtime / "control.json").write_text(json.dumps(self.info))
        self.assertIsNone(control(data=offline))
        self.status.assert_not_called()
        with self.assertRaises(ConnectError):
            control("start", "cpu", offline)
        self.action.assert_not_called()

    def test_remove_refuses_live_worker_and_succeeds_after_explicit_stop(self) -> None:
        env = Environment("cpu", "exampleid", 22222)
        save_config([env], self.data)
        files = (env.key_path(self.data), env.ssh_path(self.data))
        for path in files:
            path.parent.mkdir(exist_ok=True)
            path.touch()

        def run_worker(worker: EnvironmentWorker) -> None:
            worker.stop_event.wait(5)
            worker.update("stopped", "转发已停止")

        with (
            patch("cannssh.manager.Helper") as helper,
            patch.object(EnvironmentWorker, "run", run_worker),
            patch.object(cli, "DATA", self.data),
            patch.object(cli, "control", partial(control, data=self.data)),
        ):
            helper.return_value.may_have_inherited_hubs.return_value = False
            manager = Manager(self.data)
            self.action.side_effect = manager.action
            self.status.side_effect = manager.status
            control("start", "cpu", self.data)
            worker = manager.workers["cpu"]
            try:
                with self.assertRaisesRegex(ConnectError, "仍在运行"):
                    cli.remove(SimpleNamespace(name="cpu"))
                self.assertTrue(all(p.is_file() for p in files))
                self.assertTrue(worker.is_alive())
                self.assertFalse(worker.stop_event.is_set())
                self.assertEqual(load_config(self.data), [env])
                control("stop", "cpu", self.data)
                worker.join(2)
                self.assertFalse(worker.is_alive())
            finally:
                worker.request_stop()
                worker.join(2)
            cli.remove(SimpleNamespace(name="cpu"))
            with self.assertRaisesRegex(ConnectError, "未找到"):
                control("start", "cpu", self.data)
            self.assertEqual(load_config(self.data), [])
            self.assertFalse(any(p.exists() for p in files))
            save_config([env], self.data)
            self.assertEqual(cli.control()["environments"], [])
            helper.return_value.remove.assert_not_called()

    def test_refresh_failure_does_not_reverse_a_completed_removal(self) -> None:
        save_config([Environment("cpu", "oldid", 22222)], self.data)
        with (
            patch.object(cli, "DATA", self.data),
            patch.object(
                cli, "control", side_effect=[{"success": True}, PermissionError()]
            ),
            patch("builtins.print") as output,
        ):
            cli.remove(SimpleNamespace(name="cpu"))
        self.assertEqual(load_config(self.data), [])
        output.assert_any_call("已删除 cpu 的本地配置。")
        self.assertIn("cannssh status", output.call_args.args[0])

    def test_removed_error_does_not_affect_other_workers_or_batch_start(self) -> None:
        old = Environment("cpu", "oldid", 22222)
        other = Environment("npu", "keepid", 22223)
        save_config([old, other], self.data)
        ready = threading.Event()

        def run_worker(worker: EnvironmentWorker) -> None:
            if worker.environment == old:
                worker.update("error", "环境不存在")
                return
            worker.update("ready", "ok")
            ready.set()
            worker.stop_event.wait(10)

        with (
            patch("cannssh.manager.Helper") as helper,
            patch.object(EnvironmentWorker, "run", run_worker),
            patch.object(cli, "DATA", self.data),
            patch.object(cli, "load_config", partial(load_config, self.data)),
            patch.object(cli, "control", partial(control, data=self.data)),
            patch("builtins.print"),
        ):
            helper.return_value.may_have_inherited_hubs.return_value = False
            manager = Manager(self.data)
            self.action.side_effect = manager.action
            self.status.side_effect = manager.status
            manager.start()
            active = manager.workers["npu"]
            try:
                failed = manager.workers["cpu"]
                failed.join(2)
                self.assertFalse(failed.is_alive())
                self.assertTrue(ready.wait(2))
                phases = {e["name"]: e["phase"] for e in cli.control()["environments"]}
                self.assertEqual(phases, {"cpu": "error", "npu": "ready"})
                cli.remove(SimpleNamespace(name="cpu"))
                cli.start()
                entries = cli.control()["environments"]
                self.assertEqual([row["name"] for row in entries], ["npu"])
                self.assertIs(manager.workers["npu"], active)
                self.assertFalse(active.stop_event.is_set())
            finally:
                active.request_stop()
                active.join(2)

    def test_remove_timeout_leaves_no_pending_deletion(self) -> None:
        env = Environment("cpu", "exampleid", 22222)
        save_config([env], self.data)
        for path in (env.key_path(self.data), env.ssh_path(self.data)):
            path.parent.mkdir(exist_ok=True)
            path.touch()
        pending, finish, completed = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        with (
            patch("cannssh.manager.Helper") as helper,
            patch.object(cli, "DATA", self.data),
            patch.object(cli, "control", partial(control, data=self.data)),
            patch("cannssh.control_server.CONTROL_REQUEST_TIMEOUT", 0.3),
            patch.object(self.server, "handle_error"),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            helper.return_value.may_have_inherited_hubs.return_value = False
            manager = Manager(self.data)

            def slow_check(action, name):
                pending.set()
                finish.wait(3)
                manager.action(action, name)
                completed.set()

            self.action.side_effect = slow_check
            deleted = pool.submit(cli.remove, SimpleNamespace(name="cpu"))
            try:
                self.assertTrue(pending.wait(2))
                with self.assertRaises(ConnectError):
                    deleted.result(2)
            finally:
                finish.set()
            self.assertTrue(completed.wait(2))
            self.assertEqual(load_config(self.data), [env])
            self.assertTrue(env.key_path(self.data).exists())
            self.assertTrue(env.ssh_path(self.data).exists())
            helper.return_value.remove.assert_not_called()

    def test_discovery_is_removed_even_when_manager_exits_with_error(self) -> None:
        runtime = self.data / "other-runtime"
        runtime.mkdir()
        with (
            self.assertRaisesRegex(RuntimeError, "manager failed"),
            serve_control(runtime, self.status, self.action),
        ):
            self.assertTrue((runtime / "control.json").exists())
            raise RuntimeError("manager failed")
        self.assertFalse((runtime / "control.json").exists())


if __name__ == "__main__":
    unittest.main()
