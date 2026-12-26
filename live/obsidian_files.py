"""Descriptor-relative I/O for a user-selected Obsidian vault. Never follow links."""

import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import re
import stat
import struct
import sys
import unicodedata
from pathlib import Path

from live.store import LiveError, require


MAX_NOTE = 10 * 1024 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW
BAD = re.compile(r'[\x00-\x1f\x7f\\:*?"<>|#^\[\]]')
_VERA_ID_RE = re.compile(r"[a-f0-9]{30}\Z")

_LIBC = ctypes.CDLL(None, use_errno=True)
_VOL_UUID_ATTRS = struct.pack("=HHIIIII", 5, 0, 0, 0x80000000 | 0x00040000, 0, 0, 0)
if sys.platform == "darwin":
    _EXCLUSIVE_RENAME_FN = getattr(_LIBC, "renameatx_np", None)
    _EXCLUSIVE_RENAME_FLAG = 0x4  # Darwin sys/stdio.h RENAME_EXCL
    _FGETATTRLIST_FN = getattr(_LIBC, "fgetattrlist", None)
    if _FGETATTRLIST_FN is not None:
        _FGETATTRLIST_FN.argtypes = [
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint,
        ]
        _FGETATTRLIST_FN.restype = ctypes.c_int
elif sys.platform.startswith("linux"):
    _EXCLUSIVE_RENAME_FN = getattr(_LIBC, "renameat2", None)
    _EXCLUSIVE_RENAME_FLAG = 1  # Linux RENAME_NOREPLACE
    _FGETATTRLIST_FN = None
else:
    _EXCLUSIVE_RENAME_FN = None
    _EXCLUSIVE_RENAME_FLAG = 0
    _FGETATTRLIST_FN = None

if _EXCLUSIVE_RENAME_FN is not None:
    _EXCLUSIVE_RENAME_FN.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    _EXCLUSIVE_RENAME_FN.restype = ctypes.c_int


def parse_yaml_scalar(val):
    """Parse a single-line YAML scalar (double-quoted, single-quoted, or unquoted) with optional trailing # comment."""
    val = (val or "").strip()
    if not val or val.startswith("#"):
        return None
    if val[0] == '"':
        escaped = False
        end = -1
        for i in range(1, len(val)):
            ch = val[i]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                end = i
                break
        if end < 0:
            return None
        tail = val[end + 1 :].strip()
        if tail and not tail.startswith("#"):
            return None
        try:
            parsed = json.loads(val[: end + 1])
        except ValueError:
            return None
        return parsed if isinstance(parsed, str) and parsed else None
    if val[0] == "'":
        i = 1
        end = -1
        while i < len(val):
            if val[i] == "'":
                if i + 1 < len(val) and val[i + 1] == "'":
                    i += 2
                    continue
                end = i
                break
            i += 1
        if end < 0:
            return None
        tail = val[end + 1 :].strip()
        if tail and not tail.startswith("#"):
            return None
        parsed = val[1:end].replace("''", "'")
        return parsed or None
    parsed = re.split(r"\s+#", val, maxsplit=1)[0].strip()
    return parsed or None


def split_frontmatter(data, *, max_bytes=65536, max_lines=1000, allow_unclosed=False):
    """Split a leading YAML frontmatter block, tolerating UTF-8 BOM, CRLF, trailing spaces and '...'."""
    if not data:
        return None, 0
    chunk = data if max_bytes is None else data[:max_bytes]
    lines = chunk.decode("utf-8-sig", errors="replace").splitlines()
    if not lines or lines[0].rstrip(" \t") != "---":
        return None, 0
    limit = min(len(lines), max_lines)
    for idx in range(1, limit):
        if lines[idx].rstrip(" \t") in ("---", "..."):
            return lines[1:idx], idx + 1
    if allow_unclosed:
        return lines[1:limit], -1
    return None, 0


def frontmatter_lines(data):
    """Return lines inside a leading closed YAML frontmatter block, tolerating BOM and CRLF."""
    lines, _ = split_frontmatter(data, max_bytes=65536, max_lines=1000, allow_unclosed=False)
    return lines


def frontmatter_all_scalars(data, key, *, allow_unclosed=False):
    """Return all parsed top-level scalar values for `key` in YAML frontmatter."""
    lines, _ = split_frontmatter(
        data, max_bytes=65536, max_lines=1000, allow_unclosed=allow_unclosed
    )
    if lines is None:
        return []
    values = []
    for line in lines:
        if not line or line[0].isspace():
            continue
        k, sep, raw = line.partition(":")
        if sep == ":" and k == key:
            parsed = parse_yaml_scalar(raw)
            if parsed:
                values.append(parsed)
    return values


