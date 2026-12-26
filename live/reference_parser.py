"""Offline extraction and locators for meeting materials; never invokes external services."""

import io
import posixpath
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from live.store import LiveError
from live.reference_pdf_worker import (MAX_PDF_CHARS, MAX_PDF_CHUNKS, MAX_PDF_PAGE_CHARS,
                                       MAX_PDF_PAGES, parse_pdf_isolated)

SUPPORTED_EXTENSIONS = {".pdf", ".pptx", ".docx", ".md", ".markdown", ".txt", ".html", ".htm"}
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_DOCS_PER_MEETING = 12
MAX_ZIP_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
MAX_ZIP_ENTRIES = 500
MAX_CHUNK_CHARS = 900
CHUNK_OVERLAP_CHARS = 120
MAX_TEXT_CHARS = MAX_PDF_CHARS
MAX_CHUNKS = MAX_PDF_CHUNKS

_ATX_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING_STYLE = re.compile(r"^(?:heading|标题)\s*([1-6])$", re.I)

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


@dataclass
class ParsedChunk:
    chunk_index: int
    chunk_id: str
    locator_kind: str
    locator_label: str
    page_number: int | None
    slide_number: int | None
    section_path: str
    line_start: int | None
    line_end: int | None
    text: str


@dataclass
class ParsedDocument:
    doc_kind: str
    page_count: int
    chunks: list[ParsedChunk]
    status: str = "ready"
    warning: str = ""


def _split_text_bounded(text, *, max_chars=MAX_CHUNK_CHARS, overlap=CHUNK_OVERLAP_CHARS, max_parts=None):
    text = re.sub(r"\r\n?", "\n", text).strip()
    if not text:
        return []
    if len(text) <= max_chars:
        if max_parts is not None and max_parts < 1:
            raise LiveError("资料文字过多，请拆分导入", 413)
        return [text]
    parts = []
    start = 0
    total = len(text)
    while start < total:
        end = min(total, start + max_chars)
        if end < total:
            window = text[start:end]
            cut = max(
                window.rfind("\n"),
                window.rfind("。"),
                window.rfind("！"),
                window.rfind("？"),
                window.rfind(". "),
                window.rfind("；"),
                window.rfind(" "),
            )
            if cut > max_chars // 3:
                end = start + cut + 1
        piece = text[start:end].strip()
        if piece:
            if max_parts is not None and len(parts) >= max_parts:
                raise LiveError("资料文字过多，请拆分导入", 413)
            parts.append(piece)
        if end >= total:
            break
        start = max(start + 1, end - overlap)
    return parts


def _safe_zip_open(raw_bytes):
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile:
        return None
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        zf.close()
        raise LiveError("文档内部条目过多，无法安全解析", 400)
    total_size = 0
    for info in infos:
        name = info.filename
        if name.startswith("/") or "\\" in name or ".." in Path(name).parts:
            zf.close()
            raise LiveError("文档包含不安全的内部路径", 400)
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            zf.close()
            raise LiveError("文档包含不安全的符号链接条目", 400)
        total_size += max(0, info.file_size)
        if total_size > MAX_ZIP_UNCOMPRESSED_BYTES:
            zf.close()
            raise LiveError("文档解压后体积超出安全限制", 400)
    return zf


def _safe_zip_read(zf, member_path):
    info = zf.getinfo(member_path)
    if info.file_size > MAX_ZIP_UNCOMPRESSED_BYTES:
        raise LiveError("文档内部 XML 体积超出安全限制", 400)
    data = zf.read(info)
    if len(data) > MAX_ZIP_UNCOMPRESSED_BYTES:
        raise LiveError("文档内部 XML 解压体积超出安全限制", 400)
    return data


_CJK_PDF_TRANSLATE = str.maketrans({
    cp: unicodedata.normalize("NFKC", chr(cp))
    for cp in (*range(0x2F00, 0x2FE0), *range(0xF900, 0xFB00))
})
_TRAILING_HSPACE_NL_RE = re.compile(r"(?<![ \t])[ \t]++\n")
_CJK_UNWRAP_NL_RE = re.compile(r"(?<=[\u4e00-\u9fff])\n(?=[\u4e00-\u9fff])")


