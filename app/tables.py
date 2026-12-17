# -*- coding: utf-8 -*-
"""表格文件处理：用户发来 xlsx / csv，机器人读出来、给出结构摘要，并把数据带进对话。

设计边界（避免长成第二个屎山）：
- 只用已装的 openpyxl / csv 标准库，不引入新依赖、不接 lark-cli（那个要人工登录）
- 只读不写：不在服务器上改用户的表，也不上传新表
- 大小和行数硬上限，读不完就截断并明确告知
- 数据写进对话历史，所以"这个表有什么问题"能接着问
"""

import csv
import io
import json
import logging
import os
import re
import tempfile
import time

from . import config

log = logging.getLogger("feiyu.tables")

MAX_BYTES = 10 * 1024 * 1024   # 飞书文件上限 30MB，这里留余量
MAX_ROWS = 200                 # 每个工作表最多带 200 行进上下文
MAX_SHEETS = 3                 # 最多读前 3 个工作表
MAX_COLS = 30

XLSX_EXT = ("xlsx", "xlsm")
CSV_EXT = ("csv", "txt")


def _download(message_id: str, file_key: str):
    import bot
    from lark_oapi.api.im.v1 import GetMessageResourceRequest

    req = (
        GetMessageResourceRequest.builder()
        .message_id(message_id)
        .file_key(file_key)
        .type("file")
        .build()
    )
    resp = bot.feishu_client.im.v1.message_resource.get(req)
    if not resp.success():
        log.warning("表格文件下载失败 code=%s msg=%s", resp.code, resp.msg)
        return None
    f = getattr(resp, "file", None)
    if not f:
        return None
    try:
        return f.read()
    finally:
        try:
            f.close()
        except Exception:
            pass


def _cell(v) -> str:
    if v is None:
        return ""
    s = str(v)
    return s.replace("\t", " ").replace("\n", " ")[:80]


def _sheet_to_text(ws, limit_rows: int = MAX_ROWS):
    rows = []
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i >= limit_rows:
            break
        rows.append("\t".join(_cell(v) for v in row[:MAX_COLS]))
    return "\n".join(rows), len(rows)


def _parse_xlsx(raw: bytes):
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    parts, briefs = [], []
    try:
        names = wb.sheetnames[:MAX_SHEETS]
        for name in names:
            ws = wb[name]
            try:
                ws.reset_dimensions()
            except Exception:
                pass
            text, n = _sheet_to_text(ws)
            try:
                total_rows = ws.max_row or n
                total_cols = ws.max_column or 0
            except Exception:
                total_rows, total_cols = n, 0
            head = text.split("\n", 1)[0][:120] if text else ""
            briefs.append(f"· {name}：约 {total_rows} 行 × {total_cols} 列")
            parts.append(f"### 工作表「{name}」（前 {n} 行）\n{text}")
        if len(wb.sheetnames) > MAX_SHEETS:
            briefs.append(f"（另有 {len(wb.sheetnames) - MAX_SHEETS} 个工作表未读）")
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return "\n\n".join(parts), briefs


def _parse_csv(raw: bytes):
    text = raw.decode("utf-8", "replace")
    reader = csv.reader(io.StringIO(text))
    rows = []
    for i, row in enumerate(reader):
        if i >= MAX_ROWS:
            break
        rows.append("\t".join(_cell(v) for v in row[:MAX_COLS]))
    body = "\n".join(rows)
    return f"### CSV 内容（前 {len(rows)} 行）\n{body}", [f"· CSV：前 {len(rows)} 行 × 最多 {MAX_COLS} 列"]


