import re
# -*- coding: utf-8 -*-
"""思考进度卡：让用户看得见"它在跑"，而不是干等。

做法：
- 收到消息 1.2 秒还没回复，就先回一张卡片「⏳ 正在思考 1.2 秒」
- 之后每 0.9 秒原地更新已等秒数（同一条消息，不刷屏）
- 模型答完，同一张卡更新成完整答案 + 「⏱ 用时 X.X 秒 · 模型名」

全部在扩展层完成，bot.py 不动。卡片 API 任何一步失败都静默放弃，
自动退回原来的纯文本回复，不影响能不能答。
"""

import json
import logging
import threading
import time

log = logging.getLogger("feiyu.progress")

# user_message_id -> Progress（同一时刻同一会话只有一个在跑）
_ACTIVE: dict = {}
# chat_id -> Progress：流式输出时只知道会话，用它找到正在转的那张卡
_BY_CHAT: dict = {}
_LOCK = threading.Lock()


def _card(state_text: str, footer: str) -> dict:
    """极简卡：不带头图/标题，看起来就是聊天里的一条普通消息。"""
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": state_text}},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]},
        ],
    }


def _md_for_lark(s: str) -> str:
    """飞书 lark_md 的兼容处理：标题、列表、以及 LaTeX（飞书不渲染公式）。"""
    import re

    # LaTeX → 纯文本，否则用户看到的是满屏反斜杠和大括号
    s = re.sub(r"\$\$(.+?)\$\$", r"\1", s, flags=re.S)
    s = re.sub(r"\$(.+?)\$", r"\1", s, flags=re.S)
    s = re.sub(r"\\\[(.+?)\\\]", r"\1", s, flags=re.S)
    s = re.sub(r"\\\((.+?)\\\)", r"\1", s, flags=re.S)
    s = re.sub(r"\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}", r"\1/\2", s)
    s = re.sub(r"\\text\s*\{([^{}]*)\}", r"\1", s)
    s = s.replace("\\times", "×").replace("\\div", "÷").replace("\\cdot", "·")
    s = s.replace("\\left", "").replace("\\right", "")
    s = re.sub(r"\\[a-zA-Z]+", "", s)
    s = s.replace("\\{", "").replace("\\}", "").replace("{", "").replace("}", "")
    # 标题 / 列表
    s = re.sub(r"(?m)^#{1,6}\s*(.+?)\s*$", r"**\1**", s)
    s = re.sub(r"(?m)^\s*[-*]\s+", "• ", s)
    return s



def _table_element(header, rows):
    """把 markdown 表格转成飞书卡片的 table 组件。"""
    cols = []
    for idx, h in enumerate(header[:8]):
        cols.append(
            {
                "name": f"c{idx}",
                "display_name": (str(h) or f"列{idx+1}")[:24],
                "data_type": "text",
                "width": "auto",
            }
        )
    body = []
    for r in rows[:20]:
        item = {}
        for idx in range(len(cols)):
            item[f"c{idx}"] = (str(r[idx]) if idx < len(r) else "")[:200]
        body.append(item)
    return {
        "tag": "table",
        "page_size": 10,
        "row_height": "low",
        "header_style": {"bold": True, "background_style": "grey"},
        "columns": cols,
        "rows": body,
    }


def _elements_from_text(text: str):
    """按 markdown 表格切分：表格走 table 组件，其余走正文。"""
    import re as _re

    lines = str(text or "").split("\n")
    elements, buf = [], []

    def flush():
        if buf:
            s = "\n".join(buf).strip()
            if s:
                elements.append({"tag": "div", "text": {"tag": "lark_md", "content": s}})
            buf.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        is_head = line.strip().startswith("|") and i + 1 < len(lines)
        if is_head and _re.match(r"^\s*\|?[\s:|-]+\|[\s:|-]*$", lines[i + 1].strip()):
            header = [c.strip() for c in line.strip().strip("|").split("|")]
            rows, j = [], i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append([c.strip() for c in lines[j].strip().strip("|").split("|")])
                j += 1
            if header and rows:
                flush()
                elements.append(_table_element(header, rows))
                if len(rows) > 20 or len(header) > 8:
                    tip = []
                    if len(rows) > 20:
                        tip.append(f"共 {len(rows)} 行，卡片只显示前 20 行")
                    if len(header) > 8:
                        tip.append(f"共 {len(header)} 列，只显示前 8 列")
                    elements.append({"tag": "div", "text": {"tag": "plain_text", "content": "（" + "；".join(tip) + "）"}})
                i = j
                continue
        buf.append(line)
        i += 1
    flush()
    return elements or [{"tag": "div", "text": {"tag": "lark_md", "content": str(text or "")[:8000]}}]


