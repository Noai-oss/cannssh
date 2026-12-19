"""Installation, lifecycle and SSH forwarding for the pinned official helper."""

import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import zlib
from io import BytesIO
from pathlib import Path
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from .config import atomic_write
from .errors import ConnectError, RetryableError
from .local_http import local_http, request_json
from .local_runtime import process_alive, wait_for_process_exit

HELPER_VERSION = "1.1.2"
HELPER_BUILD_ID = "he82599d82ba9c2e9"
HELPER_SHA256 = "3f776b76f555a7fd5a05af2417ce80a711669a0cd14ffd89dbe9c4f269b093a0"
HELPER_RUNTIME_BUILD_ID = HELPER_BUILD_ID + "-cannssh.1"
HELPER_RUNTIME_SHA256 = (
    "3351903d85fac202fd662f6e8612f605e5ecfb7a8b9d5865b95d11f2fbe8ffc3"
)
HELPER_URL = (
    "https://marketplace.visualstudio.com/_apis/public/gallery/publishers/"
    f"atomgit-cloudenv/vsextensions/CANNLabDevSpace/{HELPER_VERSION}/vspackage"
)


def patched_helper(source: bytes) -> bytes:
    """Apply the downstream write/drain fix to the pinned official bundle."""
    if hashlib.sha256(source).hexdigest() != HELPER_SHA256:
        raise ConnectError("官方 helper SHA-256 不匹配，未生成修复版。")
    # write(false) has accepted the chunk; only later chunks wait for drain.
    # https://nodejs.org/api/stream.html#writablewritechunk-encoding-callback
    replacements = (
        (
            b"n.write(e.data)||(i.paused=!0,i.queue.push(e.data),i.queuedBytes+=e.data.length)",
            b"n.write(e.data)||(i.paused=!0)",
        ),
        (
            b"let s=i.queue[0];if(!n.write(s))return;i.queue.shift(),i.queuedBytes-=s.length",
            b"let s=i.queue.shift();i.queuedBytes-=s.length;if(!n.write(s))return;",
        ),
        (HELPER_BUILD_ID.encode(), HELPER_RUNTIME_BUILD_ID.encode()),
    )
    for before, after in replacements:
        source = source.replace(before, after)
    if hashlib.sha256(source).hexdigest() != HELPER_RUNTIME_SHA256:
        raise ConnectError("helper 修复版 SHA-256 不匹配，安装已停止。")
    return source


def probe_ssh(port: int) -> None:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=6) as stream:
            stream.sendall(b"SSH-2.0-cannsshHealth\r\n")
            data = b""
            while len(data) < 8192:
                chunk = stream.recv(1024)
                if not chunk:
                    break
                data += chunk
                if re.search(rb"(?:^|\n)SSH-2\.0-[^\r\n]+\r?\n", data):
                    return
    except OSError:
        pass
    raise RetryableError("未收到云端 SSH 响应，正在等待恢复。")


def port_free(port: int) -> None:
    try:
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(("127.0.0.1", port))
    except OSError as error:
        raise ConnectError(f"本地端口 {port} 被占用，不会自动更换。") from error


def other_forward(devenv_id: str) -> list[int]:
    for lock in (Path.home() / ".atomgitdevenv/.hub").glob("*/*.LOCK"):
        try:
            pid, port = map(int, lock.read_text().strip().split("|"))
            if not process_alive(pid):
                continue
            if local_http(port, "/version", timeout=1.5).get("protocolVersion") != 2:
                continue
            data = local_http(
                port, f"/get-forward-hub-info?devenvId={devenv_id}", timeout=1.5
            )
            if data.get("data"):
                return [item["localPort"] for item in data["data"]]
        except (OSError, ValueError, ConnectError):
            continue
    return []


def helper_home(data: Path) -> Path:
    return data / "runtime/helper-home"


