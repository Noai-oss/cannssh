"""Background manager and per-environment connection lifecycle."""

import logging
import os
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal, TypedDict

from .cloud import Cloud
from .config import (
    DATA,
    Environment,
    atomic_write,
    load_config,
    select,
    write_ssh,
)
from .control_server import serve_control
from .errors import ConnectError, RetryableError
from .helper import Helper, other_forward, port_free, probe_ssh
from .local_runtime import read_pat, secure_directory, try_manager_lock

LOG = logging.getLogger("cannssh")
SSH_PROBE_INTERVAL = 60
RECOVERY_PROBE_INTERVAL = 15
# Allow the helper's ping timeout and three WebSocket reconnect attempts to finish.
HELPER_RECOVERY_GRACE = 90
CLEANUP_RETRY_INTERVAL = 5


Phase = Literal[
    "starting",
    "connecting",
    "ready",
    "recovering",
    "retrying",
    "stopping",
    "error",
    "stopped",
]


class WorkerState(TypedDict):
    phase: Phase
    message: str
    username: str | None


class EnvironmentWorker(threading.Thread):
    def __init__(
        self,
        environment: Environment,
        helper: Helper,
        data: Path,
        shutdown: threading.Event | None = None,
    ) -> None:
        super().__init__(name=environment.name, daemon=True)
        self.environment, self.helper, self.data = environment, helper, data
        self.stop_event = threading.Event()
        self.shutdown = shutdown if shutdown is not None else threading.Event()
        self.state: WorkerState = {
            "phase": "starting",
            "message": "等待连接",
            "username": None,
        }
        self.next_probe: float = 0
        self.unhealthy_since: float | None = None

    def update(
        self, phase: Phase, message: str, *, username: str | None = None
    ) -> None:
        self.state = {
            "phase": phase,
            "message": message,
            "username": username if username is not None else self.state["username"],
        }
        LOG.info("%s %s %s", self.environment.name, phase, message)

    def check_other(self) -> None:
        ports = other_forward(self.environment.devenv_id)
        if ports:
            self.helper.remove(self.environment.devenv_id)
            raise RetryableError(
                f"旧转发仍使用该环境（端口 {ports}）；请断开旧连接，本工具会等待。"
            )

    def connect(self) -> None:
        e = self.environment
        self.update("connecting", "正在获取连接信息")
        self.check_other()
        self.helper.ensure()
        self.helper.remove(e.devenv_id)
        port_free(e.port)
        with Cloud(read_pat(self.data), self.stop_event) as cloud:
            username, key, url = cloud.connection(e.devenv_id)
        if self.stop_event.is_set():
            return
        atomic_write(e.key_path(self.data), key)
        self.helper.create(e.devenv_id, url)
        self.helper.forward(e.devenv_id, e.port)
        probe_ssh(e.port)
        write_ssh(e, username, self.data)
        self.next_probe = time.monotonic() + SSH_PROBE_INTERVAL
        self.unhealthy_since = None
        self.update("ready", "SSH 转发可用", username=username)

    def check(self) -> None:
        if not self.helper.is_running():
            raise RetryableError("官方 helper 已退出，正在重新启动。")
        now = time.monotonic()
        if now < self.next_probe:
            return
        # Both start-forward and get-forward-hub-info can dispose a reconnecting hub.
        # Probe SSH without calling either helper endpoint during normal supervision.
        try:
            probe_ssh(self.environment.port)
        except RetryableError:
            now = time.monotonic()
            if self.unhealthy_since is None:
                self.unhealthy_since = now
                self.update("recovering", "SSH 暂时不可用，等待 helper 自行恢复")
            elif now - self.unhealthy_since >= HELPER_RECOVERY_GRACE:
                raise RetryableError("SSH 持续不可用，准备刷新连接信息。") from None
            self.next_probe = now + RECOVERY_PROBE_INTERVAL
        else:
            self.next_probe = time.monotonic() + SSH_PROBE_INTERVAL
            if self.unhealthy_since is not None:
                self.unhealthy_since = None
                self.update("ready", "SSH 探测已恢复；若客户端已断开，请重新连接")

    def request_stop(self) -> None:
        self.stop_event.set()

    def reported_state(self) -> WorkerState:
        state = self.state
        if (
            state["phase"] != "stopping"
            and self.is_alive()
            and self.stop_event.is_set()
        ):
            return {
                **state,
                "phase": "stopping",
                "message": "正在停止，等待当前操作结束",
            }
        return state

    def cleanup(self) -> bool:
        self.update("stopping", "正在清理转发")
        while not self.shutdown.is_set():
            try:
                self.helper.remove(self.environment.devenv_id)
                return True
            except ConnectError:
                self.update("stopping", "尚未确认转发已清理，正在重试")
                self.shutdown.wait(CLEANUP_RETRY_INTERVAL)
        # On whole-manager shutdown the shared helper is closed after all workers join.
        return False

    def run(self) -> None:
        failures = 0
        failure: str | None = None
        try:
            while not self.stop_event.is_set():
                try:
                    if self.state["phase"] in ("ready", "recovering"):
                        self.check()
                    else:
                        self.connect()
                    failures, delay = 0, 5
                except RetryableError as error:
                    if self.stop_event.is_set():
                        break
                    delay = min(60, 2 ** min(failures + 1, 6))
                    failures += 1
                    self.update("retrying", f"{error} {delay} 秒后重试。")
                except ConnectError as error:
                    failure = f"{error} 处理后请运行 start {self.environment.name}。"
                    break
                except InterruptedError:
                    if not self.stop_event.is_set():
                        failure = "操作被中断，请重新 start。"
                    break
                except OSError:
                    failure = "本地操作失败，请检查文件权限后重新 start。"
                    break
                self.stop_event.wait(delay)
        except Exception as error:  # noqa: BLE001 -- Stop the worker with a sanitized error status.
            # Do not expose exception details that may contain credentials or signed URLs.
            failure = f"程序错误：{type(error).__name__}；请查看实现。"
        finally:
            if self.cleanup():
                if self.stop_event.is_set():
                    self.update("stopped", "转发已停止")
                elif failure is not None:
                    self.update("error", failure)


