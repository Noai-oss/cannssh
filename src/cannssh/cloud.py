"""AtomGit's environment API, using a bounded, authenticated HTTPS client."""

import base64
import json
import re
from contextlib import AbstractContextManager
from threading import Event
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from .errors import ConnectError, RetryableError

API_BASE = "https://dev.gitcode.com/api/v1/proxy/vscode"
INSTANCES = API_BASE + "/DevContainerService/open-api-inner/v1/devenv/instances"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def _require_https(request: httpx.Request) -> None:
    if request.url.scheme != "https":
        raise ConnectError("平台 API 只允许 HTTPS 请求。")


def connect_url(raw: str) -> str:
    source = urlsplit(raw)
    if source.scheme not in ("https", "wss") or not source.netloc:
        raise ConnectError("平台连接地址无效。")
    target = urlsplit(API_BASE)
    return urlunsplit(
        ("wss", target.netloc, target.path + source.path, source.query, source.fragment)
    )


def _valid_instance(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return all(
        isinstance(item.get(key), str) and item[key] for key in ("devstage_id", "name")
    ) and all(
        type(item.get(key)) in (int, str) and item[key] != ""
        for key in ("id", "status")
    )


def _username(detail: Any) -> str:
    try:
        username = json.loads(detail["content"])["content"]["username"]
    except (KeyError, TypeError, ValueError) as error:
        raise ConnectError("平台未返回 SSH 用户名。") from error
    if not isinstance(username, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]{1,64}", username
    ):
        raise ConnectError("平台返回的 SSH 用户名无效。")
    return username


def _private_key(encoded: Any) -> str:
    try:
        key = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (ValueError, TypeError) as error:
        raise ConnectError("平台私钥编码无效。") from error
    if (
        not re.match(
            r"-----BEGIN (?:OPENSSH |RSA |EC |DSA )?PRIVATE KEY-----\r?\n", key
        )
        or len(key) > 64000
    ):
        raise ConnectError("平台未返回有效 SSH 私钥。")
    return key


def _server_url(url: Any) -> str:
    try:
        return connect_url(url["connect_url"])
    except (KeyError, TypeError, ValueError) as error:
        raise ConnectError("平台连接地址无效。") from error


class Cloud(AbstractContextManager["Cloud"]):
    def __init__(self, token: str, stop: Event | None = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.~+\-]{10,2048}", token):
            raise ConnectError("PAT 格式无效，请重新 login。")
        self.token, self.stop = token, stop
        try:
            self.client = httpx.Client(
                timeout=httpx.Timeout(20.0, connect=8.0),
                follow_redirects=False,
                event_hooks={"request": [_require_https]},
            )
        except (httpx.HTTPError, OSError, ValueError):
            raise ConnectError("无法初始化平台 HTTP 客户端。") from None

    def __exit__(self, *args: object) -> None:
        self.client.close()

    def get(self, suffix: str) -> Any:
        if self.stop and self.stop.is_set():
            raise InterruptedError()
        try:
            with self.client.stream(
                "GET", INSTANCES + suffix, headers={"access-token": self.token}
            ) as response:
                if response.status_code in (401, 403):
                    raise ConnectError("PAT 被拒绝，请检查有效期和权限并重新 login。")
                # Retry only transient statuses; the platform lists 500/503/504 as server failures:
                # https://docs.gitcode.com/docs/apis/
                if response.status_code in (408, 429, 500, 502, 503, 504):
                    raise RetryableError(
                        f"平台暂时不可用，HTTP {response.status_code}。"
                    )
                if response.status_code != 200:
                    raise ConnectError(
                        f"平台 API 请求失败，HTTP {response.status_code}。"
                    )
                raw = bytearray()
                for chunk in response.iter_bytes():
                    if self.stop and self.stop.is_set():
                        raise InterruptedError()
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise ConnectError("平台 API 响应超过 4 MiB，已停止读取。")
        except httpx.HTTPError:
            raise RetryableError("无法访问平台 API，等待网络恢复后重试。") from None
        try:
            body = json.loads(raw)
        except ValueError:
            raise ConnectError("平台返回的数据格式无效。") from None
        if not isinstance(body, dict):
            raise ConnectError("平台返回的数据格式无效。")
        if body.get("error_code") != "0000":
            code = str(body.get("error_code", "unknown"))
            code = code if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", code) else "unknown"
            raise ConnectError(f"平台 API 返回错误：{code}。")
        if "result" not in body:
            raise ConnectError("平台返回的数据格式无效。")
        return body["result"]

    def list(self) -> list[dict[str, Any]]:
        result = self.get("?devenv_type=1")
        items = result.get("content") if isinstance(result, dict) else None
        if not isinstance(items, list) or not all(map(_valid_instance, items)):
            raise ConnectError("环境列表格式无效。")
        return items

    def connection(self, devenv_id: str) -> tuple[str, str, str]:
        instance = next(
            (item for item in self.list() if item["devstage_id"] == devenv_id), None
        )
        if instance is None:
            raise ConnectError("账号中找不到该环境，请用 list 检查 ID。")
        if str(instance["status"]) != "2":
            raise ConnectError("环境未运行，请先在平台启动环境。")
        api_id = quote(str(instance["id"]), safe="")
        username = _username(self.get("/" + api_id))
        key = _private_key(self.get(f"/private-keys/{api_id}?source=vscode"))
        server = _server_url(self.get(f"/connect-urls/{api_id}?source=vscode"))
        return username, key.rstrip() + "\n", server