def frontmatter_scalar(data, key):
    """Parse a single unique top-level scalar from closed YAML frontmatter (fail-closed on duplicates)."""
    values = frontmatter_all_scalars(data, key, allow_unclosed=False)
    return values[0] if len(values) == 1 else None


def frontmatter_all_vera_ids(data):
    """Return all valid 30-hex vera_id values in leading frontmatter (fail-closed for negative blocks)."""
    return [
        val
        for val in frontmatter_all_scalars(data, "vera_id", allow_unclosed=True)
        if _VERA_ID_RE.fullmatch(val)
    ]


def frontmatter_vera_id(data):
    val = frontmatter_scalar(data, "vera_id")
    return val if val and _VERA_ID_RE.fullmatch(val) else None


def is_vera_generated_header(data):
    return bool(
        frontmatter_all_vera_ids(data)
        or frontmatter_all_scalars(data, "vera_series", allow_unclosed=True)
    )


def components(value):
    require(isinstance(value, str) and 0 < len(value) <= 1024, "请选择库内子目录", 400)
    parts = value.split("/")
    require(
        len(parts) <= 14
        and all(
            p
            and not p.startswith(".")
            and p == p.strip(" .")
            and not BAD.search(p)
            and len(p.encode()) <= 240
            for p in parts
        ),
        "目录或文件名无效",
        400,
    )
    return parts


def safe_label(value, cap=65):
    s = unicodedata.normalize("NFC", str(value or ""))
    s = BAD.sub("－", s).replace("/", "－").strip(" .")
    return s.encode()[:cap].decode(errors="ignore").strip(" .") or "未命名"


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


def canonical_dir_path(path):
    """Return the kernel-canonical directory path on case-insensitive filesystems without following symlinks."""
    p = Path(path)
    if sys.platform != "darwin":
        return p
    try:
        fd = os.open(p, DIR_FLAGS)
    except OSError:
        return p
    try:
        st = os.fstat(fd)
        raw = fcntl.fcntl(fd, 50, bytes(1024)).split(b"\x00", 1)[0]
        cand = Path(os.fsdecode(raw))
        cand_st = os.stat(cand, follow_symlinks=False)
        if (
            cand.is_absolute()
            and (cand_st.st_dev, cand_st.st_ino) == (st.st_dev, st.st_ino)
            and cand.resolve(strict=True) == cand
            and not cand.is_symlink()
        ):
            return cand
    except (OSError, ValueError):
        pass
    finally:
        os.close(fd)
    return p


def resolve_existing_prefix(path):
    """Resolve symlinks on the deepest existing prefix while preserving non-existent trailing segments."""
    p = Path(path).expanduser()
    missing = []
    cur = p
    while True:
        try:
            resolved = cur.resolve(strict=True)
            resolved = canonical_dir_path(resolved)
            break
        except OSError:
            parent = cur.parent
            if parent == cur:
                resolved = cur
                break
            missing.append(cur.name)
            cur = parent
    for part in reversed(missing):
        resolved = resolved / part
    return resolved


def _physical_lineage(path):
    """Return (target_dev_ino_or_None, ancestor_dev_ino_set) for existing path components."""
    p = Path(path)
    target = None
    try:
        st = os.stat(p)
        target = (st.st_dev, st.st_ino)
    except OSError:
        pass
    ancestors = set()
    cur = p
    while True:
        try:
            st = os.stat(cur)
            ancestors.add((st.st_dev, st.st_ino))
        except OSError:
            pass
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return target, ancestors


def path_is_within(child, parent):
    """Case- and inode-aware containment check: True if `child` is equal to or inside `parent`."""
    c = resolve_existing_prefix(child)
    p = resolve_existing_prefix(parent)
    if c.is_relative_to(p):
        return True
    _, c_ancestors = _physical_lineage(c)
    p_target, _ = _physical_lineage(p)
    if p_target is not None and p_target in c_ancestors:
        return True
    if p_target is None:
        fc = tuple(unicodedata.normalize("NFC", s).casefold() for s in c.parts)
        fp = tuple(unicodedata.normalize("NFC", s).casefold() for s in p.parts)
        if fc[: len(fp)] == fp:
            return True
    return False


