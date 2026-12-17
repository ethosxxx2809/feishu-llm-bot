# -*- coding: utf-8 -*-
"""内存管家：定期回收闲置会话历史，防止长期运行越吃越多。

规则（对个人自用足够，不过度设计）：
- 闲置超过 24 小时的会话历史清空（长期记忆在 SQLite 里，不受影响）
- 会话数超过 80 个时，淘汰最久没说话的
- 单个会话超过 30 万字时，从最早的消息往回压到 20 万字
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("feiyu.house")

_LOCK = threading.Lock()
_LAST: dict = {}
IDLE_SECONDS = 24 * 3600
MAX_CHATS = 80
MAX_CHARS = 300_000
KEEP_CHARS = 200_000
INTERVAL = 1800


def touch(chat_id: str) -> None:
    if chat_id:
        with _LOCK:
            _LAST[chat_id] = time.time()


def sweep() -> int:
    import bot

    now = time.time()
    removed = 0
    removed_ids = []
    with bot.HISTORY_LOCK:
        for cid in list(bot.HISTORY):
            if now - _LAST.get(cid, 0) > IDLE_SECONDS:
                bot.HISTORY.pop(cid, None)
                removed += 1
                removed_ids.append(cid)
        if len(bot.HISTORY) > MAX_CHATS:
            olds = sorted(bot.HISTORY, key=lambda c: _LAST.get(c, 0))[: len(bot.HISTORY) - MAX_CHATS]
            for cid in olds:
                bot.HISTORY.pop(cid, None)
                removed += 1
                removed_ids.append(cid)
        for cid, hist in list(bot.HISTORY.items()):
            total = sum(len(str(m.get("content") or "")) for m in hist)
            if total > MAX_CHARS:
                while hist and sum(len(str(m.get("content") or "")) for m in hist) > KEEP_CHARS:
                    hist.pop(0)
                log.info("内存管家：会话 %s 历史过长，压到 %d 条", cid[-6:], len(hist))
    if removed_ids:
        try:
            from . import state as _state, topic as _topic

            for cid in removed_ids:
                _state.clear_summary(cid)
                _topic.reset(cid)
        except Exception:
            pass
    with _LOCK:
        for cid in list(_LAST):
            if cid not in bot.HISTORY and now - _LAST.get(cid, 0) > IDLE_SECONDS:
                _LAST.pop(cid, None)
    if removed:
        log.info("内存管家：回收 %d 个闲置会话历史", removed)
    return removed


def _loop() -> None:
    while True:
        time.sleep(INTERVAL)
        try:
            sweep()
        except Exception as exc:
            log.warning("内存管家异常: %s", exc)


def start() -> None:
    threading.Thread(target=_loop, name="housekeeper", daemon=True).start()
    log.info("内存管家已启动（闲置 %dh 回收，会话上限 %d）", IDLE_SECONDS // 3600, MAX_CHATS)
