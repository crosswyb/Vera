"""One-shot, native-only export of an original still present after deletion failed."""
import hashlib
import os
import re
import secrets
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from live.recording_archive import same_persisted_identity
from live.store import LiveError, require


SUFFIXES = {".wav", ".m4a", ".mp3", ".aiff", ".aif", ".caf", ".flac"}
TTL = 900
MAX_CHOICES = 64
PROTECTED_MESSAGE = "另存须选择 Vera 会议和私有资料目录之外的新文件。"
UNAVAILABLE = "原始录音不可核实，未另存。"


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class Original:
    filename: str
    source: str
    frames: int
    digest: str
    recorded_identity: tuple

    @property
    def suffix(self):
        return Path(self.filename).suffix.lower()


@dataclass
class Ticket:
    owner: str
    project: str
    mid: str
    generation: int
    directory: Path
    directory_identity: tuple
    original: Original
    identity: tuple
    expires: float
    phase: str = "listed"
    target: Path | None = None
    parent_identity: tuple | None = None
    transfer_digest: str = ""


class DeletedOriginals:
    def __init__(self, workbench):
        self.wb = workbench
        self.lock = threading.Lock()
        self.tickets = {}

    def _meeting(self, db, principal, mid):
        meeting = self.wb._meeting_for_deletion(db, principal, mid)
        require(meeting["state"] == "delete_failed", "仅可核对尚未清理完成的原始录音。", 409)
        return meeting

    @staticmethod
    def _originals(meeting):
        root = meeting["directory"]
        imported = meeting.get("audio_import", {})
        digest = imported.get("audio_digest") or ""
        source = imported.get("original_path") or ""
        imported_path = Path(source)
        import_id = imported.get("import_id") or ""
        if (imported.get("original_state") == "saved" and re.fullmatch(r"[a-f0-9]{64}", digest)
                and re.fullmatch(r"[A-Za-z0-9_-]{1,120}", import_id)
                and imported_path.parent == Path(root)
                and imported_path.name == f"01-原始音频-{import_id}{imported_path.suffix}"
                and imported_path.suffix.lower() in SUFFIXES):
            yield Original(imported_path.name, "file", 0, digest, ())
        for track in meeting.get("recordings", []):
            epoch = track.get("epoch") or ""
            kind = track.get("source")
            frames = track.get("frames_received")
            identity = track.get("closed_identity")
            if (kind not in {"system", "microphone"} or track.get("state") != "saved"
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", epoch)
                    or not isinstance(identity, list) or len(identity) != 4
                    or not isinstance(frames, int) or isinstance(frames, bool) or frames <= 0):
                continue
            basename = f"01-原始音频-{kind}-{epoch}.caf"
            # A raw CAF kept only until background archive cleanup is not an
            # original configured to remain after its playable file was replaced.
            if track.get("raw_path") and not track.get("keep_original_caf"):
                continue
            if track.get("raw_path", track.get("path")) == f"{root}/{basename}":
                yield Original(basename, kind, frames, "", tuple(identity))

    @staticmethod
    def _open(directory, original):
        # Resolve and lock directory identity separately from the child file.
        # Neither a symlink nor a non-regular file can be an original.
        parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parent_id = _identity(os.fstat(parent))[:2]
            fd = os.open(original.filename, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            info = os.fstat(fd)
            file_id = _identity(info)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_size > 0
                and info.st_uid == os.getuid()
                and info.st_dev == parent_id[0],
                UNAVAILABLE,
                409,
            )
            require(
                not original.recorded_identity or same_persisted_identity(original.recorded_identity, file_id),
                UNAVAILABLE,
                409,
            )
            return os.fdopen(fd, "rb"), parent_id, file_id
        except BaseException:
            os.close(fd)
            raise

    def list(self, principal, mid):
        tickets = []
        with self.wb.store.read_transaction() as db:
            meeting = self._meeting(db, principal, mid)
            directory = self.wb._deletion_directory(db, meeting)
            if directory is None:
                return []
            seen = set()
            for original in self._originals(meeting):
                if original.filename in seen:
                    continue
                seen.add(original.filename)
                try:
                    stream, parent_id, file_id = self._open(directory, original)
                    stream.close()
                except (OSError, LiveError):
                    continue
                tickets.append(Ticket(principal["id"], meeting["project_id"], mid, meeting["generation"],
                                      directory, parent_id, original, file_id, time.monotonic() + TTL))
                if len(tickets) >= MAX_CHOICES:
                    break
        with self.lock:
            now = time.monotonic()
            self.tickets = {key: ticket for key, ticket in self.tickets.items() if ticket.expires > now
                            and not (ticket.owner == principal["id"] and ticket.mid == mid and ticket.phase == "listed")}
            require(len(self.tickets) + len(tickets) <= MAX_CHOICES * 2, "另存请求过多，请稍后重试。", 409)
            entries = []
            for ticket in tickets:
                key = secrets.token_hex(32)
                self.tickets[key] = ticket
                entries.append({"ticket": key, "source": ticket.original.source, "extension": ticket.original.suffix[1:],
                                "frames": ticket.original.frames, "bytes": ticket.identity[2]})
            return entries

    def _ticket(self, principal, mid, key, phase):
        ticket = self.tickets.get(key)
        require(ticket is not None and ticket.expires > time.monotonic() and ticket.phase == phase
                and ticket.owner == principal["id"] and ticket.project == principal["project_id"]
                and ticket.mid == mid, "此另存请求已失效，请重新选择录音。", 409)
        return ticket

    def _current_file(self, db, principal, ticket):
        meeting = self._meeting(db, principal, ticket.mid)
        require(meeting["generation"] == ticket.generation
                and self.wb._deletion_directory(db, meeting) == ticket.directory
                and ticket.original in self._originals(meeting), UNAVAILABLE, 409)
        try:
            stream, dir_id, file_id = self._open(ticket.directory, ticket.original)
        except OSError:
            raise LiveError(UNAVAILABLE, 409) from None
        if dir_id != ticket.directory_identity or file_id != ticket.identity:
            stream.close()
            raise LiveError(UNAVAILABLE, 409)
        return stream

    def _destination(self, db, target, suffix):
        require(target.is_absolute() and ".." not in target.parts and target.suffix.lower() == suffix
                and not any(ord(c) < 32 or ord(c) == 127 for c in str(target)), PROTECTED_MESSAGE, 409)
        try:
            parent = target.parent
            require(parent.resolve(strict=True) == parent and not os.path.lexists(target), PROTECTED_MESSAGE, 409)
            ancestors = {tuple(_identity(p.stat())[:2]) for p in (parent, *parent.parents)}
            roots = [self.wb.store.path.parent]
            settings = self.wb.store._get(db, "wb_storage", "default")
            roots.extend(Path(settings[key]) for key in ("output_root", "default_output_root") if settings.get(key))
            roots.extend(Path(row[0]) for row in db.execute(
                """SELECT DISTINCT json_extract(data,'$.output_root') FROM records
                    WHERE kind='wb_meeting' AND json_type(data,'$.output_root')='text'"""))
            for root in roots:
                require(not target.is_relative_to(root), PROTECTED_MESSAGE, 409)
                try:
                    match = tuple(_identity(root.stat())[:2]) in ancestors
                except FileNotFoundError:
                    continue
                require(not match, PROTECTED_MESSAGE, 409)
            return _identity(parent.stat())[:2]
        except OSError:
            raise LiveError(PROTECTED_MESSAGE, 409) from None

    def open_for_transfer(self, principal, mid, key, destination):
        with self.lock:
            ticket = self._ticket(principal, mid, key, "listed")
        target = Path(destination)
        with self.wb.store.read_transaction() as db:
            parent = self._destination(db, target, ticket.original.suffix)
            stream = self._current_file(db, principal, ticket)
            try:
                with self.lock:
                    self._ticket(principal, mid, key, "listed")
                    ticket.phase, ticket.target, ticket.parent_identity = "streaming", target, parent
            except BaseException:
                stream.close()
                raise

        def chunks():
            completed = False
            try:
                remaining = ticket.identity[2]
                digest = hashlib.sha256()
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        return
                    remaining -= len(block)
                    digest.update(block)
                    if not remaining:
                        received_hash = digest.hexdigest()
                        if (_identity(os.fstat(stream.fileno())) != ticket.identity
                                or ticket.original.digest and received_hash != ticket.original.digest):
                            return
                        with self.lock:
                            self._ticket(principal, mid, key, "streaming")
                            ticket.phase = "ready"
                            ticket.transfer_digest = received_hash
                            completed = True
                    yield block
            finally:
                stream.close()
                if not completed:
                    with self.lock:
                        self.tickets.pop(key, None)

        return chunks(), stream.close, ticket.identity[2]

    def authorize_publication(self, principal, mid, key, sha256):
        # This short write transaction only linearizes the permission to
        # publish. It excludes a concurrent deletion fence, not the copy or UI.
        with self.wb.store.transaction() as db:
            with self.lock:
                ticket = self._ticket(principal, mid, key, "ready")
                require(secrets.compare_digest(ticket.transfer_digest, sha256), UNAVAILABLE, 409)
            with self._current_file(db, principal, ticket):
                require(self._destination(db, ticket.target, ticket.original.suffix) == ticket.parent_identity,
                        PROTECTED_MESSAGE, 409)
                with self.lock:
                    self._ticket(principal, mid, key, "ready")
                    del self.tickets[key]