def paths_overlap(a, b):
    """Bidirectional case- and inode-aware overlap check between two directory roots."""
    return path_is_within(a, b) or path_is_within(b, a)


def exclusive_move(fd, source, dest):
    """Atomic no-replace. No emulation with check+overwrite or copy."""
    require(
        _EXCLUSIVE_RENAME_FN is not None,
        "此文件系统环境不支持排他发布，请暂停写入",
        409,
    )
    if (
        _EXCLUSIVE_RENAME_FN(
            fd,
            os.fsencode(source),
            fd,
            os.fsencode(dest),
            _EXCLUSIVE_RENAME_FLAG,
        )
        != 0
    ):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def volume_uuid(fd):
    """Read the persistent macOS volume identifier from the open directory."""
    if sys.platform != "darwin" or _FGETATTRLIST_FN is None:
        return None
    # sys/attr.h: ATTR_BIT_MAP_COUNT, ATTR_VOL_INFO | ATTR_VOL_UUID.
    result = ctypes.create_string_buffer(20)
    if _FGETATTRLIST_FN(fd, _VOL_UUID_ATTRS, result, len(result), 0):
        return None
    size, uuid = struct.unpack("=I16s", result.raw)
    return uuid.hex() if size == len(result) and any(uuid) else None


def root_identity(fd, st):
    identity = [st.st_dev, st.st_ino]
    volume = volume_uuid(fd)
    if volume:
        identity.extend([volume, getattr(st, "st_birthtime_ns", None)])
    return identity


