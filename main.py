#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书大模型机器人启动入口（扩展层 v1.2）。

原则：bot.py 一个字节都不改。这里只在运行期接三个扩展点：

1. bot.handle_builtin_command —— 先给 app.commands 处理 /model、/search、/status，
   没命中再交回原函数（继续管 /clear、/help）。
2. bot.handle_message —— 外层记下当前会话 chat_id，供路由器选档案。
3. bot.reply_text —— 只加一行日志，让"回没回"在 bot.log 里看得见（原逻辑不动）。

可选：config.json 的 features.models 为 true 时，把 bot.llm_client 换成路由器
（多档案 + 主备 key），默认关闭，行为与 v1.1.0 完全一致。

跑法：python3 -u main.py
回滚：守护配置 command 改回 bot.py；本文件删掉也不影响原程序。
"""

import logging
import os
import re as _re
import sys
import threading

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# 扩展层日志：只给 feiyu.* 挂一个 stderr handler，不碰根 logger
# （用 basicConfig 会让 lark 自己的日志再输出一遍，出现重复行）
_ext_log = logging.getLogger("feiyu")
_ext_log.setLevel(logging.INFO)
if not _ext_log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    _ext_log.addHandler(_h)
_ext_log.propagate = False

import bot  # noqa: E402  原始业务代码，252 行，保持不动
from app import card, charts, convs, ctl, commands, housekeeper, progress, router, store, tables, topic, vision  # noqa: E402

# ---- 1. 口令层 ----
_original_command = bot.handle_builtin_command


def _send_json_card(chat_id: str, payload: dict) -> bool:
    """发一张任意 interactive 卡片到指定会话。"""
    import json

    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    body = (
        CreateMessageRequestBody.builder()
        .receive_id(chat_id)
        .msg_type("interactive")
        .content(json.dumps(payload, ensure_ascii=False))
        .build()
    )
    req = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    resp = bot.feishu_client.im.v1.message.create(req)
    if not resp.success():
        _ext_log.warning("卡片发送失败 code=%s msg=%s", resp.code, resp.msg)
    return resp.success()


def _send_panel(chat_id: str) -> bool:
    """主动发一张控制台卡片。"""
    return _send_json_card(chat_id, card.build_panel(chat_id))


_STOP_WORDS = {"停", "停下", "停止", "别说了", "安静", "stop", "别回答", "别答了"}


def _patched_command(chat_id: str, text: str):
    try:
        if (text or "").strip().lower().lstrip("/") in _STOP_WORDS:
            hit = ctl.stop_now(chat_id)
            progress.stop_chat(chat_id, "⏹ 已停止。")
            return "⏹ 已停止。" if hit else "现在没有正在回答的内容。"
    except Exception as exc:
        bot.lark.logger.warning("停止口令处理失败: %s", exc)
    try:
        text = _fix_typo(text)
        mapped = _plain_to_command(text)
        if mapped:
            text = mapped
        raw = (text or "").strip().lower().lstrip("/")
        # 办公导出：Word / PPT
        _kind = _office_kind(text)
        if _kind:
            from app import office

            return office.export(chat_id, _kind)
        # 导出表格：把上一条回答里的 Markdown 表格变成 xlsx 发过来
        if raw in ("export", "导出表格") or _is_export(text):
            from app import tables

            return tables.export_last(chat_id)
        # —— 悬浮菜单入口：飞书机器人菜单只能把按钮名当消息发过来，这里认中文——
        if raw in ("panel", "面板", "控制台", "console"):
            return "控制台已发送。" if _send_panel(chat_id) else "面板发送失败，请看日志。"
        if raw in ("换模型", "模型", "model"):
            ok = _send_json_card(chat_id, card.build_model_card(chat_id))
            return "模型按钮已发送，点一下就行。" if ok else "模型卡片发送失败，请看日志。"
        if raw in ("联网", "联网搜索", "搜索开关"):
            ok = _send_json_card(chat_id, card.build_search_card(chat_id))
            return "联网开关已发送，点一下就行。" if ok else "联网卡片发送失败，请看日志。"
        reply = commands.handle(chat_id, text)
    except Exception as exc:  # 扩展层出错绝不影响主流程
        bot.lark.logger.error("扩展指令处理异常，回退原逻辑: %s", exc)
        reply = None
    if reply is not None:
        return reply
    return _original_command(chat_id, text)


bot.handle_builtin_command = _patched_command

# ---- 2. 会话上下文绑定 ----
_original_handle = bot.handle_message

# 飞书事件有重推机制：模型一慢（几十秒），同一条消息会被再推 1-3 次。
# 不去重的话，同一个问题会被回答多次，对话历史里也会塞进重复的问答，后面对话就"前言不搭后语"。
_seen: dict = {}
_seen_lock = threading.Lock()

# 「记住：xxx」这种明确指令直接落记忆库
_MEM_CMD = _re.compile(r"^(记住|记一下|帮我记住|你要记住)[：:，,\s]+(.{2,300})$")

# 中文口语口令：整句正好是"换模型"/"关联网"才当指令，
# 带问号、带别的内容（"换模型和换手机哪个贵"）一律交回模型正常聊。
_PLAIN_MAP = {
    "面板": "/panel", "控制台": "/panel", "设置": "/panel",
    "打开面板": "/panel", "打开控制台": "/panel", "打开设置": "/panel",
    "换模型": "/model", "切模型": "/model", "换个模型": "/model", "切换模型": "/model",
    "思考模式": "/mode think", "深度模式": "/mode think", "用思考模式": "/mode think",
    "多模型协同": "/mode collab", "协同模式": "/mode collab", "多模型": "/mode collab", "协作模式": "/mode collab",
    "速度模式": "/mode fast", "快速模式": "/mode fast",
    "关闭模式": "/mode off", "正常模式": "/mode off", "模式关闭": "/mode off",
    "帮我换模型": "/model", "模型列表": "/model", "有哪些模型": "/model", "都有什么模型": "/model",
    "联网": "/search", "开联网": "/search on", "打开联网": "/search on", "联网开": "/search on",
    "关联网": "/search off", "关闭联网": "/search off", "联网关": "/search off",
    "状态": "/status", "现在的状态": "/status", "什么状态": "/status",
    "用量": "/usage", "花了多少token": "/usage", "用了多少token": "/usage", "花了多少令牌": "/usage",
    "帮助": "/help", "你会什么": "/help", "怎么用": "/help", "有什么指令": "/help",
    "指令": "/help", "指令列表": "/help",
    "记忆": "/memory", "你记得什么": "/memory", "你记住了什么": "/memory", "记忆列表": "/memory",
    "清空记忆": "/memory clear", "忘掉所有": "/memory clear", "把记忆清空": "/memory clear",
    "清空对话": "/clear", "重新开始": "/clear", "重置对话": "/clear",
    "清空上下文": "/clear", "清空历史": "/clear", "清空聊天记录": "/clear",
    "忘掉之前的对话": "/clear", "新对话": "/clear", "开新对话": "/clear",
    "重新聊": "/clear", "从头开始": "/clear",
}


_EXPORT_WORD = _re.compile(r"(导出|导成|下载|存成|转成)")


_OFFICE_VERB = _re.compile(r"(导出|转成|做成|做个|做成一份|生成|整理成|存成|做一份|来一份|整成|搞成)")


_TYPO = {
    "表哥": "表格", "表各": "表格", "报格": "表格",
    "导初": "导出", "左成": "做成", "算成": "做成",
    "文当": "文档", "演视": "演示", "幻灯篇": "幻灯片",
}


def _fix_typo(text: str) -> str:
    """短句里的常见错别字先纠一下，长句不动。"""
    t = str(text or "")
    if len(t) > 20 or "?" in t or "？" in t:
        return t
    for k, v in _TYPO.items():
        t = t.replace(k, v)
    return t


def _office_kind(text: str):
    """「导出Word」「把这段做成PPT」这类短句 → "word"/"ppt"，其余返回 None。"""
    t = (text or "").strip()
    if not t or len(t) > 20 or "?" in t or "？" in t:
        return None
    low = t.lower().lstrip("/")
    verb = bool(_OFFICE_VERB.search(t))
    if _re.search(r"(word|docx)", low) or _re.search(r"(文档|公文)", t):
        if verb or low in ("word", "docx"):
            return "word"
    if _re.search(r"(ppt|pptx|幻灯片|演示文稿)", low):
        if verb or low in ("ppt", "pptx"):
            return "ppt"
    return None


def _is_export(text: str) -> bool:
    """「导出表格」「把这个导成excel」这种短句才认；带问号、长句一律还给模型。"""
    t = (text or "").strip()
    if not t or len(t) > 20 or "?" in t or "？" in t:
        return False
    return bool(_EXPORT_WORD.search(t)) and bool(_re.search(r"(excel|xlsx|csv|表格)", t, _re.I))


def _plain_to_command(text: str):
    """把口语指令翻成斜杠命令；不像指令就返回 None。"""
    raw = (text or "").strip()
    if not raw or "?" in raw or "？" in raw:
        return None
    t = raw.rstrip("。！!~～，,、 ")
    t = _re.sub(r"[吧呢啊哈呀]$", "", t).strip()
    if len(t) > 12:
        return None
    return _PLAIN_MAP.get(t)

# 消息处理线程池：不同会话并发，同一会话串行（对话顺序不能乱）
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="msg")
_chat_locks: dict = {}
_chat_locks_guard = threading.Lock()


def _is_duplicate(message_id: str) -> bool:
    if not message_id:
        return False
    with _seen_lock:
        if message_id in _seen:
            return True
        _seen[message_id] = len(_seen)
        if len(_seen) > 400:  # 只留最近 400 条，防止无限增长
            for old in sorted(_seen, key=_seen.get)[:200]:
                _seen.pop(old, None)
    return False


def _patched_handle(data):
    # 飞书 ws 的 handler 是在 asyncio 事件循环里同步调用的：在这儿等模型几秒到几十秒，
    # 会同时堵住心跳、后续消息和卡片按钮，飞书还会因为 ACK 慢而重推同一条消息。
    # 所以立刻返回（ACK 秒回），真正的处理丢线程池；同一会话加锁串行，保证对话顺序。
    try:
        chat_id = data.event.message.chat_id
    except Exception:
        chat_id = ""
    try:
        _POOL.submit(_handle_in_thread, data, chat_id)
    except Exception as exc:  # 线程池满了也不能把事件吞了
        bot.lark.logger.error("投递处理线程失败，改同步处理: %s", exc)
        _handle_in_thread(data, chat_id)


def _handle_in_thread(data, chat_id: str) -> None:
    lock = None
    ev = None
    try:
        # 新消息一到就先打断上一条正在思考的回答，再去排队拿锁
        if chat_id:
            ev = ctl.begin(chat_id)
        with _chat_locks_guard:
            lock = _chat_locks.get(chat_id)
            if lock is None:
                lock = threading.Lock()
                _chat_locks[chat_id] = lock
        with lock:
            if ev is not None and ev.is_set():
                bot.lark.logger.info("这条消息在排队时已被更新的消息取代，忽略")
                return
            _handle_sync(data)
    except ctl.Interrupted:
        bot.lark.logger.info("回答被打断，已收尾 chat=%s", chat_id)
        try:
            progress.stop_chat(chat_id, "⏹ 已停止（你发了新消息）。")
        except Exception:
            pass
    except Exception as exc:  # 任何异常都不能让线程池静默吞掉
        bot.lark.logger.error("消息处理线程异常 chat=%s: %s", chat_id, exc)
    finally:
        if chat_id and ev is not None:
            ctl.end(chat_id, ev)


def _handle_sync(data):
    chat_id = ""
    try:
        chat_id = data.event.message.chat_id
        router.bind_chat(chat_id)
        housekeeper.touch(chat_id)
        try:
            convs.remember_user(chat_id, data.event.sender.sender_id.open_id or "")
        except Exception:
            pass
    except Exception as exc:
        bot.lark.logger.warning("绑定会话上下文失败（不影响回复）: %s", exc)
    mid = getattr(getattr(data.event, "message", None), "message_id", "") or ""
    if _is_duplicate(mid):
        bot.lark.logger.info("重复投递，已忽略 message_id=%s", mid)
        return
    # 明确说「记住：xxx」直接写长期记忆，不进模型（省时，也不会被模型改写）
    try:
        mtype = getattr(data.event.message, "message_type", "")
        if mtype in ("text", "post"):
            txt = bot.clean_text(data.event.message.content, data.event.message.chat_type, mtype)
            # 话题切换清理：连续几轮新话题，就删掉旧话题历史，避免越聊越卡
            try:
                if txt and not txt.strip().startswith("/") and not _plain_to_command(txt.strip()):
                    topic.maybe_trim(chat_id, txt)
            except Exception as exc:
                bot.lark.logger.warning("话题清理失败（不影响回答）: %s", exc)
            mm = _MEM_CMD.match((txt or "").strip())
            if mm:
                ok = store.memory_add(chat_id, mm.group(2))
                bot.reply_text(mid, "记住了。" if ok else "这条已经记过了。")
                bot.lark.logger.info("记忆写入%s：%s", "成功" if ok else "重复", mm.group(2)[:40])
                return
    except Exception as exc:
        bot.lark.logger.warning("记忆写入失败（交给模型处理）: %s", exc)
    # 思考进度卡：1.2 秒没答就先亮个"正在思考 + 已等秒数"，答完原地变答案
    prog = None
    try:
        prog = progress.begin(chat_id, mid)
    except Exception as exc:
        bot.lark.logger.warning("进度卡启动失败（照常回答）: %s", exc)
    try:
        # 表格文件（xlsx/csv）先分流：读出来回摘要，并把数据带进对话历史
        try:
            if tables.try_handle(data):
                return
        except Exception as exc:
            if getattr(getattr(data.event, "message", None), "message_type", "") == "file":
                bot.lark.logger.error("表格处理异常，不再交回模型: %s", exc)
                bot.reply_text(
                    getattr(data.event.message, "message_id", ""),
                    "⚠️ 这个表格处理时出错了，麻烦重发一次；错误已经记在日志里。",
                )
                return
            bot.lark.logger.warning("表格分流失败，交回原逻辑: %s", exc)
        try:
            if vision.try_handle(data):
                return
        except Exception as exc:  # 图片分支出错就当没这回事，交回原逻辑
            mtype = getattr(getattr(data.event, "message", None), "message_type", "")
            if mtype in ("image", "post"):
                # 绝不能交回原逻辑：post 带图会被当成普通富文本喂给纯文本模型，
                # 模型看不到图，只能拿旧对话瞎编，用户看到的就是"前言不搭后语"
                bot.lark.logger.error("图片处理异常，不再回退到模型: %s", exc)
                bot.reply_text(
                    getattr(data.event.message, "message_id", ""),
                    "⚠️ 这张图处理时出错了，麻烦重发一次；错误已经记在日志里。",
                )
                return
            bot.lark.logger.warning("图片理解失败，交回原逻辑: %s", exc)
        return _original_handle(data)
    finally:
        try:
            progress.drop(chat_id, prog)
        except Exception:
            pass


bot.handle_message = _patched_handle

# ---- 3. 回复可观测 ----
_original_reply = bot.reply_text


def _patched_reply(message_id: str, text: str) -> bool:
    specs = []
    try:
        text, specs = charts.extract(text)
    except Exception as exc:
        bot.lark.logger.warning("图表解析失败（按原文回复）: %s", exc)
    if specs and not (text or "").strip():
        text = "📊 图表在下面。"

    prog = progress.take(message_id)
    ok = False
    if prog is not None:
        try:
            if prog.finish(text, prog.meta()):
                bot.lark.logger.info(
                    "回复成功（进度卡） message_id=%s chars=%d", message_id, len(text)
                )
                ok = True
            else:
                prog.cancel()
        except Exception as exc:
            prog.cancel()
            bot.lark.logger.warning("进度卡收尾失败（退回文本回复）: %s", exc)
    if not ok:
        ok = _original_reply(message_id, text)
        try:
            bot.lark.logger.info(
                "回复%s message_id=%s chars=%d", "成功" if ok else "失败", message_id, len(text)
            )
        except Exception:
            pass

    if specs:
        try:
            charts.send_all(message_id, specs)
        except Exception as exc:
            bot.lark.logger.warning("图表发送失败（不影响文字）: %s", exc)
    return ok


bot.reply_text = _patched_reply

# ---- 4. 可选：模型路由 ----
_feats = bot.CONFIG.get("features", {})
if _feats.get("models") or _feats.get("search"):
    bot.llm_client = router.router
    _ext_log.info(
        "已启用模型路由（档案：%s；联网：%s）",
        ",".join(router._profile_map().keys()) or "默认",
        "开" if _feats.get("search") else "关",
    )


# ---- 5. 卡片按钮回调 ----
# bot.py 里自己 chain 出 event_handler，无法直接改；这里包住 builder，
# 让它在 build() 时顺带注册卡片回调，bot.py 仍然一行不动。
import lark_oapi as lark  # noqa: E402

_original_builder = lark.EventDispatcherHandler.builder


def _patched_builder(*args, **kwargs):
    builder = _original_builder(*args, **kwargs)
    _original_build = builder.build

    def _build(*b_args, **b_kwargs):
        try:
            builder.register_p2_card_action_trigger(card.handle)
            _ext_log.info("卡片按钮回调已注册")
        except Exception as exc:
            _ext_log.warning("卡片回调注册失败（不影响口令）: %s", exc)
        return _original_build(*b_args, **b_kwargs)

    builder.build = _build
    return builder


lark.EventDispatcherHandler.builder = _patched_builder

# 内存管家：闲置会话历史定期回收，长期记忆在 SQLite 里不受影响
try:
    housekeeper.start()
except Exception as exc:
    _ext_log.warning("内存管家启动失败（不影响回答）: %s", exc)


if __name__ == "__main__":
    bot.main()
