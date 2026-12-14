# -*- coding: utf-8 -*-
"""模型路由层（下半）：流式调用、多模型协同、自动纠错与二次自查。

上半部分（档案解析、system 提示重构、历史裁剪、记忆注入、模式与联网）在
router.py。这是同一模块的延续，由 router.py 末尾 exec 进来，
目的是把 850+ 行拆成两个可读的文件，运行时仍在同一个模块命名空间里。
"""

import copy
import logging
import re

from . import config, ctl, search, store

log = logging.getLogger("feiyu.router")


def _bind(payload, chat_id, profile, timeout, mode, feats, search_on, searched, bare, llm):
    def _do_stream(cli, body: dict, chat_id, prof: dict):
        """流式调用：边收边把片段刷到进度卡，返回结构与非流式一致。

        读流放到后台线程 + 队列，主循环每 0.4 秒看一眼中断信号。
        这样思考型模型首字前几十秒没有 chunk 的时候也能被打断。
        """
        import queue as _q
        import threading as _th
        import time as _t

        from . import progress

        try:
            stream = cli.chat.completions.create(
                **body, stream=True, stream_options={"include_usage": True}
            )
        except Exception:
            stream = cli.chat.completions.create(**body, stream=True)

        t0, first_at = _t.time(), None
        acc, usage, last, chunks = [], None, 0.0, 0
        q: "_q.Queue" = _q.Queue(maxsize=256)

        def _pump():
            try:
                for c in stream:
                    q.put(("chunk", c))
                q.put(("end", None))
            except Exception as e:  # 读流异常交回主循环抛
                q.put(("err", e))

        _th.Thread(target=_pump, daemon=True, name="stream-pump").start()
        while True:
            if chat_id and ctl.stopped(chat_id):
                try:
                    stream.close()
                except Exception:
                    pass
                log.info("回答被打断：%d 块 / %d 字 / %.1fs", chunks, len(acc), _t.time() - t0)
                raise ctl.Interrupted()
            try:
                kind, obj = q.get(timeout=0.4)
            except _q.Empty:
                continue
            if kind == "end":
                break
            if kind == "err":
                raise obj
            ch = obj
            u = getattr(ch, "usage", None)
            if u:
                usage = u
            choices = getattr(ch, "choices", None) or []
            if not choices:
                continue
            delta = getattr(choices[0], "delta", None)
            piece = getattr(delta, "content", None) if delta else None
            if piece:
                acc.append(piece)
                chunks += 1
                now = _t.time()
                if first_at is None:
                    first_at = now
                    log.info("流式首字 %.2fs（%s）", first_at - t0, prof.get("id"))
                if now - last > 0.35:
                    last = now
                    progress.update_stream(chat_id, "".join(acc))
        text = "".join(acc)
        if not text.strip():
            raise RuntimeError("流式返回空内容")
        log.info("流式完成：%d 块 / %d 字 / %.1fs", chunks, len(text), _t.time() - t0)
        return _fake_resp(text, usage, body.get("model"))

    return _do_stream
