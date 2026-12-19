"""Environment configuration, user paths, and generated SSH entries."""

import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import ConnectError

# 数据存储目录
DATA = Path.home() / ".cannssh"


def atomic_write(path: str | os.PathLike[str], text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Environment:
    name: str
    devenv_id: str
    port: int

    def key_path(self, data: Path) -> Path:
        return data / "keys" / self.devenv_id

    def ssh_path(self, data: Path) -> Path:
        return data / "runtime" / f"ssh-{self.name}.conf"

    def as_json(self) -> dict[str, str | int]:
        return {"name": self.name, "devenvId": self.devenv_id, "localPort": self.port}


def parse_config(raw: object) -> list[Environment]:
    if not isinstance(raw, dict) or not isinstance(raw.get("environments"), list):
        raise ConnectError("config.json 需要 environments 列表。")
    result = []
    for item in raw["environments"]:
        if not isinstance(item, dict):
            raise ConnectError("环境配置必须是对象。")
        name, env_id, port = (
            item.get("name", ""),
            item.get("devenvId", ""),
            item.get("localPort"),
        )
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z0-9_][A-Za-z0-9_-]{0,39}", name
        ):
            raise ConnectError("环境别名应为 1–40 位字母、数字、下划线或连字符。")
        if not isinstance(env_id, str) or not re.fullmatch(
            r"[A-Za-z0-9]{1,64}", env_id
        ):
            raise ConnectError("环境 ID 无效。")
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ConnectError("固定端口必须在 1024–65535 之间。")
        if any(
            e.name.lower() == name.lower()
            or e.devenv_id.lower() == env_id.lower()
            or e.port == port
            for e in result
        ):
            raise ConnectError("配置中的别名、环境 ID 和端口不能重复。")
        result.append(Environment(name, env_id, port))
    return result


def load_config(data: Path = DATA) -> list[Environment]:
    try:
        raw = json.loads((data / "config.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except ValueError as error:
        raise ConnectError("config.json 不是有效 JSON。") from error
    return parse_config(raw)


def save_config(environments: list[Environment], data: Path = DATA) -> None:
    raw = {"environments": [e.as_json() for e in environments]}
    parse_config(raw)
    atomic_write(
        data / "config.json", json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    )


def select(
    environments: list[Environment], name: str | None = None
) -> list[Environment]:
    selected = [e for e in environments if name is None or e.name == name]
    if not selected:
        raise ConnectError("未找到配置的环境，请先运行 add，或检查环境别名。")
    return selected


def remove_binding(data: Path, name: str) -> None:
    environments = load_config(data)
    (target,) = select(environments, name)
    # Keep the binding until cleanup succeeds so a retry can find both paths.
    try:
        target.ssh_path(data).unlink(missing_ok=True)
        target.key_path(data).unlink(missing_ok=True)
        save_config([e for e in environments if e != target], data)
    except OSError as error:
        raise ConnectError(
            f"未能完成删除，已保留绑定。请检查文件占用和权限后重试 cannssh remove {name}。"
        ) from error


def write_ssh(environment: Environment, username: str, data: Path) -> None:
    key = environment.key_path(data).as_posix()
    content = [
        f"Host {environment.name}",
        "  HostName 127.0.0.1",
        f"  HostKeyAlias cannssh-{environment.devenv_id}",
        f"  Port {environment.port}",
        f"  User {username}",
        f'  IdentityFile "{key}"',
        "  IdentitiesOnly yes",
        "  PreferredAuthentications publickey",
        "  StrictHostKeyChecking accept-new",
        f'  UserKnownHostsFile "{(data / "known_hosts").as_posix()}"',
        "  ServerAliveInterval 30",
        "  ServerAliveCountMax 3",
        "",
    ]
    atomic_write(environment.ssh_path(data), "\n".join(content))
