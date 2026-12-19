"""Loopback JSON transport for the manager and official helper."""

import json
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from .errors import ConnectError, RetryableError


def request_json(
    port: int | None,
    route: str,
    body: dict[str, Any] | None = None,
    *,
    method: str | None = None,
    token: str | None = None,
    timeout: float = 5,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(
        f"http://127.0.0.1:{port}{route}",
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method or ("POST" if body is not None else "GET"),
    )
    # Local control must never go through the user's HTTP proxy.
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as error:
        if error.code >= 500:
            raise RetryableError("本地服务暂时不可用。") from None
        raise ConnectError(f"本地接口请求被拒绝，HTTP {error.code}。") from None
    except (OSError, HTTPException):
        raise RetryableError("本地进程尚未响应。") from None
    except ValueError:
        raise ConnectError("本地接口返回的数据格式无效。") from None
    if not isinstance(result, dict):
        raise ConnectError("本地接口返回的数据格式无效。")
    return result


def local_http(
    port: int | None,
    route: str,
    body: dict[str, Any] | None = None,
    *,
    token: str | None = None,
    timeout: float = 5,
) -> dict[str, Any]:
    result = request_json(port, route, body, token=token, timeout=timeout)
    if result.get("success") is False:
        if token:
            # Only our authenticated manager returns user-facing messages.
            raise ConnectError(result.get("message", "本地控制请求失败。"))
        if result.get("error") == "Unable to listen on localPort":
            raise ConnectError("固定端口已被占用，不会自动更换端口。")
        if result.get("error") == "invalid parameter":
            raise ConnectError("helper 接口参数无效，请检查版本和配置。")
        # Helper errors may contain signed URLs. Do not expose their text.
        raise RetryableError("转发尚未就绪。")
    return result
