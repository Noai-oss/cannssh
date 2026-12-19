"""Command-line interface for unofficial CANNLab SSH access."""

import argparse
import getpass
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .cloud import Cloud
from .config import DATA, Environment, load_config, remove_binding, save_config, select
from .control_server import control
from .errors import ConnectError, RetryableError
from .helper import helper_home, install_helper, live_helper, require_helper_exit
from .local_runtime import (
    process_alive,
    read_pat,
    save_pat,
    secure_directory,
    try_manager_lock,
)
from .manager import run

BACKGROUND_START_CHECK_DELAY = 0.3
START_WAIT_TIMEOUT = 40.0
START_POLL_INTERVAL = 0.4
STOP_WAIT_TIMEOUT = 50.0
STOP_POLL_INTERVAL = 0.25


def show(status: dict[str, Any] | None) -> None:
    if status is None:
        print("连接器未运行。")
        return
    if not status["environments"]:
        print("连接器已运行，当前没有转发记录。")
        return
    for item in status["environments"]:
        print(
            f"{item['name']}  {item['phase']}  127.0.0.1:{item['localPort']}  {item['message']}"
        )
        print(f"  环境 ID：{item['devenvId']}")
        if item.get("username"):
            print(f"  用户：{item['username']}  私钥：{item['identity']}")


def poll_status() -> dict[str, Any] | None:
    try:
        return control()
    except RetryableError:
        return None


def start(name: str | None = None) -> None:
    select(load_config(), name)
    if control() is not None:
        control("start", name)
    else:
        read_pat(DATA)
        args = [sys.executable, "-X", "utf8", "-m", "cannssh.cli", "run"] + (
            [name] if name else []
        )
        runtime = DATA / "runtime"
        runtime.mkdir(exist_ok=True)
        log_path = runtime / "startup.log"
        with log_path.open("ab") as log:
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW
                | subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.CREATE_BREAKAWAY_FROM_JOB,
            )
        time.sleep(BACKGROUND_START_CHECK_DELAY)
        if process.poll() is not None:
            raise ConnectError(f"后台启动失败，请查看 {log_path}。")
    deadline = time.monotonic() + START_WAIT_TIMEOUT
    state = None
    while time.monotonic() < deadline:
        state = poll_status()
        if state:
            entries = [
                e for e in state["environments"] if name is None or e["name"] == name
            ]
            if entries and all(
                e["phase"] not in ("starting", "connecting", "stopping")
                for e in entries
            ):
                show(state)
                if any(e["phase"] == "error" for e in entries):
                    raise ConnectError(
                        "环境启动失败，请按上述错误提示处理后重新 start。"
                    )
                return
        time.sleep(min(START_POLL_INTERVAL, max(0, deadline - time.monotonic())))
    if state is None:
        raise ConnectError(
            "等待启动结果超时，无法获取后台状态；请运行 cannssh status 查看。"
        )
    show(state)
    print("启动仍在后台进行，请运行 cannssh status 查看进度。")


def wait_for_stop(pid: int, name: str | None) -> None:
    deadline = time.monotonic() + STOP_WAIT_TIMEOUT
    while time.monotonic() < deadline:
        state = poll_status() if name else None
        if state is not None and state["pid"] == pid:
            stopped = any(
                e["name"] == name and e["phase"] in ("stopped", "error")
                for e in state["environments"]
            )
        else:
            stopped = not process_alive(pid) and live_helper(helper_home(DATA)) is None
        if stopped:
            print("转发已停止。")
            return
        time.sleep(min(STOP_POLL_INTERVAL, max(0, deadline - time.monotonic())))
    raise ConnectError(
        "停止请求已收到，但尚未确认完成；请运行 cannssh status 查看进度。"
    )


def add(args: argparse.Namespace) -> None:
    with Cloud(read_pat(DATA)) as cloud:
        instances = cloud.list()
    environments = load_config(DATA)
    existing = {e.devenv_id: e for e in environments}
    if args.id in existing:
        raise ConnectError(f"该环境已配置为 {existing[args.id].name}，可直接 start。")
    if args.id:
        chosen = next(
            (item for item in instances if item["devstage_id"] == args.id), None
        )
        if chosen is None:
            raise ConnectError("平台列表中没有这个环境 ID。")
    else:
        instances = [item for item in instances if item["devstage_id"] not in existing]
        if not instances:
            print(
                "没有可添加的环境。用 cannssh list 查看平台环境，cannssh show 查看本地绑定。"
            )
            return
        for index, item in enumerate(instances, 1):
            print(
                f"{index}. {item['name']}  {item['devstage_id']}  状态={item['status']}"
            )
        try:
            index = int(input("选择环境序号："))
            if not 1 <= index <= len(instances):
                raise ValueError
        except ValueError as error:
            raise ConnectError("环境序号无效。") from error
        chosen = instances[index - 1]
    default_name = chosen["name"]
    name = args.name or input(f"本地别名 [{default_name}]：").strip() or default_name
    port = args.port
    if port is None:
        used = {e.port for e in environments}
        default_port = next(p for p in range(22222, 65536) if p not in used)
        try:
            port = int(
                input(f"固定本地端口 [{default_port}]：").strip() or default_port
            )
        except ValueError as error:
            raise ConnectError("端口必须是整数。") from error
    save_config(environments + [Environment(name, chosen["devstage_id"], port)], DATA)
    print(
        f"已保存 {name} → {chosen['devstage_id']} → 127.0.0.1:{port}。运行 cannssh start {name} 即可连接。"
    )


