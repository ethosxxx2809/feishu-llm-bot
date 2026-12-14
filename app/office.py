# -*- coding: utf-8 -*-
"""办公导出：把上一条回答整理成 .docx / .pptx 发到飞书。

设计边界：
- 只做"把回答排版成文件"，不做二次创作，不改写用户看到的内容
- 复用 tables 的上传/发送，不重复造轮子
- 文件在临时目录生成、发完即删
"""
from __future__ import annotations

import os
import re
import tempfile
import time

from .tables import _send_file, _upload_file, MAX_EXPORT_ROWS

CHART_BLOCK = re.compile(r"```chart[\s\S]*?```", re.I)
_SEP = re.compile(r"^\|?[\s:|-]+\|[\s:|-]*$")
_HEAD = re.compile(r"^(#{1,4})\s+(.+)$")
_BULLET = re.compile(r"^[-*+]\s+(.+)$")
_NUMBER = re.compile(r"^\d+[.、)]\s*(.+)$")

MAX_WORD_BLOCKS = 600
MAX_PPT_SLIDES = 20
MAX_PPT_ITEMS = 6


def _plain(s: str) -> str:
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", str(s))
    s = re.sub(r"`(.+?)`", r"\1", s)
    s = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1", s)
    return s.strip()


def _cells(line: str):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def parse_blocks(text: str):
    """Markdown → [(kind, value)]，kind: heading/bullet/number/code/table/para。"""
    lines = str(text or "").split("\n")
    blocks, i = [], 0
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if s.startswith("```"):
            buf, j = [], i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                buf.append(lines[j])
                j += 1
            blocks.append(("code", "\n".join(buf)))
            i = j + 1
            continue
        if s.startswith("|") and i + 1 < len(lines) and _SEP.match(lines[i + 1].strip()):
            header, rows, j = _cells(s), [], i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                r = _cells(lines[j])
                if r and any(r):
                    rows.append(r)
                j += 1
            blocks.append(("table", (header, rows[:MAX_EXPORT_ROWS])))
            i = j
            continue
        m = _HEAD.match(s)
        if m:
            blocks.append(("heading", (len(m.group(1)), _plain(m.group(2)))))
            i += 1
            continue
        m = _BULLET.match(s)
        if m:
            blocks.append(("bullet", _plain(m.group(1))))
            i += 1
            continue
        m = _NUMBER.match(s)
        if m:
            blocks.append(("number", _plain(m.group(1))))
            i += 1
            continue
        blocks.append(("para", _plain(re.sub(r"^>\s*", "", s))))
        i += 1
    return blocks


def _title_of(blocks, default="肥鱼回答") -> str:
    for kind, val in blocks:
        if kind == "heading":
            return val[1][:60]
    for kind, val in blocks:
        if kind in ("para", "bullet") and val:
            return val[:40]
    return default


def _last_answer(chat_id: str) -> str:
    import bot

    with bot.HISTORY_LOCK:
        hist = list(bot.HISTORY.get(chat_id) or [])
    for msg in reversed(hist):
        if msg.get("role") != "assistant":
            continue
        t = CHART_BLOCK.sub("", str(msg.get("content") or "")).strip()
        if t and not t.startswith("⚠️"):
            return t
    return ""


# ---------- Word ----------

