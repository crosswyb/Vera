"""Owner-only workspace discovery, local onboarding progress and explicit storage probe."""

import errno
import os
import secrets
from pathlib import Path
from typing import Literal

from flask import g, jsonify, request
from pydantic import Field, ValidationError

from live.obsidian_files import DIR_FLAGS
from live.speaker_attribution import LOCAL_CLIENTS
from live.store import require
from live.workbench_contracts import Contract


_PROGRESS = "wb_first_run_progress"
# A low-space warning, not a prediction of the length of the next recording.
_MIN_FREE_BYTES = 256 * 1024 * 1024


class Progress(Contract):
    version: int = Field(ge=1, le=1)
    step: Literal["welcome", "example", "source", "speech", "smart", "confirm"]
    mode: Literal["microphone", "system", "both", "file"]
    deferred: bool
    seen_example: bool


class StorageProbe(Contract):
    output_root: str = Field(min_length=1, max_length=4096)


def _progress(db, project):
    row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (_PROGRESS, project)).fetchone()
    if row:
        try:
            return Progress.model_validate_json(row[0])
        except ValidationError:
            # A newer wizard may have stored an incompatible shape. Never echo unknown fields.
            pass
    return Progress(version=1, step="welcome", mode="microphone", deferred=False, seen_example=False)


def _has_configuration(db, principal, settings, storage):
    current = settings.current
    if (current.revision or current.model.configured or current.search.api_key or settings.load_error
            or (settings.path and settings.path.exists()) or storage["output_root"] != storage["default_output_root"]):
        return True
    return db.execute("""SELECT 1 FROM records
        WHERE (kind IN ('wb_business_memory_settings','wb_memory_preferences','wb_feishu_settings','wb_meeting_mode') AND id=?)
           OR (kind='wb_voice_local_settings' AND id='default')
           OR (kind='wb_obsidian_grant' AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?)
        LIMIT 1""", (principal["project_id"], principal["project_id"], principal["id"])).fetchone() is not None


def _open_root(root):
    """Pin the stored canonical directory, refusing redirects even in ancestors."""
    path = Path(root)
    if not path.is_absolute() or len(path.parts) < 2 or ".." in path.parts:
        raise OSError("invalid output root")
    fd = os.open(path.anchor, DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _test_write(directory):
    name = ".vera-storage-" + secrets.token_hex(16)
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=directory)
    try:
        # Remove the name immediately so interruption cannot leave probe contents on disk.
        if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=directory, follow_symlinks=False)):
            raise OSError("probe replaced")
        os.unlink(name, dir_fd=directory)
        marker = b"Vera storage check\n"
        if os.write(fd, marker) != len(marker):
            raise OSError("short write")
        os.fsync(fd)
        os.lseek(fd, 0, os.SEEK_SET)
        if os.read(fd, len(marker)) != marker:
            raise OSError("readback failed")
    finally:
        os.close(fd)


def _storage(root, *, verify=False):
    result = {"output_root": root, "free_bytes": None, "storage_min_bytes": _MIN_FREE_BYTES,
              "storage_status": "unavailable"}
    try:
        directory = _open_root(root)
    except FileNotFoundError:
        return {**result, "storage_status": "missing"}
    except (OSError, ValueError):
        return result
    try:
        space = os.fstatvfs(directory)
        result["free_bytes"] = max(0, space.f_bavail * space.f_frsize)
        if result["free_bytes"] < _MIN_FREE_BYTES:
            result["storage_status"] = "low"
        elif verify:
            _test_write(directory)
            if os.path.samestat(os.fstat(directory), os.stat(root, follow_symlinks=False)):
                result["storage_status"] = "verified"
        else:
            result["storage_status"] = "unchecked"
    except OSError as exc:
        if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
            result["storage_status"] = "low"
    finally:
        os.close(directory)
    return result


def register_readiness(app, wb, body):
    store = wb.store
    settings = wb.provider_settings
    wizard = os.getenv("VERA_FIRST_RUN_ENABLED", "1").strip().lower() not in {"0", "false", "no"}
    checks = os.getenv("VERA_READINESS_ENABLED", "1").strip().lower() not in {"0", "false", "no"}

    def local_owner():
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner")
        return g.member["project_id"]

    @app.get("/live/v2/readiness")
    def workbench_readiness():
        project = local_owner()
        with settings.lock, store.read_transaction(fenced=True) as db:
            store._acl(db, g.member, project, {"owner"})
            storage = store._get(db, "wb_storage", "default")
            history = db.execute("""SELECT 1 FROM records WHERE kind='wb_meeting'
                                    AND json_extract(data,'$.project_id')=? LIMIT 1""", (project,)).fetchone() is not None
            configured = _has_configuration(db, g.member, settings, storage)
            progress = _progress(db, project)
            memory = wb.business_memory.index_status(db, project)
        return jsonify(wizard_enabled=wizard, checks_enabled=checks, new_workspace=not (history or configured),
                       has_history=history, has_configuration=configured, progress=progress.model_dump(),
                       memory_status=memory, **_storage(storage["output_root"]))

    @app.put("/live/v2/readiness/progress")
    def workbench_progress():
        project = local_owner()
        require(wizard)
        progress = body(Progress).model_dump()
        with store.transaction() as db:
            store._acl(db, g.member, project, {"owner"})
            store._put(db, _PROGRESS, project, progress)
        return jsonify(progress=progress)

    @app.post("/live/v2/readiness/storage")
    def workbench_storage_probe():
        project = local_owner()
        require(wizard or checks)
        expected = body(StorageProbe).output_root
        # Serialize with directory changes and recording/import registration for the entire probe.
        with store.transaction() as db:
            store._acl(db, g.member, project, {"owner"})
            root = store._get(db, "wb_storage", "default")["output_root"]
            require(root == expected, "保存目录已变化，请刷新后再试。", 409)
            busy = db.execute("""SELECT 1 FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.project_id')=?
                AND (json_extract(data,'$.audio_import.state')='processing'
                     OR EXISTS (SELECT 1 FROM json_each(records.data,'$.recordings')
                                WHERE json_extract(value,'$.state') IN ('recording','copying'))) LIMIT 1""", (project,))
            require(busy.fetchone() is None, "录音或导入期间暂不能测试写入。", 409)
            return jsonify(_storage(root, verify=True))