def _normalize_cjk_pdf_text(text):
    """Normalize macOS CoreText Kangxi/CJK compatibility glyphs and unwrap mid-word CJK line breaks."""
    normalized = text.translate(_CJK_PDF_TRANSLATE)
    if "\n" not in normalized:
        return normalized.strip()
    cleaned = _TRAILING_HSPACE_NL_RE.sub("\n", normalized).strip()
    return _CJK_UNWRAP_NL_RE.sub("", cleaned)


def parse_pdf(raw_bytes):
    """Extract within the private reference subprocess. Public callers use parse_pdf_isolated."""
    from pypdf import PdfReader
    from pypdf.errors import LimitReachedError

    # Avoid logging the beginning of an unrelated file through PDF-reader warnings.
    if not raw_bytes.startswith(b"%PDF-"):
        return ParsedDocument("pdf", 0, [], status="failed", warning="文件不是有效的 PDF")
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
    except (LimitReachedError, MemoryError):
        raise
    except Exception:
        return ParsedDocument("pdf", 0, [], status="failed", warning="PDF 文件损坏或格式不受支持，无法提取文字")
    if reader.is_encrypted:
        try:
            decrypted = reader.decrypt("")
            if not decrypted:
                return ParsedDocument("pdf", 0, [], status="failed", warning="PDF 已加密，暂不支持直接提取文字")
        except (LimitReachedError, MemoryError):
            raise
        except Exception:
            return ParsedDocument("pdf", 0, [], status="failed", warning="PDF 已加密，暂不支持直接提取文字")
    try:
        page_count = len(reader.pages)
    except (LimitReachedError, MemoryError):
        raise
    except Exception:
        return ParsedDocument("pdf", 0, [], status="failed", warning="PDF 页表损坏，无法提取文字")
    if page_count > MAX_PDF_PAGES:
        raise LiveError("PDF 页数超出安全限制，请拆分导入。", 413)
    chunks = []
    extracted_chars = 0
    unreadable, suspect = [], []
    for page_no, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except (LimitReachedError, MemoryError):
            raise
        except Exception:
            text = ""
        extracted_chars += len(text)
        if len(text) > MAX_PDF_PAGE_CHARS or extracted_chars > MAX_PDF_CHARS:
            raise LiveError("PDF 提取文字超出安全限制，请拆分导入。", 413)
        cleaned = _normalize_cjk_pdf_text(text)
        if not cleaned:
            unreadable.append(page_no)
            continue
        if "\ufffd" in cleaned or "\x00" in cleaned or re.search(r"\(cid:\d+\)", cleaned, re.I):
            suspect.append(page_no)
            cleaned = cleaned.replace("\x00", "\ufffd")
        for piece in _split_text_bounded(cleaned):
            if len(chunks) >= MAX_PDF_CHUNKS:
                raise LiveError("PDF 片段数超出安全限制，请拆分导入。", 413)
            chunks.append(ParsedChunk(
                chunk_index=len(chunks),
                chunk_id=f"c-{len(chunks):04d}",
                locator_kind="page",
                locator_label=f"第 {page_no} 页",
                page_number=page_no,
                slide_number=None,
                section_path="",
                line_start=None,
                line_end=None,
                text=piece,
            ))
    if not chunks:
        return ParsedDocument(
            "pdf", page_count, [], status="empty_text",
            warning="未提取到可检索文字（可能为扫描件或纯图片 PDF）",
        )
    def page_list(numbers):
        shown = "、".join(map(str, numbers[:8]))
        return f"第 {shown} 页" + (f"等 {len(numbers)} 页" if len(numbers) > 8 else "")

    notices = [f"共 {page_count} 页，{page_count - len(unreadable)} 页提取到文字"]
    if unreadable:
        notices.append(f"{page_list(unreadable)}未提取到文字")
    if suspect:
        notices.append(f"{page_list(suspect)}存在异常字符，请核对原件")
    notices.append("仅检索提取到的文字，未做图片识别")
    return ParsedDocument("pdf", page_count, chunks, warning="；".join(notices) + "。")


