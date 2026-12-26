"""Private bootstrap files shared by the desktop and command-line entry."""

import os
import re
import stat
import subprocess
import sys


class StateDirectoryError(PermissionError):
    """The workspace path does not meet Vera's local state policy."""


def require_private_state_directory(path):
    """Refuse shared state without changing existing permissions."""
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise StateDirectoryError("Vera 状态目录必须是当前账号拥有的普通目录，不能是链接。")
    writable_by_others = stat.S_IWGRP | stat.S_IWOTH
    if info.st_mode & writable_by_others:
        raise StateDirectoryError("Vera 状态目录允许其他账号写入。请选择仅当前账号可写的本地目录。")
    resolved = path.resolve(strict=True)
    for parent in resolved.parents:
        parent_info = parent.stat()
        root_sticky = parent_info.st_uid == 0 and parent_info.st_mode & stat.S_ISVTX
        if parent_info.st_uid not in (0, os.geteuid()) or (
            parent_info.st_mode & writable_by_others and not root_sticky
        ):
            raise StateDirectoryError("Vera 状态目录位于可被其他账号修改的上级目录。请选择专用本地目录。")
    if sys.platform == "darwin":
        # macOS's POSIX mode excludes ACL grants. Keep normal system deny ACLs.
        folders = [resolved, *resolved.parents]
        try:
            listing = subprocess.run(
                ["/bin/ls", "-dleq", *map(str, folders)],
                env={"LC_ALL": "C"}, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                check=False, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise StateDirectoryError("Vera 无法确认状态目录的访问权限。") from exc
        headers = 0
        for line in listing.stdout.splitlines():
            if line.startswith(b"d"):
                headers += 1
                continue
            entry = re.fullmatch(rb" +[0-9]+: .+? (allow|deny) ([a-z_,]+)", line)
            if not entry:
                raise StateDirectoryError("Vera 无法确认状态目录的访问权限。")
            if entry[1] == b"allow":
                read_permissions = {b"read", b"list", b"search", b"execute", b"readattr", b"readextattr", b"readsecurity"}
                inheritance = {b"inherited", b"file_inherit", b"directory_inherit", b"limit_inherit", b"only_inherit"}
                if set(entry[2].split(b",")) - read_permissions - inheritance:
                    raise StateDirectoryError("Vera 状态目录或上级存在额外写入授权。请选择专用本地目录。")
        if listing.returncode or headers != len(folders):
            raise StateDirectoryError("Vera 无法确认状态目录的访问权限。")


FINISHED_MEMORY_ASK_DISABLE_ENV = "VERA_DISABLE_FINISHED_MEMORY_ASK"


def validate_finished_memory_ask_env(environ=None):
    """Validate VERA_DISABLE_FINISHED_MEMORY_ASK ('0', '1', or unset).

    Returns True when finished-artifact Ask reuse is disabled ('1'), False when
    normal authorization applies ('0' or unset), and raises ValueError on any
    other explicit value so malformed configuration never silently opens egress.
    """
    source = os.environ if environ is None else environ
    raw = source.get(FINISHED_MEMORY_ASK_DISABLE_ENV)
    if raw is None or raw == "0":
        return False
    if raw == "1":
        return True
    raise ValueError(
        f"配置错误：{FINISHED_MEMORY_ASK_DISABLE_ENV} 仅接受精确值 0 或 1。"
    )


def private_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)