def live_helper(home: Path) -> tuple[int, int] | None:
    directory = home / ".atomgitdevenv/.hub/vscode"
    endpoint = None
    try:
        locks = list(directory.iterdir())
        for lock in locks:
            if lock.suffix != ".LOCK":
                continue
            try:
                with lock.open() as stream:
                    record = stream.read()
                    written = os.fstat(stream.fileno()).st_mtime
            except FileNotFoundError:
                continue
            pid, port = map(int, record.strip().split("|"))
            if process_alive(pid, started_by=written):
                if endpoint is not None and endpoint != (pid, port):
                    raise ConnectError(
                        "检测到多个存活的官方 helper，无法确认转发归属。"
                    )
                endpoint = pid, port
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        raise ConnectError("无法确认官方 helper 状态，请检查其锁文件。") from error
    return endpoint


def require_helper_exit(data: Path) -> None:
    if live_helper(helper_home(data)) is not None:
        raise ConnectError("官方 helper 仍在运行，尚未确认转发已停止。")


class Helper:
    def __init__(self, data: Path) -> None:
        self.home = helper_home(data)
        self.script = data / "helper/port-forward-hub.patched.cjs"
        try:
            manifest = json.loads(
                (data / "helper/manifest.json").read_text(encoding="utf-8")
            )
            valid = (
                manifest["version"] == HELPER_VERSION
                and manifest["buildId"] == HELPER_BUILD_ID
                and manifest["sha256"] == HELPER_SHA256
                and hashlib.sha256(
                    (data / "helper/port-forward-hub.cjs").read_bytes()
                ).hexdigest()
                == HELPER_SHA256
                and hashlib.sha256(self.script.read_bytes()).hexdigest()
                == HELPER_RUNTIME_SHA256
            )
        except (OSError, ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            raise ConnectError(
                "helper 文件校验失败，请重新运行 cannssh install-helper。"
            )
        self.lock_path = self.home / f".atomgitdevenv/.hub/vscode/{HELPER_VERSION}.LOCK"
        self.port: int | None = None
        self.pid: int | None = None
        self.process: subprocess.Popen[bytes] | None = None
        self.guard = threading.Lock()

    def verify(self, port: int) -> None:
        version = local_http(port, "/version")
        if (
            version.get("version"),
            version.get("buildId"),
            version.get("protocolVersion"),
        ) != (HELPER_VERSION, HELPER_RUNTIME_BUILD_ID, 2):
            raise ConnectError(
                "helper 版本不匹配，请先 cannssh stop，再 cannssh start。"
            )

    def ensure(self) -> None:
        with self.guard:
            if self.adopt():
                return
            self.lock_path.unlink(missing_ok=True)
            node = shutil.which("node")
            if not node:
                raise ConnectError("找不到 Node.js，官方 helper 仍需要它。")
            self.home.mkdir(parents=True, exist_ok=True)
            self.process = subprocess.Popen(
                [node, str(self.script), "--source", "vscode", "--enableSSL", "true"],
                env={
                    **os.environ,
                    "USERPROFILE": str(self.home),
                    "HOME": str(self.home),
                    "NODE_OPTIONS": "",
                },
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for _ in range(40):
                if self.process.poll() is not None:
                    break
                try:
                    pid, port = map(int, self.lock_path.read_text().strip().split("|"))
                    if pid == self.process.pid:
                        self.verify(port)
                        self.pid, self.port = pid, port
                        return
                except (OSError, ValueError, ConnectError):
                    pass
                time.sleep(0.25)
            self.process.kill()
            self.process.wait()
            raise RetryableError("官方 helper 启动失败。")

    def heartbeat(self) -> None:
        if self.port:
            local_http(self.port, "/heartbeat")

    def may_have_inherited_hubs(self) -> bool:
        endpoint = self.existing_endpoint()
        return endpoint is not None and not self.owns_process(endpoint[0])

    def owns_process(self, pid: int) -> bool:
        return (
            self.process is not None
            and self.process.pid == pid
            and self.process.poll() is None
        )

    def existing_endpoint(self) -> tuple[int, int] | None:
        endpoint = live_helper(self.home)
        if endpoint is None and self.is_running():
            return self.pid, self.port
        return endpoint

    def adopt(self) -> bool:
        endpoint = self.existing_endpoint()
        if endpoint is None:
            return False
        pid, port = endpoint
        self.verify(port)
        self.pid, self.port = pid, port
        return True

    def is_running(self) -> bool:
        return self.pid is not None and process_alive(self.pid)

    def create(self, devenv_id: str, url: str) -> None:
        local_http(
            self.port,
            "/create-forward-hub",
            {"devenvId": devenv_id, "serverAddr": url, "forceRecreate": True},
            timeout=20,
        )

    def forward(self, devenv_id: str, port: int) -> None:
        result = local_http(
            self.port,
            "/start-forward",
            {"devenvId": devenv_id, "localPort": port, "remotePort": 22},
        )
        if result["localPort"] != port:
            self.remove(devenv_id)
            raise ConnectError("helper 返回的端口与指定端口不同，已停止该转发。")

    def remove(self, devenv_id: str) -> None:
        with self.guard:
            if not self.adopt():
                return
            port = self.port
        result = request_json(
            port, f"/delete-forward-hub?devenvId={devenv_id}", method="DELETE"
        )
        # The pinned helper returns bare false only when the hub was absent.
        if result.get("success") is True or (
            result.get("success") is False and len(result) == 1
        ):
            return
        raise RetryableError("官方 helper 未确认转发已删除。")

    def close(self) -> None:
        try:
            if self.adopt():
                if not self.owns_process(self.pid):
                    with wait_for_process_exit(self.pid):
                        local_http(self.port, "/exit", {})
                    return
                local_http(self.port, "/exit", {})
        except ConnectError:
            if self.process is None or self.process.poll() is not None:
                raise
        if self.process:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def _download_helper() -> bytes:
    try:
        with urlopen(HELPER_URL, timeout=30) as response:
            stream = (
                gzip.GzipFile(fileobj=response)
                if response.headers.get("Content-Encoding") == "gzip"
                else response
            )
            # 多读一个字节，检测解压后的 VSIX 是否超过本地内存限制。
            limit = 64 * 1024 * 1024
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise ConnectError("官方 VSIX 超过 64 MiB，安装已停止。")
        with ZipFile(BytesIO(content)) as archive:
            metadata = archive.getinfo("extension/package.json")
            entry = archive.getinfo("extension/dist/src/helper/port-forward-hub.js")
            if metadata.file_size > 1024 * 1024 or entry.file_size > 16 * 1024 * 1024:
                raise ConnectError("VSIX 中的 helper 或元数据过大，安装已停止。")
            package = json.loads(archive.read(metadata))
            if not isinstance(package, dict) or (
                package.get("publisher"),
                package.get("name"),
                package.get("version"),
            ) != ("atomgit-cloudenv", "CANNLabDevSpace", HELPER_VERSION):
                raise ConnectError("VSIX 的发布者、扩展名称或版本不匹配。")
            helper = archive.read(entry)
        if hashlib.sha256(helper).hexdigest() != HELPER_SHA256:
            raise ConnectError("下载的 helper SHA-256 不匹配，安装已停止。")
    except (OSError, EOFError, ValueError, KeyError, BadZipFile, zlib.error) as error:
        raise ConnectError("下载或读取官方 VSIX 失败，请检查网络后重试。") from error
    return helper


def install_helper(data: Path) -> None:
    directory = data / "helper"
    script = directory / "port-forward-hub.cjs"
    helper = script.read_bytes() if script.is_file() else b""
    cached = hashlib.sha256(helper).hexdigest() == HELPER_SHA256
    if not cached:
        print(f"正在下载官方 CANNLab helper {HELPER_VERSION}……")
        helper = _download_helper()
    patched = patched_helper(helper)
    if not cached:
        atomic_write(script, helper.decode("utf-8"))
    atomic_write(directory / "port-forward-hub.patched.cjs", patched.decode("utf-8"))
    manifest = {
        "version": HELPER_VERSION,
        "buildId": HELPER_BUILD_ID,
        "sha256": HELPER_SHA256,
    }
    atomic_write(directory / "manifest.json", json.dumps(manifest, indent=2))
    print(
        f"{'已验证缓存中的' if cached else '已下载并验证'}"
        f"官方 helper {HELPER_VERSION}，"
        "已生成数据转发修复版；下次启动管理进程时生效。"
    )