def try_handle(data) -> bool:
    """是表格文件就自己处理并返回 True；不是则返回 False。"""
    if not config.features().get("sheets", True):
        return False

    event = getattr(data, "event", None)
    message = getattr(event, "message", None)
    sender = getattr(event, "sender", None)
    if message is None or getattr(message, "message_type", "") != "file":
        return False
    try:
        if getattr(sender, "sender_type", "") == "app":
            return True
    except Exception:
        pass

    import bot

    message_id = getattr(message, "message_id", "")
    try:
        content = json.loads(getattr(message, "content", "") or "{}")
    except Exception:
        content = {}
    file_name = str(content.get("file_name") or "")
    file_key = str(content.get("file_key") or "")
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""

    if ext not in XLSX_EXT + CSV_EXT:
        bot.reply_text(
            message_id,
            f"这个文件（{file_name or '未命名'}）不是表格。我现在能读 .xlsx / .csv。",
        )
        return True
    if not file_key:
        bot.reply_text(message_id, "这个文件我拿不到内容，麻烦重发一次。")
        return True

    raw = _download(message_id, file_key)
    if not raw:
        bot.reply_text(message_id, "文件下载失败，可以重发一次。")
        return True
    if len(raw) > MAX_BYTES:
        bot.reply_text(message_id, f"文件有点大（{len(raw)//1024//1024}MB），先压到 10MB 以内。")
        return True

    try:
        if ext in CSV_EXT:
            data_text, briefs = _parse_csv(raw)
        else:
            data_text, briefs = _parse_xlsx(raw)
    except Exception as exc:
        log.error("表格解析失败: %s", exc)
        bot.reply_text(
            message_id,
            "这个表我没读开（可能是加密的、或者用了老 .xls 格式）。另存成 .xlsx 再发一次。",
        )
        return True

    summary = "表格读到了：\n" + "\n".join(briefs) + "\n\n可以直接问我里面的数据，比如「哪一列异常」「按月份汇总」。"
    bot.reply_text(message_id, summary[:2000])

    # 带进对话历史，后续追问才有据可依
    try:
        chat_id = getattr(message, "chat_id", "") or ""
        with bot.HISTORY_LOCK:
            h = bot.HISTORY.setdefault(chat_id, [])
            h.append({"role": "user", "content": f"[用户上传了表格 {file_name}]\n以下是我读到的内容：\n{data_text[:12000]}"})
            h.append({"role": "assistant", "content": summary[:500]})
            del h[: max(0, len(h) - 40)]
    except Exception as exc:
        log.warning("表格内容写入历史失败（不影响本次回复）: %s", exc)
    log.info("表格已读取：%s（%d 字节）", file_name, len(raw))
    return True


# ---------- 导出：把上一条回答里的 Markdown 表格变成 xlsx ----------

_SEP = re.compile(r"^\|?[\s:|-]+\|[\s:|-]*$")
_CHART_BLOCK = re.compile(r"```chart[\s\S]*?```", re.I)
MAX_EXPORT_TABLES = 5
MAX_EXPORT_ROWS = 1000


def _row_cells(line: str):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def parse_md_tables(text: str):
    """切出所有 Markdown 表格，返回 [(表头, [[行], ...]), ...]。"""
    lines = str(text or "").split("\n")
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("|") and i + 1 < len(lines) and _SEP.match(lines[i + 1].strip()):
            header, rows, j = _row_cells(line), [], i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                cells = _row_cells(lines[j])
                if cells and any(cells):
                    rows.append(cells)
                j += 1
            if header and rows:
                out.append((header, rows))
            i = j
            continue
        i += 1
    return out


def _num(v):
    s = str(v or "").strip()
    body = s.lstrip("-")
    if re.fullmatch(r"-?\d{1,15}", s) and not (len(body) > 1 and body.startswith("0")):
        return int(s)
    if re.fullmatch(r"-?\d{1,15}\.\d{1,6}", s):
        return float(s)
    return s


