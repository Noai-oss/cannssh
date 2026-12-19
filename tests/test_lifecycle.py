"""Lifecycle and retry contracts, without contacting a real environment."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import Mock, patch

from cannssh import cli, config
from cannssh.config import Environment
from cannssh.control_server import control
from cannssh.errors import ConnectError, RetryableError
from cannssh.helper import Helper, helper_home
from cannssh.local_http import local_http
from cannssh.manager import EnvironmentWorker, Manager


class LifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="cannssh-lifecycle-")
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.environment = Environment("cpu", "exampleid", 22222)
        config.save_config([self.environment], self.data)
        self.helper = Mock(spec=Helper)
        self.helper.may_have_inherited_hubs.return_value = False

    def test_start_stop_and_restart_obey_thread_lifecycle(self) -> None:
        ready = threading.Event()
        cleaning = threading.Event()
        finish = threading.Event()

        def run_worker(worker: EnvironmentWorker) -> None:
            worker.update("ready", "ready")
            ready.set()
            worker.stop_event.wait(5)
            cleaning.set()
            finish.wait(5)
            worker.update("stopped", "stopped")

        with (
            patch("cannssh.manager.Helper", return_value=self.helper),
            patch.object(EnvironmentWorker, "run", run_worker),
        ):
            manager = Manager(self.data)
            try:
                with self.assertRaises(ConnectError):
                    manager.action("stop", "cpu")
                manager.start("cpu")
                self.assertTrue(ready.wait(2))
                first = manager.workers["cpu"]
                manager.start("cpu")
                self.assertIs(manager.workers["cpu"], first)
                manager.action("stop", "cpu")
                self.assertTrue(cleaning.wait(2))
                self.assertEqual(
                    manager.status()["environments"][0]["phase"], "stopping"
                )
                with self.assertRaises(ConnectError):
                    manager.start("cpu")

                finish.set()
                first.join(2)
                self.assertFalse(first.is_alive())
                manager.action("stop", "cpu")  # Repeated stop is harmless.

                ready.clear()
                manager.start("cpu")
                self.assertTrue(ready.wait(2))
                self.assertIsNot(manager.workers["cpu"], first)
                self.assertTrue(manager.workers["cpu"].is_alive())
            finally:
                finish.set()
                for worker in manager.workers.values():
                    worker.request_stop()
                    worker.join(2)

    def test_status_keeps_errors_until_a_binding_change_is_confirmed(self) -> None:
        with patch("cannssh.manager.Helper", return_value=self.helper):
            manager = Manager(self.data)
        failed = EnvironmentWorker(self.environment, self.helper, self.data)
        failed.update("error", "环境不存在")
        manager.workers["cpu"] = failed

        (self.data / "config.json").write_text("{")
        with self.assertLogs("cannssh", level="WARNING"):
            self.assertEqual(manager.status()["environments"][0]["phase"], "error")
        config.save_config([Environment("cpu", "newid", 22222)], self.data)
        self.assertEqual(manager.status()["environments"], [])

    def test_start_rejects_second_alias_for_running_environment(self) -> None:
        ready = threading.Event()

        def run_worker(worker: EnvironmentWorker) -> None:
            worker.update("ready", "ready")
            ready.set()
            worker.stop_event.wait(5)

        with (
            patch("cannssh.manager.Helper", return_value=self.helper),
            patch.object(EnvironmentWorker, "run", run_worker),
        ):
            manager = Manager(self.data)
            try:
                manager.start("cpu")
                self.assertTrue(ready.wait(2))
                (self.data / "config.json").write_text(
                    json.dumps(
                        {
                            "environments": [
                                {
                                    "name": "cpu2",
                                    "devenvId": self.environment.devenv_id,
                                    "localPort": 22223,
                                }
                            ]
                        }
                    )
                )
                with self.assertRaisesRegex(ConnectError, "已以别名 cpu 运行"):
                    manager.start("cpu2")
            finally:
                for worker in manager.workers.values():
                    worker.request_stop()
                    worker.join(2)

    def test_actionable_failure_exits_cleans_up_and_can_be_started_again(self) -> None:
        cleaned = []
        self.helper.remove.side_effect = cleaned.append
        with (
            patch("cannssh.manager.Helper", return_value=self.helper),
            patch.object(
                EnvironmentWorker, "connect", side_effect=ConnectError("PAT 被拒绝")
            ) as connect,
        ):
            manager = Manager(self.data)
            manager.start("cpu")
            worker = manager.workers["cpu"]
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(worker.state["phase"], "error")
            self.assertIn("start cpu", worker.state["message"])
            self.assertEqual(cleaned, ["exampleid"])
            connect.assert_called_once()
            manager.start("cpu")
            restarted = manager.workers["cpu"]
            restarted.join(2)
            self.assertIsNot(restarted, worker)
            self.assertEqual(connect.call_count, 2)

    def test_transient_failure_backs_off_with_cap_and_stop_cleans_up(self) -> None:
        worker = EnvironmentWorker(self.environment, self.helper, self.data)
        delays = []

        def wait(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 7:
                worker.request_stop()

        with (
            patch.object(
                worker, "connect", side_effect=RetryableError("offline")
            ) as connect,
            patch.object(worker.stop_event, "wait", side_effect=wait),
        ):
            worker.run()
        self.assertEqual(delays, [2, 4, 8, 16, 32, 60, 60])
        self.assertEqual(connect.call_count, 7)
        self.assertEqual(worker.state["phase"], "stopped")
        self.helper.remove.assert_called_once_with("exampleid")

    def test_error_cleanup_rejects_start_before_thread_exits(self) -> None:
        cleaning = threading.Event()
        finish = threading.Event()

        def remove(_: str) -> None:
            cleaning.set()
            finish.wait(5)

        self.helper.remove.side_effect = remove
        with (
            patch("cannssh.manager.Helper", return_value=self.helper),
            patch.object(
                EnvironmentWorker,
                "connect",
                side_effect=ConnectError("invalid credentials"),
            ),
        ):
            manager = Manager(self.data)
            manager.start("cpu")
            worker = manager.workers["cpu"]
            try:
                self.assertTrue(cleaning.wait(2))
                self.assertEqual(worker.state["phase"], "stopping")
                with self.assertRaises(ConnectError):
                    manager.start("cpu")
            finally:
                finish.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(worker.state["phase"], "error")

    def test_start_reports_terminal_errors_to_cli_caller(self) -> None:
        state = {"environments": [{"name": "cpu", "phase": "error"}]}
        with (
            patch("cannssh.cli.load_config", return_value=[self.environment]),
            patch("cannssh.cli.control", return_value=state),
            patch("cannssh.cli.show") as show,
            self.assertRaisesRegex(ConnectError, "启动失败"),
        ):
            cli.start("cpu")
        show.assert_called_once_with(state)

    def test_recovery_uses_ready_state_and_resets_retry_delay(self) -> None:
        worker = EnvironmentWorker(self.environment, self.helper, self.data)
        attempts = []
        delays = []

        def connect() -> None:
            attempts.append("connect")
            if len(attempts) == 1:
                raise RetryableError("offline")
            worker.update("ready", "connected")

        def wait(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 3:
                worker.request_stop()

        with (
            patch.object(worker, "connect", side_effect=connect),
            patch.object(
                worker, "check", side_effect=RetryableError("offline again")
            ) as check,
            patch.object(worker.stop_event, "wait", side_effect=wait),
        ):
            worker.run()
        self.assertEqual(attempts, ["connect", "connect"])
        check.assert_called_once()
        self.assertEqual(delays, [2, 5, 2])

    def test_stop_interrupts_backoff_and_cleans_up(self) -> None:
        worker = EnvironmentWorker(self.environment, self.helper, self.data)
        waiting = threading.Event()
        event_wait = worker.stop_event.wait

        def wait(timeout: float | None = None) -> bool:
            waiting.set()
            return event_wait(timeout)

        with (
            patch.object(
                worker, "connect", side_effect=RetryableError("offline")
            ) as connect,
            patch.object(worker.stop_event, "wait", side_effect=wait),
        ):
            worker.start()
            try:
                self.assertTrue(waiting.wait(2))
                self.assertEqual(worker.state["phase"], "retrying")
                worker.request_stop()
                worker.join(1.5)
                self.assertFalse(worker.is_alive())
                connect.assert_called_once()
            finally:
                worker.request_stop()
                worker.join(2)
        self.assertEqual(worker.state["phase"], "stopped")
        self.helper.remove.assert_called_once_with("exampleid")

    def test_stop_during_connect_prevents_another_attempt(self) -> None:
        worker = EnvironmentWorker(self.environment, self.helper, self.data)

        def connect() -> None:
            worker.request_stop()

        with patch.object(worker, "connect", side_effect=connect) as attempt:
            worker.start()
            try:
                worker.join(2)
                self.assertFalse(worker.is_alive())
                attempt.assert_called_once()
                self.assertEqual(worker.state["phase"], "stopped")
            finally:
                worker.request_stop()
                worker.join(2)

    def test_stop_before_start_skips_connection(self) -> None:
        worker = EnvironmentWorker(self.environment, self.helper, self.data)
        worker.request_stop()
        with patch.object(worker, "connect") as connect:
            worker.run()
        connect.assert_not_called()
        self.assertEqual(worker.state["phase"], "stopped")

    def test_failed_hub_deletion_keeps_worker_stopping_until_retry_confirms_cleanup(
        self,
    ) -> None:
        helper = object.__new__(Helper)
        helper.pid = None
        helper.port = 12345
        helper.home = self.data
        helper.guard = threading.Lock()
        shutdown = threading.Event()
        retrying, resume = threading.Event(), threading.Event()

        def wait_for_retry(_: float) -> None:
            retrying.set()
            resume.wait(5)

        with (
            patch("cannssh.manager.Helper", return_value=helper),
            patch.object(helper, "adopt", return_value=True),
            patch(
                "cannssh.helper.request_json",
                side_effect=[
                    {"success": False, "error": "delete failed"},
                    {"success": True},
                ],
            ) as delete,
            patch.object(shutdown, "wait", side_effect=wait_for_retry),
        ):
            manager = Manager(self.data)
            worker = EnvironmentWorker(self.environment, helper, self.data, shutdown)
            manager.workers["cpu"] = worker
            manager.action("stop", "cpu")
            worker.start()
            try:
                self.assertTrue(retrying.wait(2))
                state = manager.status()["environments"][0]
                self.assertEqual(state["phase"], "stopping")
                self.assertIn("未确认", state["message"])
                with self.assertRaises(ConnectError):
                    manager.start("cpu")
                with self.assertRaisesRegex(ConnectError, "仍在运行"):
                    manager.action("check-remove", "cpu")
                self.assertEqual(config.load_config(self.data), [self.environment])
            finally:
                resume.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(manager.status()["environments"][0]["phase"], "stopped")
            self.assertEqual(delete.call_count, 2)

    def test_hub_cleanup_accepts_absence_and_propagates_transport_failure(self) -> None:
        helper = object.__new__(Helper)
        helper.port = 12345
        helper.home = self.data
        helper.guard = threading.Lock()
        with (
            patch.object(helper, "adopt", side_effect=[True, True, False]),
            patch(
                "cannssh.helper.request_json",
                side_effect=[
                    {"success": False},
                    RetryableError("timeout"),
                ],
            ) as delete,
        ):
            helper.remove("exampleid")
            with self.assertRaisesRegex(RetryableError, "timeout"):
                helper.remove("exampleid")
            helper.remove("exampleid")
        self.assertEqual(delete.call_count, 2)

    def test_remove_does_not_dispose_hubs_even_after_successful_adoption(self) -> None:
        helper = object.__new__(Helper)
        helper.pid = helper.port = helper.process = None
        helper.guard = threading.Lock()
        helper.home = helper_home(self.data)
        lock = helper.home / ".atomgitdevenv/.hub/vscode/old.LOCK"
        lock.parent.mkdir(parents=True)
        lock.write_text(f"{os.getpid()}|32100")
        paths = [
            self.environment.key_path(self.data),
            self.environment.ssh_path(self.data),
        ]
        for path in paths:
            path.parent.mkdir(exist_ok=True)
            path.touch()
        with (
            patch("cannssh.manager.Helper", return_value=helper),
            patch.object(
                helper, "verify", side_effect=ConnectError("版本不匹配")
            ) as verify,
            patch(
                "cannssh.helper.request_json", return_value={"success": False}
            ) as delete,
        ):
            manager = Manager(self.data)
            with self.assertRaises(ConnectError):
                helper.ensure()
            with self.assertRaises(ConnectError):
                manager.action("check-remove", "cpu")
            delete.assert_not_called()
            self.assertEqual(config.load_config(self.data), [self.environment])
            self.assertTrue(all(p.is_file() for p in paths))
            verify.side_effect = None
            self.assertTrue(helper.adopt())
            with self.assertRaisesRegex(ConnectError, "旧 helper"):
                manager.action("check-remove", "cpu")
            delete.assert_not_called()
            self.assertEqual(config.load_config(self.data), [self.environment])
            self.assertTrue(all(p.is_file() for p in paths))
            manager.action("stop", "cpu")
            manager.workers["cpu"].join(2)
            self.assertEqual(manager.workers["cpu"].state["phase"], "stopped")
            manager.action("check-remove", "cpu")
            delete.assert_called_once_with(
                32100, "/delete-forward-hub?devenvId=exampleid", method="DELETE"
            )

    def test_global_stop_wakes_cleanup_and_reaps_unresponsive_owned_helper(
        self,
    ) -> None:
        helper = object.__new__(Helper)
        helper.process = Mock()
        helper.process.poll.return_value = None
        helper.process.wait.side_effect = [subprocess.TimeoutExpired("helper", 3), 0]
        failed = threading.Event()

        def reject_delete(_: str) -> None:
            failed.set()
            raise RetryableError("unavailable")

        with (
            patch("cannssh.manager.Helper", return_value=helper),
            patch.object(
                EnvironmentWorker, "connect", side_effect=ConnectError("offline")
            ),
            patch.object(helper, "remove", side_effect=reject_delete) as delete,
            patch.object(helper, "adopt", side_effect=ConnectError("unavailable")),
        ):
            manager = Manager(self.data)
            thread = threading.Thread(target=manager.run)
            thread.start()
            try:
                self.assertTrue(failed.wait(2))
                control("stop", None, self.data)
                thread.join(2)
                self.assertFalse(thread.is_alive())
                helper.process.kill.assert_called_once_with()
                self.assertEqual(helper.process.wait.call_count, 2)
                self.assertEqual(manager.workers["cpu"].state["phase"], "stopping")
            finally:
                delete.side_effect = None
                manager.stop_event.set()
                thread.join(6)

    def test_local_errors_preserve_retry_policy_without_exposing_helper_details(
        self,
    ) -> None:
        cases = [
            ({"success": False, "error": "Unable to listen on localPort"}, None, False),
            ({"success": False, "error": "invalid parameter"}, None, False),
            (
                {"success": False, "error": "signed-placeholder-must-stay-private"},
                None,
                True,
            ),
            ({"success": False, "message": "请先 start"}, "test-control-token", False),
        ]
        for result, token, retryable in cases:
            with self.subTest(result=result):
                response = Mock()
                response.read.return_value = json.dumps(result).encode()
                with patch("cannssh.local_http.build_opener") as opener:
                    opener.return_value.open.return_value.__enter__.return_value = (
                        response
                    )
                    with self.assertRaises(ConnectError) as caught:
                        local_http(1, "/test", token=token)
                self.assertEqual(
                    isinstance(caught.exception, RetryableError), retryable
                )
                self.assertNotIn(
                    "signed-placeholder-must-stay-private", str(caught.exception)
                )

    def test_interrupted_helper_response_is_retryable(self) -> None:
        with patch("cannssh.local_http.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.side_effect = IncompleteRead(b"", 12)
            with self.assertRaises(RetryableError):
                local_http(12345, "/exit", {})

    def test_config_import_does_not_load_network_or_windows_dependencies(self) -> None:
        code = """
import builtins
original = builtins.__import__
def restricted(name, *args, **kwargs):
    blocked = (
        'cannssh.cloud', 'cannssh.helper', 'cannssh.local_runtime',
        'cannssh.local_http', 'cannssh.control_server',
    ) if name.startswith('cannssh.') else ('httpx',)
    if name in blocked or name.startswith('win32'):
        raise AssertionError('Unexpected dependency: ' + name)
    return original(name, *args, **kwargs)
builtins.__import__ = restricted
from cannssh.config import parse_config
assert parse_config({'environments': []}) == []
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            check=False,
            cwd=Path(config.__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
