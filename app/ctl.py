# -*- coding: utf-8 -*-
"""打断当前回答：新消息一来，就把上一条正在跑的任务停掉。

之前同一会话是加锁串行的——新消息只能在锁外面干等，模型思考几十秒也停不下来。
现在换一种次序：
1. 新消息进门先登记自己的"中断信号"，并把上一个信号 set() 掉
2. 正在跑的流式循环每 0.4 秒查一次信号，置位就关掉连接、抛 Interrupted
3. 旧任务退出释放锁，新消息立刻接上
"""
from __future__ import annotations

import threading

_LOCK = threading.Lock()
_EVENTS: dict = {}


class Interrupted(Exception):
    """回答被新消息打断。不是错误，走静默收尾。"""


def begin(chat_id: str) -> threading.Event:
    """新消息进来：打断旧的，登记新的。"""
    with _LOCK:
        old = _EVENTS.get(chat_id)
        if old is not None:
            old.set()
        ev = threading.Event()
        _EVENTS[chat_id] = ev
        return ev


def end(chat_id: str, ev: threading.Event) -> None:
    with _LOCK:
        if _EVENTS.get(chat_id) is ev:
            _EVENTS.pop(chat_id, None)


def current(chat_id: str):
    with _LOCK:
        return _EVENTS.get(chat_id)


def stopped(chat_id: str) -> bool:
    ev = current(chat_id)
    return bool(ev is not None and ev.is_set())


def stop_now(chat_id: str) -> bool:
    """只打断、不登记新事件（用户发了"停"）。返回是否真的打断了东西。"""
    with _LOCK:
        ev = _EVENTS.get(chat_id)
        if ev is None:
            return False
        was = not ev.is_set()
        ev.set()
        return was