def show_config() -> None:
    environments = load_config()
    if not environments:
        print("尚未配置环境，请先运行 cannssh add。")
        return
    for e in environments:
        print(f"{e.name}  127.0.0.1:{e.port}")
        print(f"  环境 ID：{e.devenv_id}  私钥：{e.key_path(DATA)}")


def remove(args: argparse.Namespace) -> None:
    with try_manager_lock(DATA) as offline:
        if offline:
            require_helper_exit(DATA)
        else:
            control("check-remove", args.name)
        remove_binding(DATA, args.name)
    print(f"已删除 {args.name} 的本地配置。")
    if not offline:
        # Let the manager discard the old result before an identical re-add.
        try:
            control()
        except (ConnectError, OSError, ValueError):
            print("未能刷新后台状态，请稍后运行 cannssh status。", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="cannssh",
        description="非官方 CANNLab SSH 连接工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "首次使用：install-helper → login → add → ssh <别名>\n"
            "系统 SSH 和 IDE：在 ~/.ssh/config 顶部添加以下一行，启动转发后使用别名。\n"
            '  Include "~/.cannssh/runtime/ssh-*.conf"\n\n'
            f"用户目录：{DATA}"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="命令")
    commands.add_parser("install-helper", help="安装或校验官方 helper")
    commands.add_parser("login", help="登录或更新凭据")
    commands.add_parser("list", help="查看平台环境")
    commands.add_parser("show", help="离线查看本地绑定")
    command = commands.add_parser("add", help="绑定环境、别名和固定端口")
    command.add_argument("--id", help="平台环境 ID")
    command.add_argument("--name", help="本地别名")
    command.add_argument("--port", type=int, help="本地端口（1024–65535）")
    command = commands.add_parser("ssh", help="启动转发并登录环境")
    command.add_argument("name", nargs="?", help="本地别名，仅有一个绑定时可省略")
    for name, help_text in (
        ("start", "启动转发"),
        ("stop", "停止转发，不关闭云端环境"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("name", nargs="?", help="本地别名，省略时操作全部环境")
    commands.add_parser("status", help="查看后台转发状态")
    command = commands.add_parser("remove", help="删除已停止环境的本地绑定和私钥")
    command.add_argument("name", help="本地别名")
    commands.add_parser("run").add_argument("name", nargs="?")
    args = parser.parse_args()

    if args.command == "install-helper":
        secure_directory(DATA)
        install_helper(DATA)
    elif args.command == "login":
        secure_directory(DATA)
        token = getpass.getpass("PAT（隐藏输入）：")
        with Cloud(token) as cloud:
            cloud.list()
        save_pat(DATA, token)
        print("PAT 已验证并使用当前 Windows 用户加密保存。")
    elif args.command == "list":
        configured = {e.devenv_id: e for e in load_config()}
        with Cloud(read_pat(DATA)) as cloud:
            instances = cloud.list()
        for item in instances:
            e = configured.get(item["devstage_id"])
            print(f"远程环境：{item['name']}  平台状态={item['status']}")
            print(f"  环境 ID：{item['devstage_id']}")
            if e:
                print(f"  本地别名：{e.name}")
                print(f"  本地地址：127.0.0.1:{e.port}")
            else:
                print("  本地配置：未配置")
    elif args.command == "show":
        show_config()
    elif args.command == "add":
        add(args)
    elif args.command == "remove":
        remove(args)
    elif args.command == "status":
        show(control())
    elif args.command == "stop":
        active = control()
        if active is None:
            require_helper_exit(DATA)
            print("连接器未运行。")
            return
        control(args.command, args.name)
        wait_for_stop(active["pid"], args.name)
    elif args.command == "run":
        run(args.name)
    elif args.command == "start":
        start(args.name)
    elif args.command == "ssh":
        choices = select(load_config(), args.name)
        if len(choices) != 1:
            raise ConnectError("请指定环境别名，例如 cannssh ssh cpu。")
        e = choices[0]
        start(e.name)
        state = control()
        if not state or not any(
            item["name"] == e.name and item["phase"] == "ready"
            for item in state["environments"]
        ):
            raise ConnectError("目标环境尚未就绪，请查看 status。")
        ssh = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"
        raise SystemExit(
            subprocess.call([str(ssh), "-F", str(e.ssh_path(DATA)), e.name])
        )


def cli() -> int:
    # Console entry points cannot pass the old launcher's -X utf8 flag.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8")
    try:
        main()
    except ConnectError as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(cli())
