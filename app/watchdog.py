# -*- coding: utf-8 -*-
"""事件循环卡顿哨兵：独立线程每 0.5s 打一次点，主循环被堵就写日志。"""
import asyncio, logging, threading, time

_log = logging.getLogger("feiyu.watchdog")
_last = time.time()
_max = 0.0
_alerts = 0

async def _tick():
    global _last
    while True:
        now = time.time()
        gap = now - _last
        _last = now
        if gap > 1.5:
            global _max, _alerts
            _max = max(_max, gap)
            _alerts += 1
            _log.warning("事件循环卡顿 %.1fs（累计 %d 次，最大 %.1fs）", gap, _alerts, _max)
        await asyncio.sleep(0.5)

def start(loop):
    asyncio.run_coroutine_threadsafe(_tick(), loop)
    _log.info("卡顿哨兵已启动（阈值 1.5s）")