def build_xlsx(tables, path: str) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)
    head_fill = PatternFill("solid", fgColor="3370FF")
    head_font = Font(bold=True, color="FFFFFF", size=11)
    thin = Side(style="thin", color="DEE0E3")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for idx, (header, rows) in enumerate(tables[:MAX_EXPORT_TABLES], 1):
        ws = wb.create_sheet(title=f"表{idx}" if len(tables) > 1 else "表格")
        ws.append([str(h or "")[:60] for h in header[:30]])
        for c in ws[1]:
            c.fill, c.font, c.border = head_fill, head_font, border
            c.alignment = Alignment(horizontal="center", vertical="center")
        for r in rows[:MAX_EXPORT_ROWS]:
            ws.append([_num(str(v)[:200]) for v in r[:30]])
        for row in ws.iter_rows(min_row=2, max_col=ws.max_column):
            for c in row:
                c.border = border
                c.alignment = Alignment(vertical="center", wrap_text=True)
                if isinstance(c.value, int):
                    c.number_format = "0"
                elif isinstance(c.value, float):
                    c.number_format = "0.00"

        # 表格可读性：冻结表头、筛选、隔行底色、打印铺满一页宽
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        ws.sheet_view.showGridLines = False
        ws.row_dimensions[1].height = 24
        ws.sheet_properties.tabColor = "3370FF"
        zebra = PatternFill("solid", fgColor="F5F8FF")
        for r_idx, row in enumerate(ws.iter_rows(min_row=2, max_col=ws.max_column), start=2):
            if r_idx % 2 == 0:
                for c in row:
                    c.fill = zebra
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        try:
            ws.sheet_properties.pageSetUpPr.fitToPage = True
        except Exception:
            pass
        ws.print_title_rows = "1:1"
        for col in range(1, ws.max_column + 1):
            width = max(
                (len(str(ws.cell(row=r, column=col).value or "")) for r in range(1, min(ws.max_row, 200) + 1)),
                default=6,
            )
            ws.column_dimensions[get_column_letter(col)].width = min(max(8, width * 1.6 + 4), 42)
    wb.save(path)


def _upload_file(path: str, name: str):
    import bot
    from lark_oapi.api.im.v1 import CreateFileRequest, CreateFileRequestBody

    f = open(path, "rb")
    try:
        body = (
            CreateFileRequestBody.builder()
            .file_type("stream")
            .file_name(name)
            .file(f)
            .build()
        )
        req = CreateFileRequest.builder().request_body(body).build()
        resp = bot.feishu_client.im.v1.file.create(req)
    finally:
        f.close()
    if not resp.success():
        log.warning("文件上传失败 code=%s msg=%s", resp.code, resp.msg)
        return None
    return resp.data.file_key


def _send_file(chat_id: str, file_key: str) -> bool:
    import bot
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    body = (
        CreateMessageRequestBody.builder()
        .receive_id(chat_id)
        .msg_type("file")
        .content(json.dumps({"file_key": file_key}))
        .build()
    )
    req = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    resp = bot.feishu_client.im.v1.message.create(req)
    if not resp.success():
        log.warning("文件消息发送失败 code=%s msg=%s", resp.code, resp.msg)
        return False
    return True


def export_last(chat_id: str, text: str = "") -> str:
    """把最近一条带表格的回答导出成 xlsx；传入 text 时直接导出这段内容。"""
    import bot

    source = str(text or "").strip()
    tables = []
    if source:
        tables = parse_md_tables(source)
        if not tables:
            return "这次生成的内容里没有 Markdown 表格，没法直接出 Excel。"
    else:
        with bot.HISTORY_LOCK:
            hist = list(bot.HISTORY.get(chat_id) or [])
        for msg in reversed(hist):
            if msg.get("role") != "assistant":
                continue
            text0 = _CHART_BLOCK.sub("", str(msg.get("content") or ""))
            found = parse_md_tables(text0)
            if found:
                tables = found
                break

    if not tables:
        return "上一条回答里没有表格。先让它用表格列出来，再说「导出表格」。"
    if len(tables) > MAX_EXPORT_TABLES:
        log.info("共 %d 张表，只导出前 %d 张", len(tables), MAX_EXPORT_TABLES)

    name = f"肥鱼表格_{time.strftime('%m%d_%H%M')}.xlsx"
    fd, path = tempfile.mkstemp(suffix=".xlsx", prefix="feiyu_export_")
    os.close(fd)
    try:
        build_xlsx(tables, path)
        key = _upload_file(path, name)
        if not key:
            return "表格生成了，但上传失败，看下 bot.log。"
        if not _send_file(chat_id, key):
            return "表格传上去了，但发送失败，看下 bot.log。"
        rows = sum(len(r) for _, r in tables[:MAX_EXPORT_TABLES])
        return f"已导出 {min(len(tables), MAX_EXPORT_TABLES)} 张表、共 {rows} 行：{name}"
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