def _pptx_slide_targets(zf):
    names = set(zf.namelist())
    ordered = []
    if "ppt/presentation.xml" in names and "ppt/_rels/presentation.xml.rels" in names:
        pres = ET.fromstring(_safe_zip_read(zf, "ppt/presentation.xml"))
        rels_root = ET.fromstring(_safe_zip_read(zf, "ppt/_rels/presentation.xml.rels"))
        rel_map = {}
        for rel in rels_root.findall(f"{{{_REL_NS}}}Relationship"):
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target", "")
            if rid and target:
                normalized = posixpath.normpath(posixpath.join("ppt", target.lstrip("/")))
                if target.startswith("/"):
                    normalized = target.lstrip("/")
                rel_map[rid] = normalized
        for sld_id in pres.findall(f".//{{{_P_NS}}}sldId"):
            rid = sld_id.attrib.get(f"{{{_R_NS}}}id")
            target = rel_map.get(rid)
            if target and target in names:
                ordered.append(target)
    if not ordered:
        def slide_sort_key(path):
            m = re.search(r"slide(\d+)\.xml$", path)
            return (int(m.group(1)) if m else 0, path)
        ordered = sorted([n for n in names if re.match(r"^ppt/slides/slide\d+\.xml$", n)], key=slide_sort_key)
    return ordered


def _extract_drawing_paragraphs(root):
    lines = []
    for para in root.findall(f".//{{{_A_NS}}}p"):
        runs = [node.text for node in para.findall(f".//{{{_A_NS}}}t") if node.text]
        line = "".join(runs).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def parse_pptx(raw_bytes):
    zf = _safe_zip_open(raw_bytes)
    if zf is None:
        return ParsedDocument("pptx", 0, [], status="failed", warning="PPTX 文件损坏或不是有效的压缩文档")
    with zf:
        try:
            names = set(zf.namelist())
            slide_paths = _pptx_slide_targets(zf)
            if not slide_paths:
                return ParsedDocument("pptx", 0, [], status="empty_text", warning="未在 PPTX 中找到幻灯片正文")
            chunks = []
            extracted_chars = 0
            for slide_no, slide_path in enumerate(slide_paths, start=1):
                slide_root = ET.fromstring(_safe_zip_read(zf, slide_path))
                body = _extract_drawing_paragraphs(slide_root)
                notes_text = ""
                slide_dir, slide_file = posixpath.split(slide_path)
                rels_path = posixpath.join(slide_dir, "_rels", slide_file + ".rels")
                if rels_path in names:
                    rels_root = ET.fromstring(_safe_zip_read(zf, rels_path))
                    for rel in rels_root.findall(f"{{{_REL_NS}}}Relationship"):
                        if rel.attrib.get("Type", "").endswith("/notesSlide"):
                            target = rel.attrib.get("Target", "")
                            note_path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(slide_dir, target))
                            if note_path in names:
                                note_root = ET.fromstring(_safe_zip_read(zf, note_path))
                                notes_text = _extract_drawing_paragraphs(note_root)
                                break
                combined = body
                if notes_text:
                    combined = f"{body}\n[演讲备注] {notes_text}".strip() if body else f"[演讲备注] {notes_text}"
                extracted_chars += len(combined)
                if extracted_chars > MAX_TEXT_CHARS:
                    raise LiveError("资料文字过多，请拆分导入", 413)
                for piece in _split_text_bounded(combined, max_parts=MAX_CHUNKS - len(chunks)):
                    chunks.append(ParsedChunk(
                        chunk_index=len(chunks),
                        chunk_id=f"c-{len(chunks):04d}",
                        locator_kind="slide",
                        locator_label=f"第 {slide_no} 页幻灯片",
                        page_number=None,
                        slide_number=slide_no,
                        section_path="",
                        line_start=None,
                        line_end=None,
                        text=piece,
                    ))
            if not chunks:
                return ParsedDocument("pptx", len(slide_paths), [], status="empty_text", warning="幻灯片中未提取到可检索文字")
            return ParsedDocument("pptx", len(slide_paths), chunks, status="ready", warning="")
        except ET.ParseError:
            return ParsedDocument("pptx", 0, [], status="failed", warning="PPTX 内部 XML 结构损坏，无法提取文字")


def _docx_paragraph_text(para):
    parts = []
    for elem in para.iter():
        tag = elem.tag
        if tag == f"{{{_W_NS}}}t" and elem.text:
            parts.append(elem.text)
        elif tag == f"{{{_W_NS}}}tab":
            parts.append("\t")
        elif tag in {f"{{{_W_NS}}}br", f"{{{_W_NS}}}cr"}:
            parts.append("\n")
    return "".join(parts).strip()