def build_word(blocks, title: str, path: str) -> None:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    doc = Document()
    for sec in doc.sections:
        sec.top_margin = Inches(1.0)
        sec.bottom_margin = Inches(1.0)
        sec.left_margin = Inches(1.1)
        sec.right_margin = Inches(1.1)

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    try:
        normal.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "微软雅黑")
    except Exception:
        pass

    h = doc.add_heading(title, level=0)
    for run in h.runs:
        run.font.color.rgb = RGBColor(0x1F, 0x23, 0x29)

    head_dup = bool(blocks) and blocks[0][0] == "heading" and blocks[0][1][1] == title
    for idx, (kind, val) in enumerate(blocks[:MAX_WORD_BLOCKS]):
        if idx == 0 and head_dup:
            continue
        if kind == "heading":
            lvl, txt = val
            hh = doc.add_heading(txt, level=min(max(lvl, 1), 3))
            for run in hh.runs:
                run.font.color.rgb = RGBColor(0x0B, 0x3C, 0x8C)
        elif kind == "bullet":
            doc.add_paragraph(val, style="List Bullet")
        elif kind == "number":
            doc.add_paragraph(val, style="List Number")
        elif kind == "code":
            p = doc.add_paragraph()
            run = p.add_run(val[:6000])
            run.font.name = "Consolas"
            run.font.size = Pt(9)
            try:
                run._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "微软雅黑")
            except Exception:
                pass
            p.paragraph_format.left_indent = Inches(0.2)
            p.paragraph_format.space_after = Pt(8)
            pPr = p._p.get_or_add_pPr()
            shd = OxmlElement("w:shd")
            shd.set(qn("w:fill"), "F5F6F7")
            pPr.append(shd)
        elif kind == "table":
            header, rows = val
            cols = min(len(header), 8)
            if cols == 0:
                continue
            t = doc.add_table(rows=1, cols=cols)
            t.style = "Table Grid"
            for i, cell in enumerate(t.rows[0].cells):
                cell.text = _plain(header[i]) if i < len(header) else ""
                for p in cell.paragraphs:
                    for r in p.runs:
                        r.font.bold = True
                        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
                tcPr = cell._tc.get_or_add_tcPr()
                shd = OxmlElement("w:shd")
                shd.set(qn("w:fill"), "3370FF")
                tcPr.append(shd)
            for row in rows[:200]:
                cells = t.add_row().cells
                for i in range(cols):
                    cells[i].text = _plain(row[i]) if i < len(row) else ""
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
        else:
            p = doc.add_paragraph(val)
            p.paragraph_format.space_after = Pt(6)
            p.paragraph_format.line_spacing = 1.25
    doc.save(path)


# ---------- PPT ----------

def _sections(blocks):
    out, cur = [], {"title": None, "items": [], "tables": []}
    for kind, val in blocks:
        if kind == "heading":
            lvl, txt = val
            if cur["title"] is not None or cur["items"] or cur["tables"]:
                out.append(cur)
            cur = {"title": txt, "items": [], "tables": []}
        elif kind == "table":
            cur["tables"].append(val)
        elif kind == "code":
            cur["items"].append("代码：" + val.strip().split("\n")[0][:70])
        elif val:
            cur["items"].append(val)
    if cur["title"] is not None or cur["items"] or cur["tables"]:
        out.append(cur)
    return out


