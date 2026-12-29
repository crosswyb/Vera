"""Descriptor-relative I/O for a user-selected Obsidian vault. Never follow links."""

import contextlib
import ctypes
import errno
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
    parsed = re.split(r"\s+#", val, maxsplit=1)[0].strip() if "#" in val else val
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


def _birthtime_ns(st):
    born = getattr(st, "st_birthtime_ns", None)
    if born is None and hasattr(st, "st_birthtime"):
        born = round(st.st_birthtime * 1_000_000_000)
    return born


def _entity_identity_from_stat(st):
    # Native APFS creation time supplements dev/inode without invalidating xattrs, edits or moves.
    return [st.st_dev, st.st_ino, _birthtime_ns(st)]


def _read_fd_upto(fd, max_bytes):
    chunks = []
    remaining = max_bytes
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    if not chunks:
        return b""
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _read_header_from_fd(fd):
    """Read closed YAML frontmatter up to 8192 bytes without byte-by-byte read(1) syscalls.

    Peeks only 32 bytes first so non-frontmatter notes never fetch the first body paragraph.
    """
    first_chunk = _read_fd_upto(fd, 32)
    if not first_chunk:
        return b""
    nl = first_chunk.find(b"\n")
    if nl < 0:
        return b""
    first = first_chunk[: nl + 1]
    clean = first[3:] if first.startswith(b"\xef\xbb\xbf") else first
    if clean.rstrip(b" \t\r\n") != b"---":
        return b""
    # 8193 bytes = 8192 limit + 1-byte EOF lookahead so a closing delimiter at byte 8192
    # without trailing newline is accepted only at exact EOF (never on truncated lines).
    buf = first_chunk
    pos = nl + 1
    hit_eof = len(first_chunk) < 32
    while True:
        buf_len = len(buf)
        limit = 8192 if buf_len > 8192 else buf_len
        while pos < limit:
            nxt = buf.find(b"\n", pos, limit)
            if nxt >= 0:
                end = nxt + 1
                if buf[pos:end].rstrip(b" \t\r\n") in (b"---", b"..."):
                    return buf[:end]
                pos = end
            else:
                if hit_eof:
                    if (
                        buf[pos:limit].rstrip(b" \t\r\n") in (b"---", b"...")
                        and limit == buf_len
                    ):
                        return buf[:limit]
                    return b""
                break
        if buf_len >= 8193 or hit_eof:
            return b""
        chunk = os.read(fd, 8193 - buf_len)
        if not chunk:
            hit_eof = True
        else:
            buf = buf + chunk


