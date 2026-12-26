"""Copy an explicitly enabled, sealed meeting track as a separate immutable file.

No audio conversion, no whole-file RAM buffer, no arbitrary path argument or model calls.
"""

import hashlib
import json
import os
import secrets
import stat
import threading
from pathlib import Path
from live.obsidian_files import FILE_FLAGS, VaultFS, exclusive_move, safe_label
from live.obsidian_render import opaque
from live.obsidian_vault import ART, scoped, tags, timestamp
from live.recording_archive import audio_file_identity
from live.store import require


class AudioOutput:
    def __init__(self, service):
        self.s = service
        self.lock = threading.RLock()

    def tracks(self, p, mid):
        with self.s.store.read_transaction(fenced=True) as db:
            m = self.s.wb._meeting(db, p, mid)
            self.s.owner(db, p)
        return [
            r["id"]
            for r in m.get("recordings", [])
            if isinstance(r.get("id"), str)
            and r.get("source") in ("system", "microphone", "file")
        ]

    def snapshot(self, p, mid, vid, tid, auto):
        with self.s.store.read_transaction(fenced=True) as db:
            m, v = self.s._scope(db, p, mid, vid, "audio", auto)
        r = next((r for r in m.get("recordings", []) if r.get("id") == tid), None)
        require(
            r and r.get("state") == "saved", "该轨没有已封存的完整录音，未导出", 409
        )
        root = Path(m["output_root"])
        expected = audio_file_identity(m, r, root)
        require(
            expected
            and (
                r.get("archive_identity")
                or r.get("identity")
                or r.get("closed_identity")
                or (r.get("verified_track_archive") or {})
                .get("representation", {})
                .get("identity")
            ),
            "此轨没有可核对的封存身份，未导出",
            409,
        )
        path = root / r["path"]
        require(
            path.resolve(strict=True) == path
            and path.suffix.lower() in {".wav", ".m4a", ".caf", ".flac", ".mp3"}
            and r.get("duration_ms", 0) > 0
            and expected[2] <= 4 * 1024**3,
            "此轨路径、格式、时长或大小未通过封存检查",
            409,
        )
        return m, v, r, path, expected

    def write(self, p, mid, vid, tid, mode, auto, expected_seal=None, *, expected_epoch=None):
        m, v, track, path, ident = self.snapshot(p, mid, vid, tid, auto)
        require(expected_epoch is None or expected_epoch==v["epoch"],"音轨自动许可已改变",409)
        scope = (v["epoch"], path, ident)

        def check():
            _, now, _, curr, token = self.snapshot(p, mid, vid, tid, auto)
            require(
                scope == (now["epoch"], curr, token),
                "录音或写出授权已改变，已停止复制",
                409,
            )

        src = os.open(path, FILE_FLAGS)
        try:
            st = os.fstat(src)
            require(
                [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns] == ident
                and st.st_uid == os.geteuid()
                and stat.S_ISREG(st.st_mode)
                and st.st_nlink == 1,
                "原录音身份无法确认",
                409,
            )
            header = os.read(src, 16)
            valid = (
                path.suffix.lower() == ".wav"
                and header[:4] in {b"RIFF", b"RF64"}
                and header[8:12] == b"WAVE"
                or path.suffix.lower() == ".m4a"
                and header[4:8] == b"ftyp"
                or path.suffix.lower() == ".caf"
                and header.startswith(b"caff")
                or path.suffix.lower() == ".flac"
                and header.startswith(b"fLaC")
                or path.suffix.lower() == ".mp3"
                and (header.startswith(b"ID3") or header[:1] == b"\xff")
            )
            require(valid, "封存格式与文件内容不相符，未复制该轨", 409)

            def stream(reader, write=None):
                os.lseek(reader, 0, os.SEEK_SET)
                h = hashlib.sha256()
                count = 0
                while chunk := os.read(reader, 1024**2):
                    if count % (8 * 1024**2) == 0:
                        check()
                    count += len(chunk)
                    require(count <= ident[2], "录音长度已改变", 409)
                    h.update(chunk)
                    if write is not None:
                        write.write(chunk)
                check()
                require(count == ident[2], "录音不完整，未发布", 409)
                return h.hexdigest()

            digest = stream(src)
            series = opaque(vid, mid, "audio", tid)
            with self.s.store.read_transaction(fenced=True) as db:
                rows = sorted(
                    (x for x in scoped(db, ART, p, vid) if x["series"] == series),
                    key=lambda r: r["rev"],
                )
            last = rows[-1] if rows else None
            label = {
                "system": "系统音轨",
                "microphone": "麦克风音轨",
                "file": "导入音轨",
            }[track["source"]]
            folder = v["folders"].get("audio", v["folder"])
            ext = path.suffix.lower()
            same_target = bool(
                last
                and last["hash"] == digest
                and last.get("path")
                == f"{folder}/{safe_label(m['title'])} {label} {series[:9]} r{last['rev']}{ext}"
            )
            rev = (
                last["rev"]
                if same_target
                else last["rev"] + 1
                if last
                else 1
            )
            name = f"{safe_label(m['title'])} {label} {series[:9]} r{rev}{ext}"
            rel = folder + "/" + name
            seal = opaque(
                vid, v["epoch"], series, rev, rel, digest, ident, track["duration_ms"]
            )
            require(
                expected_seal is None or seal == expected_seal,
                "录音或目标已变化，请重新预览",
                409,
            )
            result = {
                "_seal": seal,
                "kind": "audio",
                "path": rel,
                "id": opaque(series, rev),
                "rev": rev,
                "bytes": ident[2],
                "duration_ms": track["duration_ms"],
                "track": label,
                "sha256": digest,
            }
            fs = VaultFS(v["root"], v["identity"])
            if last and last["state"] == "written" and last["rev"] == rev:
                with fs.folder(folder) as d:
                    dest = os.open(name, FILE_FLAGS, dir_fd=d)
                    try:
                        fin = os.fstat(dest)
                        require(
                            [fin.st_dev, fin.st_ino] == last["file_id"]
                            and stat.S_ISREG(fin.st_mode)
                            and fin.st_nlink == 1,
                            "已导出音轨文件变化，不自动覆盖",
                            409,
                        )
                        require(
                            stream(dest) == digest,
                            "已导出音轨内容变化，不自动覆盖",
                            409,
                        )
                    finally:
                        os.close(dest)
                return {**result, "state": "unchanged"}
            if mode == "preview":
                return {
                    **result,
                    "state": "preview",
                    "content": f"{label} · {ident[2]} 字节 · {track['duration_ms']} 毫秒；按封存字节复制，不转码。",
                }
            with self.lock, fs.folder(folder, create=True) as d:
                fs.same_folder(folder, d)
                with self.s.store.transaction() as db:
                    self.s._scope(db, p, mid, vid, "audio", auto)
                    found = db.execute(
                        "SELECT data FROM records WHERE kind=? AND id=?",
                        (ART, result["id"]),
                    ).fetchone()
                    r = json.loads(found[0]) if found else None
                    if r:
                        require(
                            r["hash"] == digest
                            and r["path"] == rel
                            and r["epoch"] == v["epoch"],
                            "上一复制未核实，不覆盖",
                            409,
                        )
                    else:
                        stage = ".vera-" + secrets.token_hex(12) + ".tmp"
                        stageid = fs.allocate_stage(d, stage)
                        r = {
                            **tags(p),
                            "id": result["id"],
                            "kind": "audio",
                            "meeting_id": mid,
                            "vault_id": vid,
                            "series": series,
                            "epoch": v["epoch"],
                            "rev": rev,
                            "source_revision": int(digest[:13], 16),
                            "path": rel,
                            "state": "intent",
                            "phase": "allocated",
                            "stage": stage,
                            "stage_id": stageid,
                            "hash": digest,
                            "clock": timestamp(),
                            "anchors": {},
                            "sources": {},
                            "line_hashes": [],
                        }
                        self.s.store._put(db, ART, r["id"], r)
                if r["state"] != "written":
                    try:
                        dest = os.open(name, FILE_FLAGS, dir_fd=d)
                    except FileNotFoundError:
                        dest = None
                    if dest is None:
                        tmp = os.open(
                            r["stage"],
                            os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                            dir_fd=d,
                        )
                        with os.fdopen(tmp, "r+b") as target:
                            t = os.fstat(tmp)
                            require(
                                [t.st_dev, t.st_ino] == r["stage_id"]
                                and stat.S_ISREG(t.st_mode)
                                and t.st_uid == os.geteuid()
                                and t.st_nlink == 1
                                and stat.S_IMODE(t.st_mode) == 0o600,
                                "暂存音轨身份已变化",
                                409,
                            )
                            if t.st_size:  # A partial staging file is never truncated or blindly trusted.
                                require(
                                    t.st_size == ident[2] and stream(tmp) == digest,
                                    "暂存不完整，停止并保留人工核对",
                                    409,
                                )
                            else:
                                require(
                                    stream(src, target) == digest,
                                    "读取时原音频发生变化",
                                    409,
                                )
                                target.flush()
                                os.fsync(tmp)
                                require(stream(tmp) == digest, "暂存音轨校验不符", 409)
                        check()
                        with self.s.store.transaction() as db:
                            _, fresh = self.s._scope(db, p, mid, vid, "audio", auto)
                            require(fresh["epoch"] == v["epoch"], "授权已改变", 409)
                            fs.same_folder(folder, d)
                            stage_stat = os.stat(
                                r["stage"], dir_fd=d, follow_symlinks=False
                            )
                            require(
                                [stage_stat.st_dev, stage_stat.st_ino] == r["stage_id"],
                                "暂存音轨变更",
                                409,
                            )
                            exclusive_move(d, r["stage"], name)
                            os.fsync(d)
                        dest = os.open(name, FILE_FLAGS, dir_fd=d)
                    try:
                        t = os.fstat(dest)
                        require(
                            [t.st_dev, t.st_ino] == r["stage_id"]
                            and stat.S_ISREG(t.st_mode)
                            and t.st_nlink == 1
                            and t.st_uid == os.geteuid(),
                            "同名文件非本次已核对音轨，不读取或覆盖",
                            409,
                        )
                        require(stream(dest) == digest, "输出音轨与封存内容不同", 409)
                    finally:
                        os.close(dest)
                    with self.s.store.transaction() as db:
                        _, fresh = self.s._scope(db, p, mid, vid, "audio", auto)
                        require(fresh["epoch"] == v["epoch"], "授权已改变", 409)
                        r.update(
                            state="written", phase="verified", file_id=r["stage_id"]
                        )
                        self.s.store._put(db, ART, r["id"], r)
            return {**result, "state": "written", "local_only": True}
        finally:
            os.close(src)