def _docx_heading_level(para):
    p_pr = para.find(f"{{{_W_NS}}}pPr")
    if p_pr is None:
        return None
    p_style = p_pr.find(f"{{{_W_NS}}}pStyle")
    if p_style is not None:
        val = (p_style.attrib.get(f"{{{_W_NS}}}val") or "").strip()
        if m := _HEADING_STYLE.match(val):
            return int(m.group(1))
    outline = p_pr.find(f"{{{_W_NS}}}outlineLvl")
    if outline is not None:
        raw_val = outline.attrib.get(f"{{{_W_NS}}}val")
        if raw_val and raw_val.isdigit():
            lvl = int(raw_val) + 1
            if 1 <= lvl <= 6:
                return lvl
    return None


def parse_docx(raw_bytes):
    zf = _safe_zip_open(raw_bytes)
    if zf is None:
        return ParsedDocument("docx", 0, [], status="failed", warning="DOCX 文件损坏或不是有效的压缩文档")
    with zf:
        if "word/document.xml" not in zf.namelist():
            return ParsedDocument("docx", 0, [], status="failed", warning="DOCX 缺少正文结构，无法提取文字")
        try:
            root = ET.fromstring(_safe_zip_read(zf, "word/document.xml"))
        except ET.ParseError:
            return ParsedDocument("docx", 0, [], status="failed", warning="DOCX 内部 XML 结构损坏，无法提取文字")
        body = root.find(f"{{{_W_NS}}}body")
        if body is None:
            return ParsedDocument("docx", 0, [], status="empty_text", warning="DOCX 文档正文为空")
        sections = []
        heading_stack = []
        current_path = ""
        current_lines = []
        extracted_chars = 0
        for child in body:
            if child.tag == f"{{{_W_NS}}}p":
                text = _docx_paragraph_text(child)
                if not text:
                    continue
                extracted_chars += len(text)
                if extracted_chars > MAX_TEXT_CHARS:
                    raise LiveError("资料文字过多，请拆分导入", 413)
                level = _docx_heading_level(child)
                if level is not None:
                    if current_lines:
                        sections.append((current_path, "\n".join(current_lines)))
                        if len(sections) > MAX_CHUNKS:
                            raise LiveError("资料文字过多，请拆分导入", 413)
                        current_lines = []
                    heading_stack = [item for item in heading_stack if item[0] < level]
                    heading_stack.append((level, text))
                    current_path = " > ".join(item[1] for item in heading_stack)
                    current_lines.append(text)
                else:
                    current_lines.append(text)
            elif child.tag == f"{{{_W_NS}}}tbl":
                for row in child.findall(f".//{{{_W_NS}}}tr"):
                    cells = []
                    for cell in row.findall(f"./{{{_W_NS}}}tc"):
                        cell_lines = [_docx_paragraph_text(p) for p in cell.findall(f".//{{{_W_NS}}}p")]
                        joined = " ".join(line for line in cell_lines if line).strip()
                        if joined:
                            cells.append(joined)
                    if cells:
                        row_text = " | ".join(cells)
                        extracted_chars += len(row_text)
                        if extracted_chars > MAX_TEXT_CHARS:
                            raise LiveError("资料文字过多，请拆分导入", 413)
                        current_lines.append(row_text)
        if current_lines:
            sections.append((current_path, "\n".join(current_lines)))
            if len(sections) > MAX_CHUNKS:
                raise LiveError("资料文字过多，请拆分导入", 413)
        chunks = []
        for sec_idx, (sec_path, sec_text) in enumerate(sections, start=1):
            label = sec_path or f"第 {sec_idx} 节"
            for piece in _split_text_bounded(sec_text, max_parts=MAX_CHUNKS - len(chunks)):
                chunks.append(ParsedChunk(
                    chunk_index=len(chunks),
                    chunk_id=f"c-{len(chunks):04d}",
                    locator_kind="section",
                    locator_label=label,
                    page_number=None,
                    slide_number=None,
                    section_path=sec_path,
                    line_start=None,
                    line_end=None,
                    text=piece,
                ))
        if not chunks:
            return ParsedDocument("docx", 0, [], status="empty_text", warning="DOCX 中未提取到可检索文字")
        return ParsedDocument("docx", max(1, len(sections)), chunks, status="ready", warning="")


