"""Publish an owner's committed minutes correction without treating a stray file as official."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from live.store import require

RECORD = "wb_summary_revision_export"
PREFIX = ".zsjh-03-会议纪要-"
_STAGE = re.compile(re.escape(PREFIX) + r"([0-9a-f]{64})-[a-zA-Z0-9_-]+\.tmp")


def read_receipt(db, mid):
    row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (RECORD, mid)).fetchone()
    return json.loads(row[0]) if row else None


def stage_revision(writer, directory, content):
    """Persist a verified, hidden local draft; never create a public Markdown file here."""
    data = content.encode("utf-8")
    wanted = hashlib.sha256(data).hexdigest()
    writer.path(directory).mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=PREFIX + wanted + "-", suffix=".tmp", dir=writer.path(directory))
    stage = str(Path(name).relative_to(writer.root))
    registered = False
    try:
        with os.fdopen(fd, "w+b") as stream:
            writer._register_temporary(name, stream.fileno())
            registered = True
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            st = os.fstat(stream.fileno())
            stream.seek(0)
            require(stream.read() == data, "纪要暂存核对失败", 409)
        return {"stage": stage, "identity": [st.st_dev, st.st_ino], "hash": wanted}
    except BaseException:
        if registered:
            writer.clean_temporaries(directory, only=stage)
        else:
            Path(name).unlink(missing_ok=True)
        raise


def valid_stage(writer, directory, receipt):
    relative = Path(receipt["stage"])
    match = _STAGE.fullmatch(relative.name)
    require(str(relative.parent) == directory and match and match[1] == receipt["hash"], "纪要暂存记录无效", 409)
    staged = writer.path(str(relative))
    if not staged.is_file():
        return False
    st = staged.lstat()
    return ([st.st_dev, st.st_ino] == receipt["identity"] and
            hashlib.sha256(staged.read_bytes()).hexdigest() == receipt["hash"])


def publish_revision(writer, meeting, receipt):
    directory = meeting["directory"]
    require(valid_stage(writer, directory, receipt), "纪要暂存不可用", 409)
    staged = writer.path(receipt["stage"])
    paths = set(meeting.get("base_file_paths", []))
    version = 0
    while True:
        version += 1
        path = f"{directory}/03-会议纪要" + ("" if version == 1 else f"-v{version}") + ".md"
        # A recorded, externally modified, or pre-existing same-content file is
        # never ours. The sole exception is our own still-linked staged inode.
        if path in paths:
            continue
        target = writer.path(path)
        try:
            os.link(staged, target)
        except FileExistsError:
            if not target.is_file() or not target.samefile(staged):
                continue
        require(target.samefile(staged) and hashlib.sha256(target.read_bytes()).hexdigest() == receipt["hash"],
                "纪要文件已变化，已保留待核对", 409)
        # Persist the new directory entry before marking the local export saved.
        directory_fd = os.open(staged.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return path


def registered_stages(writer):
    # Only Vera's recorded temporary inodes, never arbitrary user-created files.
    with writer._registry_lock:
        rows = writer._conn().execute("SELECT path FROM temporary_files WHERE path LIKE ?", ("%/" + PREFIX + "%",)).fetchall()
    return [relative for (relative,) in rows if _STAGE.fullmatch(Path(relative).name)]

def discard_unused_stage(writer, relative):
    path = writer.path(relative)
    match = _STAGE.fullmatch(path.name)
    if not match:
        return
    if (path.is_file()
            and hashlib.sha256(path.read_bytes()).hexdigest() != match[1]):
        # Even an in-place edit of our original hidden draft is not ours to delete.
        with writer._registry_lock:
            writer._conn().execute("DELETE FROM temporary_files WHERE path=?", (relative,))
        return
    writer.clean_temporaries(str(Path(relative).parent), only=relative)
