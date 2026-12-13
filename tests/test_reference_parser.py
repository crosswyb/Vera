"""Tests for offline document parsing and valid locators."""

import io
import unittest
import zipfile
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from live.reference_parser import MAX_FILE_BYTES, parse_reference_document
from live.store import LiveError


def _make_docx(paragraphs_and_tables):
    body_parts = []
    for item in paragraphs_and_tables:
        kind = item[0]
        if kind == "h":
            level, text = item[1], item[2]
            body_parts.append(
                f'<w:p><w:pPr><w:pStyle w:val="Heading{level}"/></w:pPr>'
                f"<w:r><w:t>{text}</w:t></w:r></w:p>"
            )
        elif kind == "p":
            body_parts.append(f"<w:p><w:r><w:t>{item[1]}</w:t></w:r></w:p>")
        elif kind == "tbl":
            rows_xml = []
            for row in item[1]:
                cells_xml = "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in row)
                rows_xml.append(f"<w:tr>{cells_xml}</w:tr>")
            body_parts.append(f"<w:tbl>{''.join(rows_xml)}</w:tbl>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_parts)}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml.encode("utf-8"))
    return buf.getvalue()


def _make_pptx(slides):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        sld_ids = []
        rels = []
        for idx, (texts, note) in enumerate(slides, start=1):
            rid = f"rId{idx}"
            sld_ids.append(f'<p:sldId id="{255 + idx}" r:id="{rid}"/>')
            rels.append(
                f'<Relationship Id="{rid}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
                f'Target="slides/slide{idx}.xml"/>'
            )
            paras = "".join(f"<a:p><a:r><a:t>{t}</a:t></a:r></a:p>" for t in texts)
            slide_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody>{paras}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{idx}.xml", slide_xml.encode("utf-8"))
            if note:
                zf.writestr(
                    f"ppt/slides/_rels/slide{idx}.xml.rels",
                    (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        '<Relationship Id="rId1" '
                        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" '
                        f'Target="../notesSlides/notesSlide{idx}.xml"/></Relationships>'
                    ).encode("utf-8"),
                )
                note_xml = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                    f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{note}</a:t></a:r></a:p>"
                    "</p:txBody></p:sp></p:spTree></p:cSld></p:notes>"
                )
                zf.writestr(f"ppt/notesSlides/notesSlide{idx}.xml", note_xml.encode("utf-8"))
        pres_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<p:sldIdLst>{''.join(sld_ids)}</p:sldIdLst></p:presentation>"
        )
        pres_rels = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{''.join(rels)}</Relationships>"
        )
        zf.writestr("ppt/presentation.xml", pres_xml.encode("utf-8"))
        zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels.encode("utf-8"))
    return buf.getvalue()