# ---- 等待动画：转圈 + 跑马灯 + 阶段提示 ----
# 不用"假百分比"（模型没法报进度，编一个反而骗人），只给三种信号：
# ① 在动（转圈/灯在跑）② 等了多久 ③ 到哪一步了。用户能判断"还活着、快了"就够。
_SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_BAR_W = 10
_BAR_LIT = 3


def _spin(el: float) -> str:
    return _SPIN[int(el * 6) % len(_SPIN)]


def _marquee(el: float) -> str:
    """三格亮块在十格里跑，0.35 秒走一格，看起来像在"扫描"。"""
    pos = int(el / 0.35) % (_BAR_W + _BAR_LIT)
    cells = ["▱"] * _BAR_W
    for k in range(_BAR_LIT):
        i = (pos - k) % _BAR_W
        cells[i] = "▰"
    return "".join(cells)


def _stage(el: float, has_text: bool) -> str:
    if has_text:
        return "已开始输出"
    if el < 2.5:
        return "理解问题"
    if el < 6:
        return "组织答案"
    if el < 12:
        return "正在写"
    if el < 20:
        return "内容有点长，还在写"
    return "还在写，别走开"


def _secs(el: float) -> str:
    return f"{el:.0f} 秒" if el < 60 else f"{int(el // 60)} 分 {int(el % 60)} 秒"


