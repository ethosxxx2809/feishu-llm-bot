# -*- coding: utf-8 -*-
"""启动自检：把 state 的一行摘要打出来，并对警告逐条提示。

真正的读数都在 app/state.py（唯一读取口），这里只负责"启动时念一遍"。
"""

from . import state


def run(log=print) -> str:
    """打印一行自检；返回同一句话，方便单测断言。"""
    snap = state.snapshot()
    for w in snap.get("warnings") or []:
        log("[自检警告] " + w)
    line = "[自检] " + state.line()
    log(line)
    return line