class VaultFS:
    def __init__(self, root, identity):
        self.root, self.identity = Path(root), list(identity)

    @staticmethod
    def identify(root):
        root = Path(root)
        require(root.is_absolute(), "库位置有变化，请重新选择", 409)
        try:
            resolved = root.resolve(strict=True)
            is_link = root.is_symlink()
        except PermissionError as exc:
            raise LiveError(
                "没有访问该目录的权限，请在系统设置中授权「真实交互」访问对应文件夹后重试。",
                403,
            ) from exc
        require(
            resolved == root and not is_link,
            "库位置有变化，请重新选择",
            409,
        )
        try:
            fd = os.open(root, DIR_FLAGS)
        except PermissionError as exc:
            raise LiveError(
                "没有访问该目录的权限，请在系统设置中授权「真实交互」访问对应文件夹后重试。",
                403,
            ) from exc
        try:
            st = os.fstat(fd)
            try:
                marker = os.open(".obsidian", DIR_FLAGS, dir_fd=fd)
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise LiveError(
                    "所选目录不是 Obsidian 笔记库根目录（未找到 .obsidian 文件夹），请选择包含 .obsidian 的库根目录。",
                    400,
                ) from exc
            except PermissionError as exc:
                raise LiveError(
                    "无法读取该笔记库的 .obsidian 配置目录，请检查目录权限后重试。",
                    403,
                ) from exc
            os.close(marker)
            require(st.st_uid == os.geteuid(), "请选择本人拥有的 Obsidian 库", 403)
            return root_identity(fd, st)
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def folder(self, relative=None, *, create=False):
        parts = components(relative) if relative is not None else []
        fd = os.open(self.root, DIR_FLAGS)
        try:
            root_stat = os.fstat(fd)
            require(
                [root_stat.st_dev, root_stat.st_ino] == self.identity[:2]
                and (len(self.identity) == 2 or root_identity(fd, root_stat) == self.identity)
                and root_stat.st_uid == os.geteuid()
                and self.root.resolve(strict=True) == self.root,
                "库位置已变化，请重新选择",
                409,
            )
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                nxt = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nxt
                st = os.fstat(fd)
                require(
                    st.st_dev == root_stat.st_dev and st.st_uid == os.geteuid(),
                    "子目录不在已授权的本机卷内",
                    409,
                )
                try:
                    nested = os.stat(".obsidian", dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    nested = None
                require(nested is None, "已到另一 Obsidian 库的边界", 409)
            yield fd
        finally:
            os.close(fd)

    def read_header(self, relative):
        """Metadata grant: recognize a front-matter opener, never fetch the whole first body paragraph."""
        parts = components(relative)
        with self.folder("/".join(parts[:-1]) or None) as directory:
            f = os.open(parts[-1], FILE_FLAGS, dir_fd=directory)
            with os.fdopen(f, "rb", buffering=0) as reader:
                st = os.fstat(f)
                require(
                    stat.S_ISREG(st.st_mode)
                    and st.st_dev == self.identity[0]
                    and st.st_nlink == 1
                    and st.st_uid == os.geteuid(),
                    "此文件不适合匹配",
                    409,
                )
                first = reader.readline(32)
                clean = first[3:] if first.startswith(b"\xef\xbb\xbf") else first
                if not clean.endswith(b"\n") or clean.rstrip(b" \t\r\n") != b"---":
                    return b""
                head = bytearray(first)
                while len(head) < 8192:
                    item = reader.readline(8192 - len(head))
                    if not item:
                        return b""
                    head.extend(item)
                    if item.rstrip(b" \t\r\n") in (b"---", b"...") and (
                        item.endswith(b"\n") or reader.read(1) == b""
                    ):
                        return bytes(head)
                return b""

    def read(self, relative, *, expected=None, limit=MAX_NOTE, prefix=False):
        parts = components(relative)
        with self.folder("/".join(parts[:-1]) or None) as fd:
            f = os.open(parts[-1], FILE_FLAGS, dir_fd=fd)
            try:
                st = os.fstat(f)
                require(
                    stat.S_ISREG(st.st_mode)
                    and st.st_dev == self.identity[0]
                    and st.st_nlink == 1
                    and st.st_uid == os.geteuid(),
                    "此文件不适合读取",
                    409,
                )
                key = [st.st_dev, st.st_ino]
                require(
                    expected is None or key == expected,
                    "库文件标识变更，请手动重连",
                    409,
                )
                require(prefix or st.st_size <= limit, "笔记过大，未读取", 409)
                with os.fdopen(f, "rb", closefd=False) as stream:
                    data = stream.read(limit if prefix else limit + 1)
                end = os.fstat(f)
                require(
                    (st.st_size, st.st_mtime_ns) == (end.st_size, end.st_mtime_ns)
                    and (prefix or len(data) <= limit),
                    "读取时笔记已改变，请重试",
                    409,
                )
                return data, key
            finally:
                os.close(f)

    def entity_identity(self, relative):
        parts = components(relative)
        with self.folder("/".join(parts[:-1]) or None) as d:
            t = os.stat(parts[-1], dir_fd=d, follow_symlinks=False)
            require(
                stat.S_ISREG(t.st_mode)
                and t.st_dev == self.identity[0]
                and t.st_uid == os.geteuid()
                and t.st_nlink == 1,
                "文件身份不可确认",
                409,
            )
            # Native APFS creation time supplements dev/inode without invalidating xattrs, edits or moves.
            born = getattr(t, "st_birthtime_ns", None)
            if born is None and hasattr(t, "st_birthtime"):
                born = round(t.st_birthtime * 1_000_000_000)
            return [t.st_dev, t.st_ino, born]

    def file_stamp(self, relative):
        parts = components(relative)
        with self.folder("/".join(parts[:-1]) or None) as fd:
            st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            require(
                stat.S_ISREG(st.st_mode)
                and st.st_dev == self.identity[0]
                and st.st_nlink == 1
                and st.st_uid == os.geteuid()
                and st.st_size <= MAX_NOTE,
                "不能索引此文件",
                409,
            )
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

    @staticmethod
    def allocate_stage(fd, name):
        require(re.fullmatch(r"\.vera-[a-f0-9]{24}\.tmp", name), "暂存标识无效", 409)
        f = os.open(
            name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=fd,
        )
        try:
            st = os.fstat(f)
            os.fsync(f)
            os.fsync(fd)
            return [st.st_dev, st.st_ino]
        finally:
            os.close(f)

    def fill_stage(self, fd, name, identity, data):
        require(len(data) <= MAX_NOTE, "单个文件超过导出上限", 409)
        f = os.open(
            name, os.O_NOFOLLOW | os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd
        )
        try:
            st = os.fstat(f)
            require(
                [st.st_dev, st.st_ino] == identity
                and stat.S_ISREG(st.st_mode)
                and st.st_nlink == 1
                and st.st_uid == os.geteuid()
                and stat.S_IMODE(st.st_mode) == 0o600,
                "已登记暂存被替换，未写入",
                409,
            )
            with os.fdopen(f, "r+b", closefd=False) as stream:
                if st.st_size:
                    require(
                        st.st_size == len(data) and stream.read(len(data) + 1) == data,
                        "暂存内容不完整或已变化，停止自动发布",
                        409,
                    )
                else:
                    stream.write(data)
                    stream.flush()
                os.fsync(f)
        finally:
            os.close(f)

    def publish(self, directory, name, data, temporary, *, verify_parent=None):
        require(
            components(name) == [name] and len(data) <= MAX_NOTE, "导出项目超限", 409
        )
        require(
            re.fullmatch(r"\.vera-[a-z0-9]+\.tmp", temporary), "暂存文件名无效", 409
        )
        f = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        identity = os.fstat(f)
        try:
            with os.fdopen(f, "wb", closefd=False) as stream:
                stream.write(data)
                stream.flush()
                os.fsync(f)
            if verify_parent is not None:
                verify_parent(directory)
            exclusive_move(directory, temporary, name)
            os.fsync(directory)
        finally:
            os.close(f)
            try:
                staged = os.stat(temporary, dir_fd=directory, follow_symlinks=False)
                if (staged.st_dev, staged.st_ino) == (identity.st_dev, identity.st_ino):
                    os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass

    def same_folder(self, rel, fd):
        with self.folder(rel) as current:
            a, b = os.fstat(fd), os.fstat(current)
            require(
                (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino),
                "目标位置已移动，请重选",
                409,
            )

    def walk_md(self, folders, *, limit=10000, authorize=None):
        """Enumerate only roots selected for the requested distinct purpose."""
        visited, seen = set(), set()
        pending = list(reversed(folders))
        while pending:
            if authorize:
                authorize()
            rel = pending.pop()
            if rel in visited:
                continue
            visited.add(rel)
            require(len(visited) <= 10000, "子目录超过本次限制，请缩小范围", 409)
            with self.folder(rel) as fd:
                with os.scandir(fd) as entries:
                    for index, ent in enumerate(entries):
                        if authorize and index and index % 128 == 0:
                            authorize()
                        if ent.name.startswith(".") or BAD.search(ent.name):
                            continue
                        if ent.is_symlink():
                            continue
                        if ent.is_dir(follow_symlinks=False):
                            pending.append(rel + "/" + ent.name)
                        elif ent.name.lower().endswith(".md") and ent.is_file(
                            follow_symlinks=False
                        ):
                            item = rel + "/" + ent.name
                            if item not in seen:
                                seen.add(item)
                                require(
                                    len(seen) <= limit,
                                    "文件超过本次限制，请缩小范围",
                                    409,
                                )
                                yield item

    def walk_md_stamps(self, folders, *, limit=10000, authorize=None):
        """Enumerate Markdown paths and verified file stamps directly from each verified dir_fd."""
        visited, seen = set(), set()
        pending = [(rel, True) for rel in reversed(folders)]
        expected_dev = self.identity[0]
        uid = os.geteuid()
        while pending:
            if authorize:
                authorize()
            rel, is_root = pending.pop()
            if rel in visited:
                continue
            visited.add(rel)
            require(len(visited) <= 10000, "子目录超过本次限制，请缩小范围", 409)
            try:
                folder_ctx = self.folder(rel)
                fd = folder_ctx.__enter__()
            except FileNotFoundError:
                if is_root:
                    raise
                continue
            try:
                depth = rel.count("/") + 1
                with os.scandir(fd) as entries:
                    for index, ent in enumerate(entries):
                        if authorize and index and index % 128 == 0:
                            authorize()
                        name = ent.name
                        if name.startswith(".") or BAD.search(name):
                            continue
                        if ent.is_symlink():
                            continue
                        if ent.is_dir(follow_symlinks=False):
                            pending.append((rel + "/" + name, False))
                        elif name.lower().endswith(".md") and ent.is_file(
                            follow_symlinks=False
                        ):
                            item = rel + "/" + name
                            if item in seen:
                                continue
                            seen.add(item)
                            require(
                                len(seen) <= limit,
                                "文件超过本次限制，请缩小范围",
                                409,
                            )
                            if (
                                depth >= 14
                                or len(item) > 1024
                                or name != name.strip(" .")
                                or len(name.encode()) > 240
                            ):
                                continue
                            try:
                                st = ent.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if not (
                                stat.S_ISREG(st.st_mode)
                                and st.st_dev == expected_dev
                                and st.st_nlink == 1
                                and st.st_uid == uid
                                and st.st_size <= MAX_NOTE
                            ):
                                continue
                            yield item, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            finally:
                folder_ctx.__exit__(None, None, None)