class Progress:
    def __init__(self, chat_id: str, message_id: str):
        self.chat_id = chat_id
        self.message_id = message_id  # 用户那条消息，用来 reply 占位卡
        self.card_mid = None          # 占位卡片自己的 message_id
        self.card_at = None           # 占位卡出现的时间，用来保证最小展示时长
        self.t0 = time.time()
        self.done = False
        self.finished = False        # 已把占位卡改成最终答案；drop 时不要误删
        self.pending = None           # (text, meta)：先完成、卡还没发出去的竞态兜底
        self.lock = threading.RLock()
        self.thread = threading.Thread(target=self._run, daemon=True)

    # ---- 生命周期 ----
    def start(self) -> "Progress":
        self.thread.start()
        return self

    def _run(self):
        try:
            time.sleep(0.35)
            # 发占位卡这段放在锁里：reply 同时到达时，finish 会等卡发完再判断，
            # 避免"文本已回复、占位卡又冒出来"的双份消息
            with self.lock:
                if self.done:
                    return
                if not self._send_placeholder():
                    return
            while True:
                time.sleep(0.9)
                with self.lock:
                    if self.done:
                        return
                    streaming = getattr(self, "_streaming", False)
                    pend = getattr(self, "_pending_text", "")
                    # 正文已在流式刷新时，底部计时也要跟着走，否则一开始出字，
                    # "已等 N 秒"就冻在那里，看着像卡死
                    if streaming:
                        if not pend:
                            continue
                        if time.time() - getattr(self, "_last_tick", 0) < 2.0:
                            continue
                        self._last_tick = time.time()
                        self._update(self._stream_card(pend))
                        continue
                    # 更新也放在锁里：否则和 finish() 的收尾并发 patch，
                    # 慢的那个后到，会把答案又盖回"正在输入"
                    self._update(self._thinking_card())
        except Exception as exc:  # 进度卡挂了不影响回答
            log.warning("进度卡线程异常: %s", exc)

    # ---- 卡片内容 ----
    def _thinking_card(self) -> dict:
        el = time.time() - self.t0
        return _card(
            f"{_spin(el)} **正在想…**　{_marquee(el)}\n"
            f"<font color='grey'>{_stage(el, False)} · 已等 {_secs(el)}</font>",
            f"{self.meta()} · 接不上会自动换备用模型，不用重发",
        )

    def _stream_card(self, text: str) -> dict:
        """流式中的卡片：正文在上面长，底部一条状态行告诉用户还在动。"""
        el = time.time() - self.t0
        raw = str(text or "")
        try:
            from . import charts

            raw = charts.strip_partial(raw)
        except Exception:
            pass
        n = len(raw)
        if raw.strip():
            body = _md_for_lark(raw[:8000])
            foot = f"✍️ 正在写 · 已输出 {n} 字 · 已等 {_secs(el)}"
        else:
            body = f"{_spin(el)} **正在想…**　{_marquee(el)}"
            foot = f"{_stage(el, False)} · 已等 {_secs(el)}"
        return _card(body, foot)

    def _final_card(self, text: str, meta: str) -> dict:
        el = time.time() - self.t0
        raw = _md_for_lark(str(text or "（这次没有拿到回答）")[:8000])
        elements = _elements_from_text(raw)
        foot = f"⏱ 用时 {el:.1f} 秒" + (f" · {meta}" if meta else "")
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": foot}]})
        return {"config": {"wide_screen_mode": True, "update_multi": True}, "elements": elements}

    # ---- 发送与更新 ----
    def _send_placeholder(self) -> bool:
        import bot
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        body = (
            CreateMessageRequestBody.builder()
            .receive_id(self.chat_id)
            .msg_type("interactive")
            .content(json.dumps(self._thinking_card(), ensure_ascii=False))
            .build()
        )
        req = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
        resp = bot.feishu_client.im.v1.message.create(req)
        if not resp.success():
            log.warning("占位卡发送失败 code=%s msg=%s", resp.code, resp.msg)
            return False
        try:
            with self.lock:
                self.card_mid = resp.data.message_id
                self.card_at = time.time()
                pend = getattr(self, "_pending_text", "")
        except Exception:
            return False
        # 卡片 0.6 秒才建好，流式内容往往先到了：不补这一下，卡会一直停在"正在输入"
        if pend:
            try:
                self._update(self._stream_card(pend))
            except Exception:
                pass
        return True

    def _update(self, payload: dict) -> bool:
        import bot
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        with self.lock:
            mid = self.card_mid
        if not mid:
            return False
        body = (
            PatchMessageRequestBody.builder()
            .content(json.dumps(payload, ensure_ascii=False))
            .build()
        )
        req = PatchMessageRequest.builder().message_id(mid).request_body(body).build()
        resp = bot.feishu_client.im.v1.message.patch(req)
        if not resp.success():
            log.warning("进度卡更新失败 code=%s msg=%s", resp.code, resp.msg)
            return False
        return True

    def stream(self, text: str) -> None:
        """流式增量：边生成边刷新卡片。

        刷新放后台线程：patch 是一次 HTTP 请求，同步做会把读取流的循环卡住。
        这里只记最新文本，由后台线程去发；限频用"上次开始刷新的时间"判断，
        不用布尔锁——某一次刷新失败也不会把后续刷新永久卡死。
        """
        with self.lock:
            if self.done:
                return
            self._pending_text = str(text or "")
            self._streaming = True   # 有内容在动，就不用再刷"已等 N 秒"
            now = time.time()
            if now - getattr(self, "_last_flush", 0) < 0.85:
                return
            self._last_flush = now
            ver = getattr(self, "_ver", 0)
        threading.Thread(target=self._flush_stream, args=(ver,), daemon=True).start()

    def _flush_stream(self, ver: int) -> None:
        try:
            with self.lock:
                if self.done or getattr(self, "_ver", 0) != ver:
                    return
                text = getattr(self, "_pending_text", "")
                mid = self.card_mid
            if not mid or not text:
                return
            self._update(self._stream_card(text))
        except Exception:
            pass

    def finish(self, text: str, meta: str) -> bool:
        """把卡更新成答案。占位卡还没发出去就返回 False，交回普通文本回复。"""
        with self.lock:
            self.done = True
            self._ver = getattr(self, "_ver", 0) + 1
            self.pending = (text, meta)
            has_card = self.card_mid is not None
            shown = (time.time() - self.card_at) if self.card_at else 0.0
        if not has_card:
            return False
        # 别再为了"看得见动画"硬拖时间：回答多快就多快，只留 0.15s 防闪
        if shown < 0.15:
            time.sleep(0.15 - shown)
        ok = self._update(self._final_card(text, meta))
        if ok:
            with self.lock:
                self.finished = True
        return ok

    # ---- 给 reply_text 用 ----
    def meta(self) -> str:
        try:
            from . import commands, store

            st = store.get(self.chat_id)
            mid = st.get("model")
            base = commands._label(mid) if mid else "默认模型"
            mode = st.get("mode") or "normal"
            return base + {"think": " · 🧠 思考", "collab": " · 🧩 协同", "fast": " · ⚡ 速度"}.get(mode, "")
        except Exception:
            return "模型"


    def cancel(self) -> None:
        with self.lock:
            self.done = True

    def discard(self) -> None:
        """收掉没被 reply_text 消费的占位卡。

        画图确认卡、菜单卡等分支直接走 convs.send_card，不经过 bot.reply_text；
        如果占位卡这时已经发出来，用户就会看到一张永远停在「正在想…」的卡。
        优先撤回占位卡（对话里只剩真正的回复），撤回失败再改成一句短提示。
        """
        with self.lock:
            self.done = True
            self._ver = getattr(self, "_ver", 0) + 1
            mid = self.card_mid
            finished = self.finished
        if finished or not mid:
            return
        try:
            import bot
            from lark_oapi.api.im.v1 import DeleteMessageRequest

            req = DeleteMessageRequest.builder().message_id(mid).build()
            resp = bot.feishu_client.im.v1.message.delete(req)
            if resp.success():
                return
            log.warning("占位卡撤回失败 code=%s msg=%s", resp.code, resp.msg)
        except Exception as exc:
            log.warning("占位卡撤回异常: %s", exc)
        try:
            self._update(_card("✅ 已处理，结果见下方消息。", self.meta()))
        except Exception:
            pass