def _make_blank_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_text_pdf(pages):
    writer = PdfWriter()
    for page_text in pages:
        page = writer.add_blank_page(width=400, height=400)
        font_dict = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        resources = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font_dict)}),
        })
        page[NameObject("/Resources")] = resources
        safe_text = page_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 40 350 Td ({safe_text}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class MeetingReferencesTests(unittest.TestCase):
    def test_isolated_pdf_time_limit_releases_worker_slot(self):
        doc = _make_text_pdf(["Reference test."])
        with patch("live.reference_pdf_worker.PDF_WALL_SECONDS", 0):
            with self.assertRaises(LiveError) as caught:
                parse_reference_document("sample.pdf", doc)
        self.assertEqual(caught.exception.status, 413)
        self.assertEqual(parse_reference_document("sample.pdf", doc).chunks[0].text, "Reference test.")

    def test_isolated_pdf_page_cap_rejects_ordinary_overlong_document(self):
        from live.reference_pdf_worker import MAX_PDF_PAGES

        writer = PdfWriter()
        for _ in range(MAX_PDF_PAGES + 1):
            writer.add_blank_page(width=200, height=200)
        buffer = io.BytesIO()
        writer.write(buffer)
        with self.assertRaises(LiveError) as caught:
            parse_reference_document("sample.pdf", buffer.getvalue())
        self.assertEqual(caught.exception.status, 413)

    def test_parsers_cover_pdf_pptx_docx_markdown_and_failed_three_states(self):
        pdf_doc = parse_reference_document("plan.pdf", _make_text_pdf([
            "Alpha deployment budget is 1200 USD.",
            "Beta cutoff date is December 18 for release.",
        ]))
        self.assertEqual(pdf_doc.status, "ready")
        self.assertEqual(pdf_doc.page_count, 2)
        self.assertEqual(pdf_doc.chunks[0].locator_label, "第 1 页")
        self.assertEqual(pdf_doc.chunks[1].page_number, 2)

        blank_pdf = parse_reference_document("scan.pdf", _make_blank_pdf())
        self.assertEqual(blank_pdf.status, "empty_text")
        self.assertIn("扫描件", blank_pdf.warning)

        corrupt_pdf = parse_reference_document("broken.pdf", b"not-a-real-pdf-header")
        self.assertEqual(corrupt_pdf.status, "failed")
        self.assertTrue(corrupt_pdf.warning)

        corrupt_docx = parse_reference_document("broken.docx", b"not-a-zip")
        self.assertEqual(corrupt_docx.status, "failed")

        pptx_doc = parse_reference_document("deck.pptx", _make_pptx([
            (["产品路线图", "Phase 2 支持单场参考资料"], "重点讲清三级路由"),
            (["上线门槛", "准确率需达到 95%"], ""),
        ]))
        self.assertEqual(pptx_doc.status, "ready")
        self.assertEqual(pptx_doc.chunks[0].locator_label, "第 1 页幻灯片")
        self.assertIn("重点讲清三级路由", pptx_doc.chunks[0].text)

        docx_doc = parse_reference_document("spec.docx", _make_docx([
            ("h", 1, "验收标准"),
            ("p", "接口响应时间应低于 200ms。"),
            ("tbl", [["指标", "阈值"], ["P99 延迟", "200ms"]]),
        ]))
        self.assertEqual(docx_doc.status, "ready")
        self.assertEqual(docx_doc.chunks[0].section_path, "验收标准")
        self.assertIn("P99 延迟 | 200ms", docx_doc.chunks[0].text)

        md_doc = parse_reference_document("guide.md", (
            "# 部署方案\n\n## 数据库\n采用 SQLite FTS5 进行本地索引。\n"
            "```markdown\n# 代码块里的假标题\n```\n"
            "## 回滚策略\n保留旧版本表结构 7 天。\n"
        ).encode("utf-8"))
        self.assertEqual(md_doc.status, "ready")
        self.assertEqual(len(md_doc.chunks), 3)
        self.assertEqual(md_doc.chunks[1].section_path, "部署方案 > 数据库")

    def test_parser_rejects_unsafe_zip_oversize_and_binary_nul(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../evil.xml", b"<x/>")
        with self.assertRaisesRegex(LiveError, "不安全"):
            parse_reference_document("bad.docx", buf.getvalue())

        with self.assertRaisesRegex(LiveError, "NUL"):
            parse_reference_document("bad.md", b"hello\x00world")

        with self.assertRaisesRegex(LiveError, "25 MB"):
            parse_reference_document("huge.txt", b"a" * (MAX_FILE_BYTES + 1))

    def test_partial_pdf_reports_observed_gaps_without_assuming_ocr_or_scan(self):
        doc = parse_reference_document("mixed.pdf", _make_text_pdf(["HI", "", "Cost (cid:72)"]))
        self.assertEqual(doc.status, "ready")
        self.assertEqual([c.page_number for c in doc.chunks], [1, 3])
        self.assertIn("共 3 页，2 页提取到文字", doc.warning)
        self.assertIn("第 2 页未提取到文字", doc.warning)
        self.assertIn("第 3 页存在异常字符", doc.warning)
        self.assertIn("未做图片识别", doc.warning)
        self.assertNotIn("扫描件", doc.warning)
        short = parse_reference_document("short.pdf", _make_text_pdf(["OK"]))
        self.assertEqual(short.status, "ready")
        self.assertIn("1 页提取到文字", short.warning)

    def test_static_html_rejects_ambiguous_markup_non_utf8_and_resource_exhaustion(self):
        from live.reference_parser import MAX_HTML_BYTES
        for data in (b"<script></script>", b"<iframe src='file:///fake'></iframe>",
                     b"<div hidden><p>hidden</p>", b"<p>\xff</p>", b"<p>ok</p><script",
                     b"<div hidden><span></div>hidden</span>", b"<script/>hidden<p>more</p>"):
            doc = parse_reference_document("bad.htm", data)
            self.assertNotEqual(doc.status, "ready")
            self.assertTrue(doc.warning)
            self.assertEqual(doc.chunks, [])
        for data in (b"x" * (MAX_HTML_BYTES + 1), b"<p>\x00</p>",
                     b"<div>" * 97, b"<p>one</p>" * 5001):
            with self.assertRaises(LiveError):
                parse_reference_document("bad.html", data)

    def test_static_html_skips_hidden_subtrees_and_preserves_source_anchor(self):
        source = """<!doctype html><html><head><title>skip</title><style>skip</style></head>
<body><h2>部署 &amp; 运维</h2><script>skip</script><!-- skip -->
<div hidden><section>skip</section></div><section aria-hidden="TRUE">skip</section>
<template>skip</template><p style="display: none !important">skip</p>
<span style="opacity:.0%">skip</span><p popover>skip</p><p class="d-none">skip</p>
<svg><defs><linearGradient><stop offset="0%"/></linearGradient></defs><text>skip</text></svg>
<p>
  星桥<b>网关</b> &lt;示例&gt; <a href="https://example.invalid/">正文</a></p>
</body></html>"""
        for name in ("plan.HTML", "plan.htm"):
            doc = parse_reference_document(name, source.replace("\n", "\r\n").encode())
            self.assertEqual([c.text for c in doc.chunks], ["部署 & 运维", "星桥网关 <示例> 正文"])
            self.assertEqual(doc.chunks[1].locator_label, "部署 & 运维 · 第 2 段（源码第 8 行起）")
            self.assertEqual(doc.chunks[1].line_start, 8)
            self.assertIn("静态正文", doc.warning)
