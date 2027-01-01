"""Immutable Markdown versions, published atomically without replacing a file."""

import hashlib
import os
import re
import sqlite3
import stat
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from live.store import require


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_name(text, limit=60):
    text = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|\[\]`#]', "-", text).strip(" .-")
    return text[:limit] or "未命名问题"


def stamp(created):
    return datetime.fromtimestamp(created).astimezone().strftime("%Y%m%d-%H%M%S")


def _private_registry_file(path):
    """Do not redirect the temporary file registry or chmod an unrelated file."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise PermissionError("暂存文件登记库必须是当前账号拥有的独立文件")
    if stat.S_IMODE(info.st_mode) != 0o600:
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            current = os.fstat(fd)
            if not os.path.samestat(info, current) or current.st_nlink != 1:
                raise PermissionError("暂存文件登记库已变化")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    return info


class ArtifactWriter:
    def __init__(self, root, registry_path=None, *, create_root=True):
        self.root = Path(root).expanduser().resolve() if create_root else Path(root).expanduser().absolute()
        if create_root:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if registry_path is None:
            self.temporary_registry = self.path(".zsjh-temporary.sqlite3")
        else:
            registry = Path(registry_path).expanduser()
            self.temporary_registry = registry.parent.resolve() / registry.name
        self.temporary_registry.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._registry_lock = threading.Lock()
        self._registry_db = None
        # Reserve the private 0600 registry path without eagerly opening SQLite/WAL
        # until the first temporary file is registered or a non-empty registry is cleaned.
        try:
            fd = os.open(self.temporary_registry, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            _private_registry_file(self.temporary_registry)
        else:
            os.close(fd)

    def _conn(self):
        if self._registry_db is None:
            _private_registry_file(self.temporary_registry)
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    _private_registry_file(Path(str(self.temporary_registry) + suffix))
                except FileNotFoundError:
                    pass
            db = sqlite3.connect(self.temporary_registry, timeout=10, isolation_level=None, check_same_thread=False)
            try:
                db.execute("PRAGMA busy_timeout=10000")
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("CREATE TABLE IF NOT EXISTS temporary_files(path TEXT PRIMARY KEY, device INTEGER, inode INTEGER)")
            except BaseException:
                db.close()
                raise
            self._registry_db = db
        return self._registry_db

    def close(self):
        with self._registry_lock:
            db, self._registry_db = self._registry_db, None
        if db is not None:
            try:
                db.close()
            except sqlite3.Error:
                pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _register_temporary(self, path, fd):
        # Commit ownership before writing any meeting content. This separate
        # registry survives a crash that rolls back the publication transaction.
        stat = os.fstat(fd)
        with self._registry_lock:
            db = self._conn()
            db.execute("INSERT INTO temporary_files VALUES(?,?,?)", (str(Path(path).relative_to(self.root)), stat.st_dev, stat.st_ino))

    def _clean_bound_temporary(self, relative, directory_fd, durable, expected_identity):
        # Keep the receipt until the unlink is durable, without preventing a
        # different meeting from registering its own file during directory sync.
        removed = 0
        with self._registry_lock:
            row = self._conn().execute(
                "SELECT rowid,device,inode FROM temporary_files WHERE path=?", (relative,)
            ).fetchone()
            if not row or (expected_identity is not None and row[1:] != expected_identity):
                return 0
            name = Path(relative).name
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if (info is not None and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and info.st_dev == os.fstat(directory_fd).st_dev
                    and type(row[2]) is int and info.st_ino == row[2]):
                os.unlink(name, dir_fd=directory_fd)
                removed = 1
        if durable:
            os.fsync(directory_fd)
        with self._registry_lock:
            db = self._conn()
            db.execute("PRAGMA secure_delete=ON")
            db.execute("DELETE FROM temporary_files WHERE path=? AND rowid=? AND device=? AND inode=?",
                       (relative, *row))
        return removed

    def clean_temporaries(self, directory, only=None, *, durable_unlink=False, directory_fd=None,
                          expected_identity=None):
        if directory_fd is not None:
            require(only is not None and str(Path(only).parent) == directory,
                    "已核定的目录只接受确切暂存文件", 409)
            return self._clean_bound_temporary(only, directory_fd, durable_unlink, expected_identity)
        require(expected_identity is None, "核对暂存文件需要已打开的目录", 409)
        removed = 0
        with self._registry_lock:
            if self._registry_db is None:
                try:
                    if _private_registry_file(self.temporary_registry).st_size == 0:
                        return 0
                except FileNotFoundError:
                    return 0
            db = self._conn()
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = db.execute(
                    "SELECT path,device,inode FROM temporary_files" + (" WHERE path=?" if only is not None else ""),
                    (only,) if only is not None else (),
                ).fetchall()
                for relative, device, inode in rows:
                    if str(Path(relative).parent) != directory:
                        continue
                    if only is not None and relative != only:
                        continue
                    try:
                        path = self.path(relative)
                        root_info = self.root.lstat()
                        info = path.lstat()
                    except FileNotFoundError:
                        info = None
                        path = self.path(relative)
                    except Exception:
                        # A symlink or out-of-root target cannot be our temporary file;
                        # drop the stale registry entry without touching the filesystem target.
                        db.execute("DELETE FROM temporary_files WHERE path=?", (relative,))
                        continue
                    if info is not None:
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or info.st_uid != os.getuid()
                            or info.st_dev != root_info.st_dev
                            or type(inode) is not int
                            or info.st_ino != inode
                        ):
                            # Relinquish ownership without retaining expired meeting
                            # metadata or touching the user's replacement.
                            db.execute("DELETE FROM temporary_files WHERE path=?", (relative,))
                            continue
                        path.unlink()
                        removed += 1
                    if durable_unlink:
                        # Keep the registry owner until the removal survives a
                        # crash; a prior attempt could already have unlinked it.
                        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                        try:
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                    db.execute("DELETE FROM temporary_files WHERE path=?", (relative,))
                db.execute("COMMIT")
            except BaseException:
                try:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                except sqlite3.Error:
                    try:
                        db.close()
                    except sqlite3.Error:
                        pass
                    self._registry_db = None
                raise
        return removed

    def path(self, relative):
        require(self.root.is_dir() and self.root.resolve() == self.root,
                "会议保存目录不可用，请连接原磁盘或恢复原目录后重试", 409)
        candidate = self.root / relative
        # Resolve every component: existing symlinks must never escape the root.
        require(candidate.resolve().is_relative_to(self.root), "文档路径越界", 409)
        require(not candidate.is_symlink(), "文档路径不能是符号链接", 409)
        return candidate

    def meeting_dir(self, meeting):
        return f"{stamp(meeting['created_at'])}-{safe_name(meeting['title'], 40)}-{meeting['id'][-8:]}"

    def document_path(self, meeting, question):
        title = question.get("title") or question.get("original_title") or ""
        return f"{meeting['directory']}/{stamp(question['created_at'])}-{safe_name(title)}-{question['id'][-8:]}-v{question['version']}-g{question['generation']}.md"

    def write(self, relative, content, previous_hash=None):
        path = self.path(relative)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        wanted = digest(content)
        if path.exists():
            current = hashlib.sha256(path.read_bytes()).hexdigest()
            if current == wanted:
                return wanted
            require(False, "已有不同内容，保留原文件；新内容应另存版本", 409, file_conflict=True)
        fd, temporary = tempfile.mkstemp(prefix=".zsjh-", suffix=".tmp", dir=path.parent)
        registered = False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                self._register_temporary(temporary, stream.fileno())
                registered = True
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            # link() is an atomic no-clobber publication. A human-created file
            # appearing after the initial read also wins; no existing inode is replaced.
            try:
                os.link(temporary, path)
            except FileExistsError:
                require(path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == wanted,
                        "文件在保存期间发生变化，保留原文件", 409, file_conflict=True)
            return wanted
        finally:
            if registered:
                relative_temporary = str(Path(temporary).relative_to(self.root))
                self.clean_temporaries(str(Path(relative_temporary).parent), only=relative_temporary)
            elif os.path.exists(temporary):
                os.unlink(temporary)


def _format_audio_clock(ms):
    total_seconds = max(0, int(ms // 1000))
    hours, rem = divmod(total_seconds, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"


def _meeting_evidence_label(ref, segment=None, index=1):
    rev = ref.get("revision", 1)
    if isinstance(segment, dict):
        audio_ms = segment.get("audio_start_ms")
        if isinstance(audio_ms, (int, float)) and not isinstance(audio_ms, bool) and audio_ms >= 0:
            return f"会中原话 {_format_audio_clock(audio_ms)} · 修订 {rev}"
        order = segment.get("transcript_order") or segment.get("event_seq")
        if isinstance(order, int) and order > 0:
            return f"会中原话 #{order} · 修订 {rev}"
    sid = str(ref.get("segment_id") or "")
    if sid and ":" not in sid and len(sid) <= 16:
        return f"片段 {sid} · 修订 {rev}"
    return f"会中原话 #{index} · 修订 {rev}"


def render_document(meeting, question, result, segments=None):
    synthetic = "\n> 合成测试材料，来源与回答用于验证程序；不代表真实检索或事实核验。\n" if meeting["mode"] == "demo" else ""
    lines = [f"# {question['title']}", synthetic]
    if question.get("detection_context") == "memory" or question.get("answer_context") == "memory":
        lines += ["> 使用过获准的业务记忆辅助，不能作为纯公开资料转发。", ""]
    brief = result.get("brief")
    if brief:
        lines += ["## 结论摘要", "", brief["short_answer"], ""]
        if result.get("analysis"):
            lines += ["## 完整分析", ""]
            for section in result["analysis"]:
                for number, item in enumerate(section["items"], 1):
                    prefix = {"steps": f"{number}. ", "points": "- ", "paragraphs": ""}[section["layout"]]
                    refs = "、".join(str(index) for index in item["claim_indices"])
                    lines.append(prefix + " ".join(item["text"].splitlines()) + (f"（佐证 {refs}）" if refs else ""))
                    if section["layout"] == "paragraphs":
                        lines.append("")
                lines.append("")
        elif result["answer"].strip() != brief["short_answer"].strip():
            lines += ["## 完整分析", "", result["answer"], ""]
        if (brief.get("caveat") or "").strip():
            lines += ["## 适用范围", "", brief["caveat"].strip(), ""]
        if result.get("meeting_evidence"):
            lines += ["## 会中原话", ""]
            segment_map = segments if isinstance(segments, dict) else {}
            for idx, ref in enumerate(result["meeting_evidence"], 1):
                label = _meeting_evidence_label(ref, segment_map.get(ref["segment_id"]), idx)
                lines += [*(f"> {line}" for line in ref["quote"].splitlines()),
                          "", label, ""]
        lines += ["## 关键依据", ""]
        kinds = {"fact": "资料事实", "source_claim": "来源主张", "inference": "模型推断", "explanation": "参考说明"}
        for point in brief["key_points"]:
            refs = "、".join(str(index) for index in point["claim_indices"])
            lines.append(f"- 【{kinds[point['kind']]}】{point['text']}" + (f"（佐证 {refs}）" if refs else ""))
        lines += [""]
    else:
        lines += ["## 参考回答", "", result["answer"], ""]
    if original := result.get("original_evidence"):
        lines += ["## 原文核验", "", original["label"], ""]
        if locator := original.get("locator"):
            lines += [f"出处：{original['publisher']} · {original['title']} · {locator}", ""]
        if quote := original.get("quote"):
            lines += [*(f"> {line}" for line in quote.splitlines()), ""]
        if url := original.get("url"):
            lines += [f"来源：{url}", ""]
        lines += [original["message"], ""]
    lines += ["## 原文佐证", ""]
    sources = {s["id"]: s for s in result.get("sources", [])}
    for index, claim in enumerate(result.get("claims", []), 1):
        source = sources[claim["source_id"]]
        lines += [f"{index}. {claim['text']} [{source['id']}]", f"   > {claim['quote']}"]
    if not result.get("claims"):
        lines += ["未形成可关联原文的主张。"]
    lines += ["", "## 来源", ""]
    for source in sources.values():
        method = source.get("read_method", "unknown")
        if method == "perplexity_search_returned_extract":
            method = f"Perplexity 网页摘录（非整页原文；{method}）"
        lines += [f"- [{source['id']}] {source['title']}", f"  {source['url']}",
                  f"  发布/更新时间（服务报告）：{source.get('published_at') or 'unknown'}；读取状态：{source['read_status']}；正文哈希：{source.get('content_hash', 'unknown')}",
                  f"  读取方式：{method}；检索时间：{source.get('retrieved_at', 'unknown')}"]
    lines += ["", "## 限制与未确定事项", ""] + [f"- {item}" for item in result.get("uncertainty", [])]
    if result.get("evidence_status") != "model_explanation":
        lines.append("- 引用关联已经过程序校验；引用是否在语义上支持主张，仍需人工判断。")
    lines += ["", "## 记录信息", "", "会议参考材料，最终判断由参会者作出。", "",
              f"- 问题 ID：{question['id']}", f"- 问题版本：{question['version']}",
              f"- 生成时间：{datetime.now(timezone.utc).isoformat()}", f"- 证据状态：{result['evidence_status']}",
              f"- 依据发言：{', '.join(r['segment_id'] + '@' + str(r['revision']) for r in question['source_refs']) or '手动建立'}", ""]
    return "\n".join(lines)
