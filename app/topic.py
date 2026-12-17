# -*- coding: utf-8 -*-
"""话题切换清理：连续几轮都在聊新话题，就把旧话题的历史删掉。

卡顿不是因为内存，是因为上下文太长——每次回答模型都要把几十轮重新读一遍。
这里用字符 bigram 相似度判话题，不调模型、不花钱：
- 当前话和最近 3 条用户消息都不像，算一次"新话题"
- 历史至少 12 轮（24 条消息）后才考虑清理，连续 5 次新话题才删更早历史
  （以前 4 轮就删，用户切换几次话题后旧上下文突然没了，像失忆）
- "继续/然后/展开"这类话直接视为延续，不触发
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("feiyu.topic")

_STATE: dict = {}
SIM_THRESHOLD = 0.10
STREAK_TO_TRIM = 5
MIN_HISTORY_TO_TRIM = 24
_CONT = re.compile(r"^(继续|接着|然后|再说|还有|好的|好|嗯|对|是的|可以|展开|详细点|再来|继续讲|往下)")


def reset(chat_id: str) -> None:
    """清空某会话的话题基线（/clear、内存管家回收时调用）。"""
    _STATE.pop(chat_id, None)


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
        if len(hist) < MIN_HISTORY_TO_TRIM:
            return 0
        users = [str(m.get("content") or "") for m in hist if m.get("role") == "user"][-3:]
        st = _STATE.setdefault(chat_id, {"streak": 0, "anchor": None, "base_users": None})
        # 新话题期间不能拿“刚聊的新话题”当旧基线，否则同一话题聊到第 2 句就被判成
        # 相似命中，streak 永远到不了 5。基线固定为新话题开始前的最近几条用户消息。
        base = st.get("base_users") if st.get("streak") else None
        base = base or users
        sim = max((_sim(t, u) for u in base), default=0.0)
        if sim < SIM_THRESHOLD:
            if not st.get("streak"):
                st["base_users"] = list(base)
                st["anchor"] = hist[-1] if hist else None  # 用对象引用做锚点，防止 bot.ask_llm 截断导致下标错位
            st["streak"] = int(st.get("streak") or 0) + 1
        else:
            # 又聊回旧话题：放弃本次切换，下条重新取基线
            st["streak"] = 0
            st["anchor"] = None
            st["base_users"] = None
        if st.get("streak", 0) >= STREAK_TO_TRIM:
            anchor = st.get("anchor")
            cut = 0
            if anchor is not None:
                for i, m in enumerate(hist):
                    if m is anchor:
                        cut = i + 1
                        break
            _STATE.pop(chat_id, None)
            if 0 < cut < len(hist):
                removed_msgs = hist[:cut]
                try:
                    from . import state as _state

                    _state.compact_history(chat_id, removed_msgs)
                except Exception as exc:
                    log.warning("压缩旧对话摘要失败（不影响回答）: %s", exc)
                del hist[:cut]
                log.info("话题切换：清掉前 %d 条旧对话并压缩成摘要（会话 %s）", cut, chat_id[-6:])
                return cut
    return 0