_MD_SUFFIXES = (".md", ".MD", ".Md", ".mD")
_S_IFMT = stat.S_IFMT
_S_IFREG = stat.S_IFREG
_S_IFDIR = stat.S_IFDIR
_HAS_BIRTHTIME_NS = hasattr(os.stat_result, "st_birthtime_ns")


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

    def _uses_native_folder(self):
        return type(self).folder is VaultFS.folder and "folder" not in self.__dict__

    def _open_verified_root(self):
        try:
            fd = os.open(self.root, DIR_FLAGS)
        except OSError as exc:
            # A moved, removed or replaced vault has the same meaning on the
            # scan path as on the watch path. Preserve transient I/O failures.
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            raise LiveError("库位置已变化，请重新选择", 409) from exc
        try:
            root_stat = os.fstat(fd)
            require(
                [root_stat.st_dev, root_stat.st_ino] == self.identity[:2]
                and (
                    len(self.identity) == 2
                    or root_identity(fd, root_stat) == self.identity
                )
                and root_stat.st_uid == os.geteuid()
                and self.root.resolve(strict=True) == self.root,
                "库位置已变化，请重新选择",
                409,
            )
            return fd, root_stat
        except BaseException:
            os.close(fd)
            raise

    def _verify_root_unchanged(self, root_stat):
        try:
            cur = os.stat(self.root, follow_symlinks=False)
            resolved = self.root.resolve(strict=True)
        except OSError as exc:
            raise LiveError("库位置已变化，请重新选择", 409) from exc
        require(
            stat.S_ISDIR(cur.st_mode)
            and (cur.st_dev, cur.st_ino) == (root_stat.st_dev, root_stat.st_ino)
            and cur.st_uid == os.geteuid()
            and resolved == self.root,
            "库位置已变化，请重新选择",
            409,
        )

    def _verify_root_fast(self, expected_dev_ino):
        try:
            cur = os.stat(self.root, follow_symlinks=False)
            resolved = self.root.resolve(strict=True)
        except OSError as exc:
            raise LiveError("库位置已变化，请重新选择", 409) from exc
        require(
            stat.S_ISDIR(cur.st_mode)
            and (cur.st_dev, cur.st_ino) == expected_dev_ino
            and [cur.st_dev, cur.st_ino] == self.identity[:2]
            and cur.st_uid == os.geteuid()
            and resolved == self.root,
            "库位置已变化，请重新选择",
            409,
        )

    @staticmethod
    def _open_child_dir(parent_fd, root_dev, uid, part, *, create=False):
        if create:
            try:
                os.mkdir(part, 0o700, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except FileExistsError:
                pass
        nxt = os.open(part, DIR_FLAGS, dir_fd=parent_fd)
        try:
            st = os.fstat(nxt)
            require(
                st.st_dev == root_dev and st.st_uid == uid,
                "子目录不在已授权的本机卷内",
                409,
            )
            try:
                nested = os.stat(".obsidian", dir_fd=nxt, follow_symlinks=False)
            except FileNotFoundError:
                nested = None
            require(nested is None, "已到另一 Obsidian 库的边界", 409)
            return nxt
        except BaseException:
            os.close(nxt)
            raise

    @classmethod
    def _open_subdir_from(
        cls, root_fd, root_dev, uid, relative, *, create=False, ancestor_stamps=None
    ):
        parts = components(relative) if relative is not None else []
        if not parts:
            return os.dup(root_fd)
        fd = None
        try:
            cur = root_fd
            for i, part in enumerate(parts):
                # A parent can move without a vnode event on the selected
                # descendant. Watch the verified ancestors too, without
                # enumerating any of their unrelated children.
                if ancestor_stamps is not None and i:
                    parent = "/".join(parts[:i])
                    if parent not in ancestor_stamps:
                        st = os.fstat(cur)
                        ancestor_stamps[parent] = (
                            st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns
                        )
                nxt = cls._open_child_dir(cur, root_dev, uid, part, create=create)
                if fd is not None:
                    os.close(fd)
                fd = nxt
                cur = fd
            return fd
        except BaseException:
            if fd is not None:
                os.close(fd)
            raise

    @contextlib.contextmanager
    def folder(self, relative=None, *, create=False):
        parts = components(relative) if relative is not None else []
        fd, root_stat = self._open_verified_root()
        uid = os.geteuid()
        try:
            for part in parts:
                nxt = self._open_child_dir(fd, root_stat.st_dev, uid, part, create=create)
                os.close(fd)
                fd = nxt
            yield fd
        finally:
            os.close(fd)

    def read_header(self, relative):
        """Metadata grant: recognize a front-matter opener, never fetch the whole first body paragraph."""
        parts = components(relative)
        with self.folder("/".join(parts[:-1]) or None) as directory:
            f = os.open(parts[-1], FILE_FLAGS, dir_fd=directory)
            try:
                st = os.fstat(f)
                require(
                    stat.S_ISREG(st.st_mode)
                    and st.st_dev == self.identity[0]
                    and st.st_nlink == 1
                    and st.st_uid == os.geteuid(),
                    "此文件不适合匹配",
                    409,
                )
                return _read_header_from_fd(f)
            finally:
                os.close(f)

    def read_header_and_identity(self, relative):
        """Read bounded frontmatter header and physical identity from one O_NOFOLLOW fd."""
        parts = components(relative)
        with self.folder("/".join(parts[:-1]) or None) as directory:
            f = os.open(parts[-1], FILE_FLAGS, dir_fd=directory)
            try:
                st = os.fstat(f)
                require(
                    stat.S_ISREG(st.st_mode)
                    and st.st_dev == self.identity[0]
                    and st.st_nlink == 1
                    and st.st_uid == os.geteuid(),
                    "此文件不适合匹配",
                    409,
                )
                raw = _read_header_from_fd(f)
                return raw, _entity_identity_from_stat(st)
            finally:
                os.close(f)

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
            return _entity_identity_from_stat(t)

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

    @staticmethod
    def discard_unmoved_stage(fd, name, identity, data, destination):
        """Release only our exact unpublished temporary file after a busy rename."""
        require(re.fullmatch(r"\.vera-[a-f0-9]{24}\.tmp", name), "暂存标识无效", 409)
        try:
            os.stat(destination, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            return False
        with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=fd), "rb") as stage:
            start = os.fstat(stage.fileno())
            if not (stat.S_ISREG(start.st_mode) and start.st_uid == os.geteuid()
                    and [start.st_dev, start.st_ino] == identity and start.st_nlink == 1
                    and stat.S_IMODE(start.st_mode) == 0o600 and start.st_size == len(data)
                    and stage.read(len(data) + 1) == data):
                return False
            last = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (not os.path.samestat(start, last) or last.st_nlink != 1
                    or (start.st_size, start.st_mtime_ns) != (last.st_size, last.st_mtime_ns)):
                return False
            os.unlink(name, dir_fd=fd)
            os.fsync(fd)
        return True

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
        if not self._uses_native_folder():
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
                            elif ent.name.endswith(_MD_SUFFIXES) and ent.is_file(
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
            return

        if not folders:
            return
        visited, seen = set(), set()
        uid = os.geteuid()
        bad_search = BAD.search
        root_fd, root_stat = self._open_verified_root()
        root_dev = root_stat.st_dev

        def _descend(dir_fd, rel, depth):
            if authorize:
                authorize()
            if rel in visited:
                return
            visited.add(rel)
            require(len(visited) <= 10000, "子目录超过本次限制，请缩小范围", 409)
            subdirs = []
            prefix = rel + "/"
            with os.scandir(dir_fd) as entries:
                for index, ent in enumerate(entries):
                    if authorize and index and index % 128 == 0:
                        authorize()
                    name = ent.name
                    if not name or name[0] == "." or bad_search(name):
                        continue
                    if ent.is_symlink():
                        continue
                    if ent.is_dir(follow_symlinks=False):
                        subdirs.append(name)
                    elif name.endswith(_MD_SUFFIXES) and ent.is_file(
                        follow_symlinks=False
                    ):
                        item = prefix + name
                        if item not in seen:
                            seen.add(item)
                            require(
                                len(seen) <= limit,
                                "文件超过本次限制，请缩小范围",
                                409,
                            )
                            yield item
            for sd in reversed(subdirs):
                child_rel = prefix + sd
                if child_rel in visited:
                    continue
                components(child_rel)
                child_fd = self._open_child_dir(dir_fd, root_dev, uid, sd)
                try:
                    yield from _descend(child_fd, child_rel, depth + 1)
                finally:
                    os.close(child_fd)

        try:
            for rel in folders:
                if rel in visited:
                    continue
                if authorize:
                    authorize()
                dir_fd = self._open_subdir_from(root_fd, root_dev, uid, rel)
                try:
                    yield from _descend(dir_fd, rel, rel.count("/") + 1)
                finally:
                    os.close(dir_fd)
            self._verify_root_unchanged(root_stat)
        finally:
            os.close(root_fd)

    def walk_md_stamps(self, folders, *, limit=10000, authorize=None):
        """Enumerate Markdown paths and verified file stamps directly from each verified dir_fd."""
        if not self._uses_native_folder():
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
                            elif name.endswith(_MD_SUFFIXES) and ent.is_file(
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
                                    _S_IFMT(st.st_mode) == _S_IFREG
                                    and st.st_dev == expected_dev
                                    and st.st_nlink == 1
                                    and st.st_uid == uid
                                    and st.st_size <= MAX_NOTE
                                ):
                                    continue
                                yield item, (
                                    st.st_dev,
                                    st.st_ino,
                                    st.st_size,
                                    st.st_mtime_ns,
                                )
                finally:
                    folder_ctx.__exit__(None, None, None)
            return

        if not folders:
            return
        visited, seen = set(), set()
        uid = os.geteuid()
        bad_search = BAD.search
        root_fd, root_stat = self._open_verified_root()
        root_dev = root_stat.st_dev

        def _descend(dir_fd, rel, depth):
            if authorize:
                authorize()
            if rel in visited:
                return
            visited.add(rel)
            require(len(visited) <= 10000, "子目录超过本次限制，请缩小范围", 409)
            subdirs = []
            prefix = rel + "/"
            with os.scandir(dir_fd) as entries:
                for index, ent in enumerate(entries):
                    if authorize and index and index % 128 == 0:
                        authorize()
                    name = ent.name
                    if not name or name[0] == "." or bad_search(name):
                        continue
                    if ent.is_symlink():
                        continue
                    if ent.is_dir(follow_symlinks=False):
                        subdirs.append(name)
                    elif name.endswith(_MD_SUFFIXES) and ent.is_file(
                        follow_symlinks=False
                    ):
                        item = prefix + name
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
                            _S_IFMT(st.st_mode) == _S_IFREG
                            and st.st_dev == root_dev
                            and st.st_nlink == 1
                            and st.st_uid == uid
                            and st.st_size <= MAX_NOTE
                        ):
                            continue
                        yield item, (
                            st.st_dev,
                            st.st_ino,
                            st.st_size,
                            st.st_mtime_ns,
                        )
            for sd in reversed(subdirs):
                child_rel = prefix + sd
                if child_rel in visited:
                    continue
                components(child_rel)
                try:
                    child_fd = self._open_child_dir(dir_fd, root_dev, uid, sd)
                except FileNotFoundError:
                    continue
                try:
                    yield from _descend(child_fd, child_rel, depth + 1)
                finally:
                    os.close(child_fd)

        try:
            for rel in folders:
                if rel in visited:
                    continue
                if authorize:
                    authorize()
                dir_fd = self._open_subdir_from(root_fd, root_dev, uid, rel)
                try:
                    yield from _descend(dir_fd, rel, rel.count("/") + 1)
                finally:
                    os.close(dir_fd)
            self._verify_root_unchanged(root_stat)
        finally:
            os.close(root_fd)

    def scan_entity_headers(self, folders, existing_stamps=None, *, limit=10000):
        """Single-pass verified dir_fd walk for entity matching & incremental stamp re-verification.

        Returns (seen_valid_paths, updated_entries, dir_paths, root_dev_ino), where each item in
        updated_entries is (rel_path, stamp_or_none, raw_header_bytes, entity_seal).
        Files whose stamp matches existing_stamps are verified via stat only (zero open/read).
        """
        if not folders:
            return set(), [], {}, (self.identity[0], self.identity[1]), True
        visited = set()
        seen_raw = set()
        seen_valid = set()
        updated = []
        dir_stamps = {}
        has_skipped_md = False
        uid = os.geteuid()
        bad_search = BAD.search
        has_existing = bool(existing_stamps)
        root_fd, root_stat = self._open_verified_root()
        root_dev = root_stat.st_dev

        def _read_entry(dir_fd, name):
            f = os.open(name, FILE_FLAGS, dir_fd=dir_fd)
            try:
                st = os.fstat(f)
                if not (
                    _S_IFMT(st.st_mode) == _S_IFREG
                    and st.st_dev == root_dev
                    and st.st_nlink == 1
                    and st.st_uid == uid
                ):
                    return None
                raw = _read_header_from_fd(f)
                end = os.fstat(f)
                if (
                    st.st_size != end.st_size
                    or st.st_mtime_ns != end.st_mtime_ns
                    or st.st_ctime_ns != end.st_ctime_ns
                ):
                    os.lseek(f, 0, os.SEEK_SET)
                    st = end
                    raw = _read_header_from_fd(f)
                    end = os.fstat(f)
                    if not (
                        _S_IFMT(end.st_mode) == _S_IFREG
                        and end.st_dev == root_dev
                        and end.st_nlink == 1
                        and end.st_uid == uid
                    ):
                        return None
                    stable = (
                        st.st_size == end.st_size
                        and st.st_mtime_ns == end.st_mtime_ns
                        and st.st_ctime_ns == end.st_ctime_ns
                    )
                else:
                    stable = True
                born = _birthtime_ns(end)
                seal = [end.st_dev, end.st_ino, born]
                stamp = (
                    (end.st_dev, end.st_ino, end.st_size, end.st_mtime_ns, end.st_ctime_ns, born)
                    if stable
                    else None
                )
                return stamp, raw, seal
            finally:
                os.close(f)

        def _descend(dir_fd, rel, depth):
            nonlocal has_skipped_md
            if rel in visited:
                return
            visited.add(rel)
            require(len(visited) <= 10000, "子目录超过本次限制，请缩小范围", 409)
            dst = os.fstat(dir_fd)
            dir_stamps.setdefault(
                rel, (dst.st_dev, dst.st_ino, dst.st_mtime_ns, dst.st_ctime_ns)
            )
            subdirs = []
            prefix = rel + "/"
            existing_get = existing_stamps.get if has_existing else None
            seen_count = len(seen_raw)
            has_bt = _HAS_BIRTHTIME_NS
            with os.scandir(dir_fd) as entries:
                for ent in entries:
                    name = ent.name
                    if not name or name[0] == ".":
                        continue
                    if existing_get is not None:
                        item = prefix + name
                        prev_stamp = existing_get(item)
                        if prev_stamp is not None:
                            try:
                                st = ent.stat(follow_symlinks=False)
                            except OSError:
                                has_skipped_md = True
                                continue
                            mode_type = _S_IFMT(st.st_mode)
                            if (
                                mode_type == _S_IFREG
                                and st.st_dev == root_dev
                                and st.st_nlink == 1
                                and st.st_uid == uid
                            ):
                                if item not in seen_raw:
                                    seen_raw.add(item)
                                    seen_count += 1
                                    require(
                                        seen_count <= limit,
                                        "文件超过本次限制，请缩小范围",
                                        409,
                                    )
                                cur_stamp = (
                                    st.st_dev,
                                    st.st_ino,
                                    st.st_size,
                                    st.st_mtime_ns,
                                    st.st_ctime_ns,
                                    st.st_birthtime_ns if has_bt else _birthtime_ns(st),
                                )
                                if cur_stamp == prev_stamp:
                                    seen_valid.add(item)
                                    continue
                                try:
                                    res = _read_entry(dir_fd, name)
                                except (OSError, LiveError):
                                    has_skipped_md = True
                                    continue
                                if res is not None:
                                    stamp, raw, seal = res
                                    seen_valid.add(item)
                                    updated.append((item, stamp, raw, seal))
                                else:
                                    has_skipped_md = True
                                continue
                            if mode_type == _S_IFDIR:
                                subdirs.append(name)
                            else:
                                has_skipped_md = True
                            continue
                    if bad_search(name):
                        continue
                    if ent.is_symlink():
                        continue
                    if ent.is_dir(follow_symlinks=False):
                        subdirs.append(name)
                    elif name.endswith(_MD_SUFFIXES) and ent.is_file(
                        follow_symlinks=False
                    ):
                        item = prefix + name
                        if item in seen_raw:
                            continue
                        seen_raw.add(item)
                        seen_count += 1
                        require(
                            seen_count <= limit,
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
                            res = _read_entry(dir_fd, name)
                        except (OSError, LiveError):
                            continue
                        if res is None:
                            continue
                        stamp, raw, seal = res
                        seen_valid.add(item)
                        updated.append((item, stamp, raw, seal))
            for sd in reversed(subdirs):
                child_rel = prefix + sd
                if child_rel in visited:
                    continue
                components(child_rel)
                try:
                    child_fd = self._open_child_dir(dir_fd, root_dev, uid, sd)
                except FileNotFoundError:
                    continue
                try:
                    _descend(child_fd, child_rel, depth + 1)
                finally:
                    os.close(child_fd)

        try:
            for rel in folders:
                if rel in visited:
                    continue
                dir_fd = self._open_subdir_from(
                    root_fd, root_dev, uid, rel, ancestor_stamps=dir_stamps
                )
                try:
                    _descend(dir_fd, rel, rel.count("/") + 1)
                finally:
                    os.close(dir_fd)
            self._verify_root_unchanged(root_stat)
            all_md_tracked = (not has_skipped_md) and (len(seen_raw) == len(seen_valid))
            return (
                seen_valid,
                updated,
                dir_stamps,
                (root_stat.st_dev, root_stat.st_ino),
                all_md_tracked,
            )
        finally:
            os.close(root_fd)