def begin(chat_id: str, message_id: str):
    """开始计时并返回 Progress；同一 message_id 重复调用只保留一个。"""
    if not chat_id or not message_id:
        return None
    with _LOCK:
        old = _ACTIVE.pop(message_id, None)
        if old is not None:
            old.cancel()
        prog = Progress(chat_id, message_id)
        _ACTIVE[message_id] = prog
        _BY_CHAT[chat_id] = prog
    return prog.start()


def take(message_id: str):
    """取走（并从活动表移除）对应 Progress；没有则返回 None。"""
    with _LOCK:
        prog = _ACTIVE.pop(message_id, None)
        if prog is not None and _BY_CHAT.get(prog.chat_id) is prog:
            _BY_CHAT.pop(prog.chat_id, None)
        return prog


def stop_chat(chat_id: str, note: str = "⏹ 已停止。") -> bool:
    """打断后收尾：把该会话还亮着的进度卡改成一句"已停止"。"""
    with _LOCK:
        prog = _BY_CHAT.pop(chat_id, None)
    if prog is None:
        return False
    try:
        prog.finish(note, "")
    except Exception:
        pass
    return True


def update_stream(chat_id: str, text: str) -> None:
    """路由层流式输出时调用：把已生成的片段刷到该会话的进度卡上。"""
    if not chat_id:
        return
    prog = _BY_CHAT.get(chat_id)
    if prog is None:
        return
    try:
        prog.stream(text)
    except Exception:
        pass


def drop(chat_id: str, prog) -> None:
    """handle_message 结束时的兜底：没被 reply 消费就收掉，避免占位卡一直停在“正在想”。"""
    if prog is None:
        return
    with _LOCK:
        if _ACTIVE.get(prog.message_id) is prog:
            _ACTIVE.pop(prog.message_id, None)
        if _BY_CHAT.get(chat_id) is prog:
            _BY_CHAT.pop(chat_id, None)
    prog.discard()