def parse_markdown(raw_bytes, doc_kind="md"):
    if b"\x00" in raw_bytes:
        raise LiveError("文本参考资料包含二进制 NUL 字节，无法作为文本解析", 400)
    if len(raw_bytes) > MAX_TEXT_CHARS * 4:
        raise LiveError("资料文字过多，请拆分导入", 413)
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ParsedDocument(doc_kind, 0, [], status="failed", warning="文本文件不是有效的 UTF-8 编码，无法提取文字")
    if len(text) > MAX_TEXT_CHARS:
        raise LiveError("资料文字过多，请拆分导入", 413)
    lines = re.sub(r"\r\n?", "\n", text).split("\n")
    sections = []
    heading_stack = []
    current_path = ""
    current_start = 1
    current_lines = []
    in_fence = False
    fence_char = ""
    for line_no, line in enumerate(lines, start=1):
        fence_match = _FENCE.match(line)
        if fence_match:
            token = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = token[0]
            elif token[0] == fence_char:
                in_fence = False
                fence_char = ""
        heading_match = None if in_fence or doc_kind == "txt" else _ATX_HEADING.match(line)
        if heading_match:
            if any(item.strip() for item in current_lines):
                sections.append((current_path, current_start, line_no - 1, "\n".join(current_lines).strip()))
                if len(sections) > MAX_CHUNKS:
                    raise LiveError("资料文字过多，请拆分导入", 413)
            level = len(heading_match.group(1))
            title = heading_match.group(2).strip()
            heading_stack = [item for item in heading_stack if item[0] < level]
            heading_stack.append((level, title))
            current_path = " > ".join(item[1] for item in heading_stack)
            current_start = line_no
            current_lines = [line]
        else:
            if not current_lines:
                current_start = line_no
            current_lines.append(line)
    if any(item.strip() for item in current_lines):
        sections.append((current_path, current_start, len(lines), "\n".join(current_lines).strip()))
        if len(sections) > MAX_CHUNKS:
            raise LiveError("资料文字过多，请拆分导入", 413)
    chunks = []
    for sec_path, line_start, line_end, sec_text in sections:
        if not sec_text:
            continue
        label = f"{sec_path}（第 {line_start}–{line_end} 行）" if sec_path else f"第 {line_start}–{line_end} 行"
        for piece in _split_text_bounded(sec_text, max_parts=MAX_CHUNKS - len(chunks)):
            chunks.append(ParsedChunk(
                chunk_index=len(chunks),
                chunk_id=f"c-{len(chunks):04d}",
                locator_kind="section",
                locator_label=label,
                page_number=None,
                slide_number=None,
                section_path=sec_path,
                line_start=line_start,
                line_end=line_end,
                text=piece,
            ))
    if not chunks:
        return ParsedDocument(doc_kind, 0, [], status="empty_text", warning="文档内容为空")
    return ParsedDocument(doc_kind, max(1, len(sections)), chunks, status="ready", warning="")


# This is an offline text reader, not a renderer. Do not resolve links, parse
# resources or pass the original markup to a WebView. Reject ambiguous nesting
# rather than guessing where a hidden subtree ends.
MAX_HTML_BYTES = 2 * 1024 * 1024
_HTML_IGNORED = set("""
    head title script style template noscript iframe object svg math canvas
    audio video textarea select button dialog datalist xmp
""".split())
_HTML_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_HTML_HEADINGS = set("h1 h2 h3 h4 h5 h6".split())
_HTML_BLOCKS = _HTML_HEADINGS | set("""
    article aside blockquote br div dl dt dd figcaption figure footer header
    hr li main nav ol p pre section table tr ul
""".split())


def _html_hidden(attrs):
    for key, value in attrs:
        value = (value or "").strip().lower()
        if key in {"hidden", "inert", "popover"} or (key == "aria-hidden" and value == "true"):
            return True
        if key == "class" and {"hidden", "d-none", "invisible", "sr-only"}.intersection(value.split()):
            return True
        if key == "style":
            css = re.sub(r"\s+", "", value)
            if ("/*" in css or "\\" in css or "display:none" in css or "visibility:hidden" in css
                    or "visibility:collapse" in css or "content-visibility:hidden" in css
                    or re.search(r"(?:^|;)opacity:(?:0+(?:\.0*)?|\.0+)%?(?:!important)?(?:;|$)", css)):
                return True
    return False