class Manager:
    def __init__(self, data: Path = DATA) -> None:
        self.data = data
        self.runtime = data / "runtime"
        self.helper = Helper(data)
        self.workers: dict[str, EnvironmentWorker] = {}
        self.stop_event = threading.Event()

    def start(self, name: str | None = None) -> None:
        for environment in select(load_config(self.data), name):
            old = self.workers.get(environment.name)
            if old and old.is_alive():
                if old.stop_event.is_set() or old.state["phase"] in (
                    "stopping",
                    "error",
                    "stopped",
                ):
                    raise ConnectError("该环境仍在停止，请稍后再 start。")
                continue
            duplicate = next(
                (
                    worker
                    for worker in self.workers.values()
                    if worker.is_alive()
                    and worker.environment.devenv_id == environment.devenv_id
                ),
                None,
            )
            if duplicate is not None:
                raise ConnectError(
                    f"该环境已以别名 {duplicate.environment.name} 运行，"
                    f"请先 stop {duplicate.environment.name}。"
                )
            self._launch_worker(environment)

    def _launch_worker(
        self, environment: Environment, *, stopping: bool = False
    ) -> None:
        worker = EnvironmentWorker(environment, self.helper, self.data, self.stop_event)
        if stopping:
            worker.request_stop()
        self.workers[environment.name] = worker
        worker.start()

    def _discard_removed_workers(self) -> None:
        finished = [w for w in self.workers.values() if not w.is_alive()]
        if not finished:
            return
        try:
            configured = set(load_config(self.data))
        except (OSError, ConnectError):
            # A broken config must not prevent inspecting or stopping the manager.
            LOG.warning("无法读取环境配置，保留现有转发状态。")
            return
        for worker in finished:
            if worker.environment not in configured:
                del self.workers[worker.environment.name]

    def status(self) -> dict[str, Any]:
        self._discard_removed_workers()
        return {
            "pid": os.getpid(),
            "environments": [
                {
                    **worker.environment.as_json(),
                    **worker.reported_state(),
                    "identity": str(worker.environment.key_path(self.data)),
                }
                for worker in self.workers.values()
            ],
        }

    def action(self, action: str, name: str | None) -> None:
        if action == "start":
            self.start(name)
            return
        if action == "check-remove":
            (environment,) = select(load_config(self.data), name)
            self.confirm_stopped(environment)
            return
        if name is not None:
            worker = self.workers.get(name)
            if (
                worker is None or not worker.is_alive()
            ) and self.helper.may_have_inherited_hubs():
                (environment,) = select(load_config(self.data), name)
                self._launch_worker(environment, stopping=True)
                return
            if worker is None:
                raise ConnectError("该环境当前未启动。")
            worker.request_stop()
            return
        for worker in self.workers.values():
            worker.request_stop()
        self.stop_event.set()

    def confirm_stopped(self, environment: Environment) -> None:
        cleaned = False
        for worker in self.workers.values():
            same_id = worker.environment.devenv_id == environment.devenv_id
            if worker.is_alive() and (
                worker.environment.name.lower() == environment.name.lower()
                or worker.environment.devenv_id.lower() == environment.devenv_id.lower()
            ):
                raise ConnectError(
                    f"{environment.name} 仍在运行，请先运行 cannssh stop {worker.environment.name}。"
                )
            if same_id and worker.state["phase"] in ("stopped", "error"):
                cleaned = True
        if not cleaned and self.helper.may_have_inherited_hubs():
            raise ConnectError(
                f"无法确认旧 helper 中的转发已停止，请先运行 cannssh stop {environment.name}。"
            )

    def heartbeat(self) -> None:
        while not self.stop_event.wait(5):
            try:
                self.helper.heartbeat()
            except ConnectError:
                pass  # Each environment reports failures and reconnects itself.

    def run(self, name: str | None = None) -> None:
        with try_manager_lock(self.data) as acquired:
            if not acquired:
                raise ConnectError("连接器已经运行。")
            with serve_control(self.runtime, self.status, self.action) as server:
                heartbeat = threading.Thread(target=self.heartbeat, daemon=True)
                heartbeat.start()
                try:
                    self.start(name)
                    while not self.stop_event.is_set():
                        server.handle_request()
                finally:
                    self.stop_event.set()
                    for worker in self.workers.values():
                        worker.request_stop()
                    for worker in self.workers.values():
                        worker.join()
                    heartbeat.join()
                    self.helper.close()


def run(name: str | None = None, data: Path = DATA) -> None:
    secure_directory(data)
    secure_directory(data / "keys")
    runtime = data / "runtime"
    runtime.mkdir(exist_ok=True)
    handler = RotatingFileHandler(
        runtime / "events.log", maxBytes=1024 * 1024, backupCount=1, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    Manager(data).run(name)
