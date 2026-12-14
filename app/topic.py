# -*- coding: utf-8 -*-
"""话题切换清理：连续几轮都在聊新话题，就把旧话题的历史删掉。

卡顿不是因为内存，是因为上下文太长——每次回答模型都要把几十轮重新读一遍。
这里用字符 bigram 相似度判话题，不调模型、不花钱：
- 当前话和最近 3 条用户消息都不像，算一次"新话题"
- 连续 4 次新话题，就把更早的历史删掉，只留这几轮
- "继续/然后/展开"这类话直接视为延续，不触发
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("feiyu.topic")

_STATE: dict = {}
SIM_THRESHOLD = 0.10
STREAK_TO_TRIM = 4
_CONT = re.compile(r"^(继续|接着|然后|再说|还有|好的|好|嗯|对|是的|可以|展开|详细点|再来|继续讲|往下)")


def _bigrams(s: str) -> set:
    s = re.sub(r"\s+", "", str(s or ""))
    if len(s) < 2:
        return set(s)
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _sim(a: str, b: str) -> float:
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


def maybe_trim(chat_id: str, text: str) -> int:
    """返回删掉的条数。只动内存历史，不碰长期记忆。"""
    import bot

    t = str(text or "").strip()
    if not t:
        return 0
    if _CONT.match(t):
        _STATE.pop(chat_id, None)
        return 0

    with bot.HISTORY_LOCK:
        hist = bot.HISTORY.get(chat_id) or []
        if len(hist) < 8:
            return 0
        users = [str(m.get("content") or "") for m in hist if m.get("role") == "user"][-3:]
        sim = max((_sim(t, u) for u in users), default=0.0)
        st = _STATE.setdefault(chat_id, {"streak": 0, "start": 0})
        if sim < SIM_THRESHOLD:
            st["streak"] += 1
            if st["streak"] == 1:
                st["start"] = len(hist)  # 新话题从这条历史末尾开始
        else:
            st["streak"] = 0
            st["start"] = 0
        if st["streak"] >= STREAK_TO_TRIM and 0 < st["start"] <= len(hist):
            removed = st["start"]
            del hist[:removed]
            st["streak"] = 0
            st["start"] = 0
            log.info("话题切换：清掉前 %d 条旧对话（会话 %s）", removed, chat_id[-6:])
            return removed
    return 0