class _StaticHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.hidden_at = 0
        self.parts = []
        self.chunks = []
        self.title = ""
        self.heading = False
        self.block = 0
        self.tags = 0
        self.extracted_chars = 0

    def _flush(self):
        text = " ".join("".join(self.parts).split())
        self.parts.clear()
        if not text:
            return
        self.extracted_chars += len(text)
        if self.extracted_chars > MAX_TEXT_CHARS:
            raise LiveError("HTML 正文文字过多，请拆分导入", 413)
        if self.heading:
            self.title = text[:80]
        self.block += 1
        label = f"第 {self.block} 段（源码第 {self.start_line} 行起）"
        if self.title:
            label = f"{self.title} · {label}"
        for piece in _split_text_bounded(text):
            index = len(self.chunks)
            if index >= MAX_CHUNKS:
                raise LiveError("HTML 正文片段过多，请拆分导入", 413)
            self.chunks.append(ParsedChunk(
                chunk_index=index, chunk_id=f"c-{index:04d}", locator_kind="section",
                locator_label=label, page_number=None, slide_number=None,
                section_path=self.title, line_start=self.start_line, line_end=self.end_line, text=piece,
            ))

    def handle_starttag(self, tag, attrs):
        self.tags += 1
        if self.tags > 50000 or len(self.stack) >= 96 or len(attrs) > 256:
            raise LiveError("HTML 结构过于复杂，请简化后重试", 413)
        if tag not in _HTML_VOID:
            self.stack.append(tag)
        if self.hidden_at:
            return
        if tag in _HTML_IGNORED or _html_hidden(attrs) or (tag == "details" and "open" not in dict(attrs)):
            if tag not in _HTML_VOID:
                self._flush()
                self.hidden_at = len(self.stack)
            return
        if tag in _HTML_BLOCKS:
            self._flush()
        if tag in _HTML_HEADINGS:
            self.heading = True
        if tag in {"td", "th"} and self.parts:
            self.parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        if tag not in _HTML_VOID and tag != "svg" and "svg" not in self.stack:
            raise ValueError("ambiguous self-closing tag")
        self.handle_starttag(tag, attrs)
        if tag not in _HTML_VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in _HTML_VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            raise ValueError("unbalanced tags")
        if self.hidden_at:
            if len(self.stack) == self.hidden_at:
                self.hidden_at = 0
        else:
            if tag in _HTML_BLOCKS:
                self._flush()
            if tag in _HTML_HEADINGS:
                self.heading = False
        self.stack.pop()

    def handle_data(self, data):
        if self.hidden_at:
            return
        if not self.parts:
            if not data.strip():
                return
            leading = data[:len(data) - len(data.lstrip())]
            self.start_line = self.getpos()[0] + leading.count("\n")
        self.end_line = self.getpos()[0] + data.count("\n")
        self.parts.append(data)


def parse_html(raw_bytes):
    if len(raw_bytes) > MAX_HTML_BYTES:
        raise LiveError("静态 HTML 不能超过 2 MB，请拆分导入", 413)
    if b"\x00" in raw_bytes:
        raise LiveError("HTML 含二进制内容，请使用 UTF-8 静态网页", 400)
    try:
        source = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return ParsedDocument("html", 0, [], status="failed", warning="HTML 不是有效的 UTF-8 编码")
    parser = _StaticHTML()
    try:
        parser.feed(source)
        if "<" in parser.rawdata:
            raise ValueError("unfinished markup")
        parser.close()
        if parser.stack or not parser.tags:
            raise ValueError("not a balanced HTML document")
        parser._flush()
    except (ValueError, AssertionError):
        return ParsedDocument("html", 0, [], status="failed", warning="只支持标签完整闭合的静态 HTML，请检查文件或导出为纯文本")
    if not parser.chunks:
        return ParsedDocument("html", 0, [], status="empty_text",
                              warning="未提取到静态 HTML 正文，无法检索图片或脚本生成的内容")
    return ParsedDocument("html", parser.block, parser.chunks,
                          warning=f"提取 {parser.block} 段静态正文；不加载外部资源，不执行脚本，未按样式表判断可见性。")


def parse_reference_document(file_name, raw_bytes):
    suffix = Path(file_name).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise LiveError("仅支持 PDF、PPTX、DOCX、Markdown、TXT 与静态 HTML 文档", 400)
    if not raw_bytes:
        raise LiveError("文档内容为空，请选择有效文件", 400)
    if len(raw_bytes) > MAX_FILE_BYTES:
        raise LiveError("单个文档不能超过 25 MB", 400)
    if suffix in {".html", ".htm"}:
        return parse_html(raw_bytes)
    if suffix == ".pdf":
        return parse_pdf_isolated(raw_bytes)
    if suffix == ".pptx":
        return parse_pptx(raw_bytes)
    if suffix == ".docx":
        return parse_docx(raw_bytes)
    return parse_markdown(raw_bytes, doc_kind="txt" if suffix == ".txt" else "md")
