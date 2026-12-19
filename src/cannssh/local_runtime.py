"""Windows credential storage, directory permissions, and process queries."""

import base64
import errno
import msvcrt
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import ntsecuritycon
import pywintypes
import win32api
import win32con
import win32crypt
import win32cryptcon
import win32event
import win32process
import win32security

from .config import atomic_write
from .errors import ConnectError


@contextmanager
def try_manager_lock(data: Path) -> Iterator[bool]:
    """Hold the manager's byte-range lock for the duration of an offline operation."""
    runtime = data / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "manager.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno != errno.EACCES:
                raise
            yield False
        else:
            yield True


def secure_directory(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with closing(
            win32security.OpenProcessToken(
                win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
            )
        ) as token:
            sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        acl = win32security.ACL()
        acl.AddAccessAllowedAceEx(
            win32security.ACL_REVISION,
            win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE,
            ntsecuritycon.FILE_ALL_ACCESS,
            sid,
        )
        win32security.SetNamedSecurityInfo(
            str(directory),
            win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION
            | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            acl,
            None,
        )
    except pywintypes.error:
        raise ConnectError(
            "无法限制用户目录权限，请检查目录所有者及访问权限。"
        ) from None


def dpapi(data: bytes, decrypt: bool = False) -> bytes:
    try:
        flags = win32cryptcon.CRYPTPROTECT_UI_FORBIDDEN
        if decrypt:
            return win32crypt.CryptUnprotectData(data, None, None, None, flags)[1]
        return win32crypt.CryptProtectData(data, None, None, None, None, flags)
    except pywintypes.error:
        raise ConnectError(
            "Windows 凭据加解密失败，请在原 Windows 用户下重新 login。"
        ) from None


def read_pat(directory: Path) -> str:
    try:
        encrypted = base64.b64decode(
            (directory / "pat.dpapi").read_text().strip(), validate=True
        )
    except (OSError, ValueError) as error:
        raise ConnectError("没有可用的 PAT，请先运行 cannssh login。") from error
    return dpapi(encrypted, decrypt=True).decode("utf-8")


def save_pat(directory: Path, token: str) -> None:
    atomic_write(
        directory / "pat.dpapi", base64.b64encode(dpapi(token.encode())).decode("ascii")
    )


def process_alive(pid: int, *, started_by: float | None = None) -> bool:
    # os.kill(pid, 0) terminates processes on Windows; query their handles instead.
    try:
        with closing(
            win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        ) as handle:
            return win32process.GetExitCodeProcess(
                handle
            ) == win32con.STILL_ACTIVE and (
                started_by is None
                or win32process.GetProcessTimes(handle)["CreationTime"].timestamp()
                <= started_by
            )
    except pywintypes.error as error:
        return error.winerror == 5  # Access denied is not proof of death.


@contextmanager
def wait_for_process_exit(pid: int) -> Iterator[None]:
    """Keep the adopted process identity until Windows signals its exit."""
    with closing(win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)) as handle:
        try:
            yield
        finally:
            win32event.WaitForSingleObject(handle, win32event.INFINITE)
