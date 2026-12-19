import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from cannssh import helper
from cannssh.errors import ConnectError


class HelperIntegrityTests(unittest.TestCase):
    def test_patch_rejects_unknown_bundle(self) -> None:
        with self.assertRaises(ConnectError):
            helper.patched_helper(b"different helper")

    def test_patch_failure_preserves_installed_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            directory = data / "helper"
            directory.mkdir()
            original = b"verified source with unexpected contents"
            files = {
                "port-forward-hub.cjs": original,
                "port-forward-hub.patched.cjs": b"previous runtime",
                "manifest.json": b"previous manifest",
            }
            for name, contents in files.items():
                (directory / name).write_bytes(contents)
            with (
                patch(
                    "cannssh.helper.HELPER_SHA256", hashlib.sha256(original).hexdigest()
                ),
                self.assertRaises(ConnectError),
            ):
                helper.install_helper(data)
            for name, contents in files.items():
                self.assertEqual((directory / name).read_bytes(), contents)

    def test_verify_rejects_unpatched_running_helper(self) -> None:
        runtime = object.__new__(helper.Helper)
        for build_id in (helper.HELPER_BUILD_ID, helper.HELPER_RUNTIME_BUILD_ID):
            with patch(
                "cannssh.helper.local_http",
                return_value={
                    "version": helper.HELPER_VERSION,
                    "buildId": build_id,
                    "protocolVersion": 2,
                },
            ):
                if build_id == helper.HELPER_BUILD_ID:
                    with self.assertRaisesRegex(ConnectError, "cannssh stop"):
                        runtime.verify(12345)
                else:
                    runtime.verify(12345)


class OfficialHelperRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.node = shutil.which("node")
        source = Path(
            os.environ.get(
                "CANNSSH_TEST_HELPER",
                Path.home() / ".cannssh/helper/port-forward-hub.cjs",
            )
        )
        if not cls.node or not source.is_file():
            raise unittest.SkipTest(
                "Requires Node.js and install-helper's cached bundle"
            )
        cls.original = source.read_bytes()
        if hashlib.sha256(cls.original).hexdigest() != helper.HELPER_SHA256:
            raise AssertionError("Regression requires the pinned official helper")

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        directory = self.data / "helper"
        directory.mkdir()
        (directory / "port-forward-hub.cjs").write_bytes(self.original)
        with redirect_stdout(StringIO()):
            helper.install_helper(self.data)

    def test_original_fails_and_patched_streams_preserve_bytes(self) -> None:
        harness = Path(__file__).with_name("helper_downstream.cjs")
        for name, succeeds in (
            ("port-forward-hub.cjs", False),
            ("port-forward-hub.patched.cjs", True),
        ):
            with self.subTest(bundle=name):
                result = subprocess.run(
                    [self.node, str(harness), str(self.data / "helper" / name)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if succeeds:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["queuedWrites"], "pass")
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("already accepted chunk", result.stderr)

    def test_runtime_integrity_and_reinstall(self) -> None:
        runtime = helper.Helper(self.data)
        self.assertEqual(runtime.script.name, "port-forward-hub.patched.cjs")
        runtime.script.write_bytes(b"corrupted runtime")
        with self.assertRaises(ConnectError):
            helper.Helper(self.data)
        with redirect_stdout(StringIO()), patch("cannssh.helper.urlopen") as download:
            helper.install_helper(self.data)
        download.assert_not_called()
        helper.Helper(self.data)

    def test_patched_bundle_starts_and_reports_its_build(self) -> None:
        runtime = helper.Helper(self.data)
        self.addCleanup(runtime.close)
        runtime.ensure()
        runtime.verify(runtime.port)
        runtime.heartbeat()
        self.assertTrue(runtime.is_running())
        pid = runtime.pid
        runtime.ensure()
        self.assertEqual(runtime.pid, pid)

    def test_adopted_helper_close_waits_for_actual_process_exit(self) -> None:
        owner = helper.Helper(self.data)
        self.addCleanup(owner.close)
        owner.ensure()
        adopted = helper.Helper(self.data)
        self.assertTrue(adopted.adopt())
        self.assertIsNone(adopted.process)
        adopted.close()
        self.assertEqual(owner.process.poll(), 0)


if __name__ == "__main__":
    unittest.main()