def build_ppt(blocks, title: str, path: str) -> None:
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import PP_ALIGN
    from pptx.oxml.ns import qn
    from pptx.util import Inches, Pt

    INK = RGBColor(0x1F, 0x23, 0x29)
    BLUE = RGBColor(0x33, 0x70, 0xFF)
    DEEP = RGBColor(0x0B, 0x1F, 0x4B)
    GREY = RGBColor(0x64, 0x6A, 0x73)

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]
    W, H = prs.slide_width, prs.slide_height

    def _font(run, size, color, bold=False):
        run.font.size = Pt(size)
        run.font.color.rgb = color
        run.font.bold = bold
        run.font.name = "微软雅黑"
        try:
            rPr = run._r.get_or_add_rPr()
            ea = rPr.find(qn("a:ea"))
            if ea is None:
                ea = rPr.makeelement(qn("a:ea"), {})
                rPr.append(ea)
            ea.set("typeface", "微软雅黑")
        except Exception:
            pass

    # 封面
    s = prs.slides.add_slide(blank)
    bg = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, W, H)
    bg.fill.solid()
    bg.fill.fore_color.rgb = DEEP
    bg.line.fill.background()
    bar = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.9), Inches(2.35), Inches(0.9), Inches(0.09))
    bar.fill.solid()
    bar.fill.fore_color.rgb = BLUE
    bar.line.fill.background()
    tb = s.shapes.add_textbox(Inches(0.9), Inches(2.6), Inches(11.2), Inches(1.9))
    tf = tb.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    r = p.add_run()
    r.text = title
    _font(r, 40, RGBColor(0xFF, 0xFF, 0xFF), bold=True)
    sub = s.shapes.add_textbox(Inches(0.9), Inches(4.6), Inches(11.2), Inches(0.8))
    p2 = sub.text_frame.paragraphs[0]
    r2 = p2.add_run()
    r2.text = time.strftime("%Y-%m-%d") + " · 肥鱼机器人整理"
    _font(r2, 16, RGBColor(0xC9, 0xD4, 0xEA))

    sections = _sections(blocks)
    # 第一节只有标题时，视为全文标题，不单独成页
    if sections and sections[0]["title"] and not sections[0]["items"] and not sections[0]["tables"]:
        sections = sections[1:]

    def _content_slide(head, items):
        sl = prs.slides.add_slide(blank)
        top = sl.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.7), Inches(0.75), Inches(0.12), Inches(0.55))
        top.fill.solid()
        top.fill.fore_color.rgb = BLUE
        top.line.fill.background()
        t = sl.shapes.add_textbox(Inches(1.0), Inches(0.62), Inches(11.6), Inches(0.8))
        tf = t.text_frame
        tf.word_wrap = True
        r = tf.paragraphs[0].add_run()
        r.text = head[:48]
        _font(r, 28, INK, bold=True)
        box = sl.shapes.add_textbox(Inches(1.0), Inches(1.65), Inches(11.4), Inches(5.3))
        tf = box.text_frame
        tf.word_wrap = True
        for idx, item in enumerate(items[:MAX_PPT_ITEMS]):
            p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
            p.space_after = Pt(12)
            dot = p.add_run()
            dot.text = "▪ "
            _font(dot, 18, BLUE, bold=True)
            r = p.add_run()
            r.text = item[:90]
            _font(r, 18, INK)
        return sl

    def _table_slide(head, header, rows):
        sl = prs.slides.add_slide(blank)
        t = sl.shapes.add_textbox(Inches(0.8), Inches(0.6), Inches(11.8), Inches(0.8))
        tf = t.text_frame
        r = tf.paragraphs[0].add_run()
        r.text = head[:48]
        _font(r, 26, INK, bold=True)
        cols = min(len(header), 6)
        body = rows[:9]
        shape = sl.shapes.add_table(len(body) + 1, cols, Inches(0.8), Inches(1.6), Inches(11.7), Inches(0.5) * (len(body) + 1))
        table = shape.table
        for j in range(cols):
            cell = table.cell(0, j)
            cell.text = _plain(header[j])[:30] if j < len(header) else ""
            for p in cell.text_frame.paragraphs:
                for run in p.runs:
                    _font(run, 14, RGBColor(0xFF, 0xFF, 0xFF), bold=True)
        for i, row in enumerate(body, 1):
            for j in range(cols):
                cell = table.cell(i, j)
                cell.text = _plain(row[j])[:60] if j < len(row) else ""
                for p in cell.text_frame.paragraphs:
                    for run in p.runs:
                        _font(run, 12, INK)
        return sl

    for sec in sections:
        if len(prs.slides) >= MAX_PPT_SLIDES:
            break
        head = sec["title"] or title
        items = sec["items"] or []
        if items:
            for start in range(0, len(items), MAX_PPT_ITEMS):
                if len(prs.slides) >= MAX_PPT_SLIDES:
                    break
                chunk = items[start:start + MAX_PPT_ITEMS]
                _content_slide(head if start == 0 else head + "（续）", chunk)
        for header, rows in sec["tables"]:
            if len(prs.slides) >= MAX_PPT_SLIDES:
                break
            _table_slide(head + " · 数据", header, rows)
        if not items and not sec["tables"]:
            _content_slide(head, ["（本节无正文）"])

    prs.save(path)


# ---------- 对外 ----------

def export(chat_id: str, kind: str) -> str:
    text = _last_answer(chat_id)
    if not text:
        return "没有可导出的回答。先让我答一条，再说「导出Word」或「做成PPT」。"
    blocks = parse_blocks(text)
    if not blocks:
        return "上一条回答没有可排版的内容。"
    title = _title_of(blocks)
    ext = "docx" if kind == "word" else "pptx"
    name = f"肥鱼{'文档' if kind == 'word' else '演示'}_{time.strftime('%m%d_%H%M')}.{ext}"
    fd, path = tempfile.mkstemp(suffix="." + ext, prefix="feiyu_office_")
    os.close(fd)
    try:
        if kind == "word":
            build_word(blocks, title, path)
        else:
            build_ppt(blocks, title, path)
        key = _upload_file(path, name)
        if not key:
            return "文件生成了，但上传失败，看下 bot.log。"
        if not _send_file(chat_id, key):
            return "文件传上去了，但发送失败，看下 bot.log。"
        size = os.path.getsize(path) // 1024
        return f"已生成：{name}（{len(blocks)} 段内容，{size}KB）"
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
