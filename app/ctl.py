# -*- coding: utf-8 -*-
"""打断当前回答：新消息一来，就把上一条正在跑的任务停掉。

之前同一会话是加锁串行的——新消息只能在锁外面干等，模型思考几十秒也停不下来。
现在换一种次序：
1. 新消息进门先登记自己的"中断信号"，并把上一个信号 set() 掉
2. 正在跑的流式循环每 0.4 秒查一次自己这轮绑定的信号，置位就关掉连接、抛 Interrupted
3. 旧任务退出释放锁，新消息立刻接上

注意：每轮 worker 线程用 thread-local 绑定自己那一轮的 Event。不能查 _EVENTS 里的
“当前事件”——新消息 begin() 后它已经换成新事件，旧回答永远看不到自己被 set()。
"""
from __future__ import annotations

import threading

_LOCK = threading.Lock()
_EVENTS: dict = {}
_LOCAL = threading.local()


class Interrupted(BaseException):
    """回答被新消息打断。不是错误，走静默收尾。

    继承 BaseException 而不是 Exception：各层（router / bot.ask_llm / 任务分流）
    都有一堆 except Exception，如果被它们抓住会变成“模型调用失败”或触发回退重试；
    让中断信号直接冒到 _handle_in_thread 的专门分支，才能干净地收尾。
    """


def begin(chat_id: str) -> threading.Event:
    """新消息进来：打断旧的，登记新的，并把它绑定到当前处理线程。"""
    with _LOCK:
        old = _EVENTS.get(chat_id)
        had_prev = old is not None and not old.is_set()
        if old is not None:
            old.set()
        ev = threading.Event()
        _EVENTS[chat_id] = ev
    _LOCAL.chat_id = chat_id
    _LOCAL.event = ev
    _LOCAL.had_prev = had_prev
    return ev


def end(chat_id: str, ev: threading.Event) -> None:
    with _LOCK:
        if _EVENTS.get(chat_id) is ev:
            _EVENTS.pop(chat_id, None)
    if getattr(_LOCAL, "event", None) is ev:
        _LOCAL.event = None
        _LOCAL.chat_id = None
        _LOCAL.had_prev = False


def current(chat_id: str):
    with _LOCK:
        return _EVENTS.get(chat_id)


def stopped(chat_id: str) -> bool:
    """当前处理线程这一轮是否被新消息打断。

    只认线程自己绑定的 Event；后台线程（办公生成等）没登记过本轮消息，
    不因为同一会话来了新消息就被误伤。测试/旧调用直接查当前事件仍兼容。
    """
    if getattr(_LOCAL, "chat_id", None) == chat_id:
        ev = getattr(_LOCAL, "event", None)
        if ev is not None:
            return ev.is_set()
    ev = current(chat_id)
    return bool(ev is not None and ev.is_set())


def stop_now(chat_id: str) -> bool:
    """用户发了"停"：返回是否真的打断了正在跑的回答。

    新的"停"消息本身在 begin() 时已经登记了一个未置位事件；如果查到的是
    本线程自己的事件，不能把它当成“有回答在跑”，要看 begin() 时上一条是否还在跑。
    """
    with _LOCK:
        ev = _EVENTS.get(chat_id)
        if ev is None:
            return False
        local_ev = (
            getattr(_LOCAL, "event", None)
            if getattr(_LOCAL, "chat_id", None) == chat_id
            else None
        )
        if local_ev is ev:
            return bool(getattr(_LOCAL, "had_prev", False))
        was = not ev.is_set()
        ev.set()
        return was
