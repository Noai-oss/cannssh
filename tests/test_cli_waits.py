"""CLI waiting budgets include status request time, without real sleeps."""

import os
import subprocess
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from cannssh import cli
from cannssh.config import Environment
from cannssh.errors import ConnectError, RetryableError
from cannssh.helper import helper_home


class CliWaitTests(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.data = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.object(cli, "DATA", self.data))
        self.now = 0.0
        stack.enter_context(
            patch("cannssh.cli.time.monotonic", side_effect=lambda: self.now)
        )
        self.sleep = stack.enter_context(
            patch("cannssh.cli.time.sleep", side_effect=self.advance)
        )
        stack.enter_context(patch("cannssh.cli.START_WAIT_TIMEOUT", 2.0))
        stack.enter_context(patch("cannssh.cli.STOP_WAIT_TIMEOUT", 2.0))
        self.show = stack.enter_context(patch("cannssh.cli.show"))
        self.output = stack.enter_context(patch("builtins.print"))
        stack.enter_context(
            patch(
                "cannssh.cli.load_config",
                return_value=[Environment("cpu", "exampleid", 22222)],
            )
        )
        self.state = {
            "pid": 123,
            "environments": [{"name": "cpu", "phase": "connecting"}],
        }

    def advance(self, delay: float) -> None:
        self.now += delay

    def test_start_launches_manager_with_cli_interpreter_without_console(self) -> None:
        self.state["environments"][0]["phase"] = "ready"
        with (
            patch.object(cli, "read_pat"),
            patch.object(cli, "control", side_effect=[None, self.state]),
            patch("subprocess.Popen") as launch,
        ):
            launch.return_value.poll.return_value = None
            cli.start("cpu")

        self.assertEqual(
            launch.call_args.args[0],
            [sys.executable, "-X", "utf8", "-m", "cannssh.cli", "run", "cpu"],
        )
        self.assertTrue(
            launch.call_args.kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        )

    def test_start_counts_queries_in_budget_and_shows_last_status(self) -> None:
        def query(*_: object) -> dict[str, object]:
            self.advance(0.8)
            return self.state

        # First two calls find the running manager and submit the start action.
        pending = Mock(side_effect=query)
        responses = iter((self.state, {"success": True}))

        def control(*args: object) -> dict[str, object]:
            return next(responses, None) or pending(*args)

        with patch("cannssh.cli.control", side_effect=control):
            cli.start("cpu")
        self.assertAlmostEqual(self.now, 2.0)
        self.assertEqual(pending.call_count, 2)
        self.show.assert_called_once_with(self.state)
        self.output.assert_called_once_with(
            "启动仍在后台进行，请运行 cannssh status 查看进度。"
        )

    def test_start_ready_or_retrying_returns_without_waiting(self) -> None:
        for phase in ("ready", "retrying"):
            with self.subTest(phase=phase):
                self.state["environments"][0]["phase"] = phase
                with patch("cannssh.cli.control", return_value=self.state):
                    cli.start("cpu")
                self.assertEqual(self.now, 0)
        self.sleep.assert_not_called()

    def test_start_does_not_claim_success_when_status_remains_unavailable(self) -> None:
        # Keep the initial manager lookup/action successful, then lose status access.
        responses = iter((self.state, {"success": True}))
        with (
            patch(
                "cannssh.cli.control", side_effect=lambda *args: next(responses, None)
            ),
            self.assertRaisesRegex(ConnectError, "无法获取后台状态"),
        ):
            cli.start("cpu")
        self.assertAlmostEqual(self.now, 2.0)
        self.show.assert_not_called()

    def test_stop_counts_queries_in_budget(self) -> None:
        def control() -> dict[str, object]:
            self.advance(0.8)
            return self.state

        with (
            patch("cannssh.cli.control", side_effect=control) as query,
            self.assertRaisesRegex(ConnectError, "停止请求已收到"),
        ):
            cli.wait_for_stop(123, "cpu")
        self.assertAlmostEqual(self.now, 2.0)
        self.assertEqual(query.call_count, 2)

    def test_slow_request_may_finish_after_deadline_but_no_new_query_starts(
        self,
    ) -> None:
        def control() -> dict[str, object]:
            self.advance(3.0)
            return self.state

        with (
            patch("cannssh.cli.control", side_effect=control) as query,
            self.assertRaises(ConnectError),
        ):
            cli.wait_for_stop(123, "cpu")
        query.assert_called_once()
        self.assertEqual(self.now, 3.0)
        self.assertTrue(all(call.args[0] == 0 for call in self.sleep.call_args_list))

    def test_stop_waits_for_whole_manager_process_to_exit(self) -> None:
        with (
            patch("cannssh.cli.process_alive", side_effect=[True, False]) as alive,
            patch("cannssh.cli.control") as query,
        ):
            cli.wait_for_stop(123, None)
        self.assertEqual(alive.call_count, 2)
        self.assertAlmostEqual(self.now, cli.STOP_POLL_INTERVAL)
        query.assert_not_called()
        self.output.assert_called_once_with("转发已停止。")

    def test_stop_returns_when_selected_environment_has_finished(self) -> None:
        self.state["environments"] = [
            {"name": "cpu", "phase": "stopped"},
            {"name": "second", "phase": "ready"},
        ]
        with patch("cannssh.cli.control", return_value=self.state):
            cli.wait_for_stop(123, "cpu")
        self.sleep.assert_not_called()

    def test_stop_waits_through_a_temporary_status_failure(self) -> None:
        self.state["environments"][0]["phase"] = "stopped"
        with (
            patch.object(cli, "control", side_effect=[RetryableError(), self.state]),
            patch.object(cli, "process_alive", return_value=True),
        ):
            cli.wait_for_stop(123, "cpu")
        self.assertAlmostEqual(self.now, cli.STOP_POLL_INTERVAL)
        self.output.assert_called_once_with("转发已停止。")

    def test_manager_exit_does_not_confirm_stop_while_private_helper_lives(
        self,
    ) -> None:
        lock = helper_home(self.data) / ".atomgitdevenv/.hub/vscode/old.LOCK"
        lock.parent.mkdir(parents=True)
        lock.write_text(f"{os.getpid()}|32100")
        with (
            patch.object(cli, "control", return_value=None),
            patch.object(cli, "process_alive", return_value=False),
            self.assertRaisesRegex(ConnectError, "尚未确认完成"),
        ):
            cli.wait_for_stop(123, "cpu")
        self.output.assert_not_called()

    def test_stop_does_not_treat_unavailable_status_as_a_finished_worker(self) -> None:
        with (
            patch("cannssh.cli.control", return_value=None),
            patch("cannssh.cli.process_alive", return_value=True),
            self.assertRaisesRegex(ConnectError, "尚未确认完成"),
        ):
            cli.wait_for_stop(123, "cpu")
        self.assertAlmostEqual(self.now, 2.0)
        self.output.assert_not_called()


if __name__ == "__main__":
    unittest.main()
