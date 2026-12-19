"""Local configuration listing and removal without platform access."""

import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cannssh import cli
from cannssh.config import Environment, load_config, save_config, write_ssh
from cannssh.errors import ConnectError
from cannssh.helper import helper_home
from cannssh.local_runtime import try_manager_lock


class CliConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        patch("cannssh.cli.DATA", self.data).start()
        self.addCleanup(patch.stopall)
        self.output = patch("builtins.print").start()
        self.cpu = Environment("cpu", "exampleid", 22222)
        self.gpu = Environment("gpu", "secondid", 22223)

    def test_removed_reconnect_command_is_rejected_before_control_access(self) -> None:
        with (
            patch("sys.argv", ["cannssh", "reconnect", "cpu"]),
            patch("cannssh.cli.control") as control,
            redirect_stderr(StringIO()),
            self.assertRaises(SystemExit) as caught,
        ):
            cli.main()
        self.assertEqual(caught.exception.code, 2)
        control.assert_not_called()

    def test_help_lists_manual_install_but_hides_manager_entry(self) -> None:
        output = StringIO()
        with (
            patch("sys.argv", ["cannssh", "--help"]),
            redirect_stdout(output),
            self.assertRaises(SystemExit) as caught,
        ):
            cli.main()
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("install-helper", output.getvalue())
        self.assertNotRegex(output.getvalue(), r"\brun\b")

    def test_show_lists_local_environments_without_platform(self) -> None:
        with (
            patch("cannssh.cli.load_config", return_value=[self.cpu]),
            patch("cannssh.cli.control") as control,
        ):
            cli.show_config()
        control.assert_not_called()
        self.assertEqual(self.output.call_args_list[0].args[0], "cpu  127.0.0.1:22222")
        self.assertIn("exampleid", self.output.call_args_list[1].args[0])

    def test_show_explains_an_empty_configuration(self) -> None:
        with patch("cannssh.cli.load_config", return_value=[]):
            cli.show_config()
        self.output.assert_called_once_with("尚未配置环境，请先运行 cannssh add。")

    def test_remove_drops_only_the_selected_environment(self) -> None:
        ssh, key = self.cpu.ssh_path(self.data), self.cpu.key_path(self.data)
        ssh.parent.mkdir(parents=True)
        ssh.write_text("Host cpu")
        key.parent.mkdir(parents=True)
        key.write_text("private")
        save_config([self.cpu, self.gpu], self.data)
        cli.remove(SimpleNamespace(name="cpu"))
        self.assertEqual(load_config(self.data), [self.gpu])
        self.assertFalse(ssh.exists())
        self.assertFalse(key.exists())
        self.output.assert_called_once_with("已删除 cpu 的本地配置。")

    def test_remove_can_be_retried_after_releasing_a_locked_file(self) -> None:
        ssh = self.cpu.ssh_path(self.data)
        key = self.cpu.key_path(self.data)
        key.parent.mkdir()
        for busy in (ssh, key, self.data / "config.json"):
            with self.subTest(busy=busy.name):
                save_config([self.cpu, self.gpu], self.data)
                write_ssh(self.cpu, "developer", self.data)
                key.touch()
                with (
                    busy.open("rb"),
                    self.assertRaisesRegex(ConnectError, "remove cpu"),
                ):
                    cli.remove(SimpleNamespace(name="cpu"))
                self.assertEqual(load_config(self.data), [self.cpu, self.gpu])
                cli.remove(SimpleNamespace(name="cpu"))
                self.assertEqual(load_config(self.data), [self.gpu])
                self.assertFalse(ssh.exists())
                self.assertFalse(key.exists())

    def test_replace_deleted_environment_reuses_alias_and_port(self) -> None:
        save_config([self.cpu, self.gpu], self.data)
        write_ssh(self.cpu, "developer", self.data)
        self.cpu.key_path(self.data).parent.mkdir()
        self.cpu.key_path(self.data).touch()
        known_hosts = self.data / "known_hosts"
        known_hosts.write_text("previous trust record")
        with patch.object(cli, "Cloud") as cloud, patch.object(cli, "read_pat") as read:
            cli.remove(SimpleNamespace(name="cpu"))
            cloud.assert_not_called()
            read.assert_not_called()
            cloud.return_value.__enter__.return_value.list.return_value = [
                {"name": "cpu", "devstage_id": "newid"}
            ]
            with patch("builtins.input", return_value=""):
                cli.add(SimpleNamespace(id="newid", name=None, port=None))

        replacement = Environment("cpu", "newid", 22222)
        self.assertEqual(load_config(self.data), [self.gpu, replacement])
        self.assertFalse(self.cpu.key_path(self.data).exists())
        self.assertFalse(replacement.ssh_path(self.data).exists())
        write_ssh(replacement, "developer", self.data)
        entry = replacement.ssh_path(self.data).read_text(encoding="utf-8")
        self.assertIn("HostKeyAlias cannssh-newid", entry)
        self.assertNotIn(self.cpu.devenv_id, entry)
        self.assertEqual(known_hosts.read_text(), "previous trust record")

    def test_offline_orphan_blocks_removal_without_an_installed_bundle(self) -> None:
        save_config([self.cpu], self.data)
        paths = [self.cpu.key_path(self.data), self.cpu.ssh_path(self.data)]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        lock = helper_home(self.data) / ".atomgitdevenv/.hub/vscode/previous.LOCK"
        lock.parent.mkdir(parents=True)
        lock.write_text(f"{os.getpid()}|32100")
        with self.assertRaisesRegex(ConnectError, "helper 仍在运行"):
            cli.remove(SimpleNamespace(name="cpu"))
        self.assertEqual(load_config(self.data), [self.cpu])
        self.assertTrue(all(p.exists() for p in paths))

    def test_stale_helper_lock_predating_unrelated_pid_allows_offline_removal(
        self,
    ) -> None:
        save_config([self.cpu], self.data)
        lock = helper_home(self.data) / ".atomgitdevenv/.hub/vscode/previous.LOCK"
        lock.parent.mkdir(parents=True)
        lock.write_text(f"{os.getpid()}|32100")
        yesterday = time.time() - 86400
        os.utime(lock, (yesterday, yesterday))
        cli.remove(SimpleNamespace(name="cpu"))
        self.assertEqual(load_config(self.data), [])

    def test_add_then_remove_preserves_other_bindings(self) -> None:
        save_config([self.cpu], self.data)
        with patch.object(cli, "Cloud") as cloud, patch.object(cli, "read_pat"):
            cloud.return_value.__enter__.return_value.list.return_value = [
                {"name": "gpu", "devstage_id": self.gpu.devenv_id}
            ]
            cli.add(
                SimpleNamespace(id=self.gpu.devenv_id, name="gpu", port=self.gpu.port)
            )
        self.assertEqual(load_config(self.data), [self.cpu, self.gpu])
        cli.remove(SimpleNamespace(name="cpu"))
        self.assertEqual(load_config(self.data), [self.gpu])

    def test_add_unknown_id_with_no_available_instances(self) -> None:
        with patch.object(cli, "Cloud") as cloud, patch.object(cli, "read_pat"):
            cloud.return_value.__enter__.return_value.list.return_value = []
            with self.assertRaisesRegex(ConnectError, "平台列表中没有"):
                cli.add(SimpleNamespace(id="removed"))
        self.assertEqual(load_config(self.data), [])

    def test_offline_remove_holds_manager_lock_through_file_deletion(self) -> None:
        save_config([self.cpu], self.data)
        unlink = Path.unlink
        checked = []

        def check_then_unlink(path, **kwargs):
            if path == self.cpu.key_path(self.data):
                with try_manager_lock(self.data) as acquired:
                    self.assertFalse(acquired)
                    checked.append(path)
            unlink(path, **kwargs)

        with patch.object(Path, "unlink", check_then_unlink):
            cli.remove(SimpleNamespace(name="cpu"))
        self.assertEqual(load_config(self.data), [])
        self.assertEqual(checked, [self.cpu.key_path(self.data)])

    def test_remove_rejects_an_unknown_name(self) -> None:
        save_config([self.cpu], self.data)
        with self.assertRaisesRegex(ConnectError, "未找到"):
            cli.remove(SimpleNamespace(name="gpu"))
        self.assertEqual(load_config(self.data), [self.cpu])


if __name__ == "__main__":
    unittest.main()
