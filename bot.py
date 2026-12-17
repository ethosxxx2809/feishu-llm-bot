#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞书 LLM 机器人（模型无关）

- 通过飞书长连接（wss）接收 im.message.receive_v1 事件；
- 调用任意 OpenAI 兼容的 Chat Completions 接口（DeepSeek / Kimi / GPT 等），
  换模型只需修改 config.json 的 llm 配置，无需改代码；
- 仅处理文字消息，图片/文件等给出提示而不调用模型。
"""

import json
import os
import re
import threading

import lark_oapi as lark
import lark_oapi.core.http.transport as lark_transport
from lark_oapi.api.im.v1 import (
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from openai import OpenAI
import requests


class _JsonRequests:
    """替代飞书官方库内部使用的 requests：发送 JSON 请求体时确保带上 Content-Type。

    部分网络出口不带 Content-Type 时，飞书凭证接口会返回 10003 invalid param。
    只对“字节形式的请求体且未指定 Content-Type”的情况补头，其余请求原样放行。
    """

    @staticmethod
    def request(method, url, **kwargs):
        headers = dict(kwargs.get("headers") or {})
        data = kwargs.get("data")
        if isinstance(data, (bytes, str)) and not any(
            k.lower() == "content-type" for k in headers
        ):
            headers["Content-Type"] = "application/json; charset=utf-8"
            kwargs["headers"] = headers
        return requests.request(method, url, **kwargs)


lark_transport.requests = _JsonRequests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("BOT_CONFIG", os.path.join(BASE_DIR, "config.json"))

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CONFIG = json.load(f)

FEISHU_CFG = CONFIG["feishu"]
LLM_CFG = CONFIG["llm"]

# 每个会话的对话历史（内存保存，重启后清空）
HISTORY = {}
HISTORY_LOCK = threading.Lock()

# 飞书客户端（用于回复消息）
feishu_client = (
    lark.Client.builder()
    .app_id(FEISHU_CFG["app_id"])
    .app_secret(FEISHU_CFG["app_secret"])
    .build()
)

# 模型客户端：OpenAI 兼容，base_url 指向实际厂商
llm_client = OpenAI(
    api_key=LLM_CFG["api_key"],
    base_url=LLM_CFG["base_url"],
)


def reply_text(message_id: str, text: str) -> bool:
    """基于原消息回复一条文本，返回是否成功。"""
    req = (
        ReplyMessageRequest.builder()
        .message_id(message_id)
        .request_body(
            ReplyMessageRequestBody.builder()
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        .build()
    )
    resp = feishu_client.im.v1.message.reply(req)
    if not resp.success():
        lark.logger.error("回复失败 code=%s msg=%s", resp.code, resp.msg)
        return False
    return True


def _text_from_post(content: dict) -> str:
    """从富文本 post 结构里提取纯文字。

    结构形如 {"title": "", "content": [[{"tag": "text", "text": "..."}, ...], ...]}，
    每个内层列表是一段，*_v2 等未知标签直接忽略。
    """
    lines = []
    if content.get("title"):
        lines.append(str(content["title"]))
    for paragraph in content.get("content") or []:
        if not isinstance(paragraph, list):
            continue
        chunk = "".join(
            str(item.get("text", ""))
            for item in paragraph
            if isinstance(item, dict) and item.get("tag") == "text"
        )
        if chunk:
            lines.append(chunk)
    return "\n".join(lines)


def clean_text(raw: str, chat_type: str, msg_type: str = "text") -> str:
    """解析消息内容，兼容纯文本与富文本，并去掉群聊里的 @机器人 占位符。"""
    try:
        content = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        content = None

    if isinstance(content, dict):
        if msg_type == "post":
            text = _text_from_post(content)
        else:
            text = content.get("text", "")
    else:
        text = raw or ""

    if chat_type != "p2p":
        # 群聊中 @ 会被替换成 @_user_1 之类的占位符
        text = re.sub(r"@_user_\d+", "", text)
    return text.strip()


def handle_builtin_command(chat_id: str, text: str) -> str | None:
    """内置指令，不调用模型以节省费用；返回回复内容，非指令返回 None。"""
    cmd = text.lower().replace(" ", "")
    if cmd in ("/clear", "清空", "清空对话", "重置对话"):
        with HISTORY_LOCK:
            HISTORY.pop(chat_id, None)
        return "已清空本会话的对话历史。"
    if cmd in ("/help", "帮助", "指令"):
        return (
            "我是接入大模型的飞书机器人，直接发文字即可对话。\n"
            "指令：/clear 清空对话历史；/help 查看帮助。"
        )
    return None


def ask_llm(chat_id: str, user_text: str) -> str:
    """带上该会话历史调用模型，返回回复文本。"""
    max_rounds = int(LLM_CFG.get("max_history_rounds", 10))
    with HISTORY_LOCK:
        history = HISTORY.setdefault(chat_id, [])
        history.append({"role": "user", "content": user_text})
        # 只保留最近 max_rounds 轮（一轮 = user + assistant）
        del history[: max(0, len(history) - max_rounds * 2)]
        messages = (
            [{"role": "system", "content": LLM_CFG.get(
                "system_prompt", "你是一个乐于助人的中文 AI 助手。")}]
            + history
        )

    create_kwargs = dict(
        model=LLM_CFG["model"],
        messages=messages,
        max_tokens=int(LLM_CFG.get("max_output_tokens", 2048)),
        timeout=int(LLM_CFG.get("timeout", 90)),
    )
    if "temperature" in LLM_CFG:
        create_kwargs["temperature"] = float(LLM_CFG["temperature"])

    try:
        completion = llm_client.chat.completions.create(**create_kwargs)
        answer = (completion.choices[0].message.content or "").strip()
    except Exception as exc:  # 接口异常时提示，不中断服务
        lark.logger.error("模型调用失败: %s", exc)
        with HISTORY_LOCK:
            if history and history[-1]["role"] == "user":
                history.pop()  # 回滚未得到回答的用户消息
        return f"⚠️ 模型调用失败：{exc}"

    with HISTORY_LOCK:
        history.append({"role": "assistant", "content": answer})
    return answer


def handle_message(data: P2ImMessageReceiveV1) -> None:
    event = data.event
    message = event.message
    sender = event.sender

    # 忽略其他机器人/应用发送的消息，避免互相触发
    if sender.sender_type == "app":
        return

    chat_id = message.chat_id
    message_id = message.message_id
    chat_type = message.chat_type

    if message.message_type not in ("text", "post"):
        lark.logger.info("收到非文字消息 type=%s chat=%s，不调用模型", message.message_type, chat_id)
        reply_text(
            message_id,
            "抱歉，本机器人仅支持文字消息，暂不支持图片、文件等内容。",
        )
        return

    user_text = clean_text(message.content, chat_type, message.message_type)
    if not user_text:
        reply_text(message_id, "请发送文字内容，我会尽力回答。")
        return

    lark.logger.info("收到消息 type=%s chat=%s text=%s", message.message_type, chat_id, user_text)

    # 内置指令优先（不产生模型费用）
    command_reply = handle_builtin_command(chat_id, user_text)
    if command_reply is not None:
        reply_text(message_id, command_reply)
        return

    answer = ask_llm(chat_id, user_text)
    reply_text(message_id, answer)


def main() -> None:
    if not LLM_CFG.get("api_key"):
        raise SystemExit("config.json 中 llm.api_key 为空，请先填写。")

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(handle_message)
        .build()
    )

    ws_client = lark.ws.Client(
        FEISHU_CFG["app_id"],
        FEISHU_CFG["app_secret"],
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
    )
    lark.logger.info("机器人启动（模型：%s），等待消息……", LLM_CFG["model"])
    try:
        import asyncio
        from app import watchdog
        watchdog.start(asyncio.get_event_loop())
    except Exception as _e:
        lark.logger.warning("卡顿哨兵启动失败: %s", _e)
    try:
        import threading as _th
        def _ready_ping():
            try:
                from app import convs as _c
                # bot.py 就在项目根目录，VERSION 同级；之前多剥了一层 dirname 找 /opt/VERSION，一直静默失败
                _v = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")).read().strip()
                _cid = str(FEISHU_CFG.get("ready_chat_id") or os.environ.get("FEIYU_READY_CHAT_ID") or "").strip()
                if not _cid:
                    return
                _ok = _c.send_text(_cid, "\u2705 \u80a5\u9c7c\u5df2\u5c31\u7eea v" + _v + "\uff0c\u53ef\u4ee5\u53d1\u6d88\u606f\u4e86")
                if not _ok:
                    lark.logger.warning("就绪提醒发送失败（不影响使用）")
            except Exception as exc:
                lark.logger.warning("就绪提醒异常（不影响使用）: %s", exc)
        _th.Timer(12.0, _ready_ping).start()
    except Exception:
        pass
    # 启动自检：版本/通道/画风/库结构/额度各一行，出问题先看这句
    try:
        from app import selfcheck

        selfcheck.run(log=lambda msg: lark.logger.info(msg))
    except Exception as exc:
        lark.logger.warning("启动自检没跑起来: %s", exc)

    # 预热：服务刚起来时第一条消息要现建 TLS 连接，首字常被拖到 2~4 秒。
    # 后台把每个档位都戳一下（只花 1 个 token），用户第一条消息就能快点出字。
    try:
        import threading as _th

        from app import router as _router

        _th.Thread(target=_router.warmup, daemon=True).start()
        # 资源目录也是懒加载：不预热的话第一次搜要等 1 秒解压索引
        from app import fmhy as _fmhy

        def _warm_fmhy():
            try:
                _fmhy.load()
                n = _fmhy.warm_pools()
                lark.logger.info("资源分类池预热完成：%d 类常驻内存", n)
            except Exception as exc:
                lark.logger.warning("资源预热失败: %s", exc)

        _th.Thread(target=_warm_fmhy, daemon=True).start()

        # 软件索引：上次的结果先读回来，再后台补齐常问的那几个
        def _warm_soft():
            try:
                from app import soft as _soft

                n = _soft.load_index()
                lark.logger.info("软件索引载入 %d 条，开始补齐常问软件", n)
                got = _soft.warm_hot()
                lark.logger.info("软件索引预热完成：新增 %d 个", got)
            except Exception as exc:
                lark.logger.warning("软件索引预热失败: %s", exc)

        _th.Thread(target=_warm_soft, daemon=True).start()

        # 热门剧集：开机先查好，/看 狂飙 这种直接 0 秒
        def _warm_watch():
            try:
                from app import watch as _watch

                for name in ("狂飙", "庆余年", "繁花", "漫长的季节", "甄嬛传"):
                    try:
                        _watch.answer(name)
                    except Exception:
                        pass
                    _th.Event().wait(1.2)
                lark.logger.info("热门剧集预热完成")
            except Exception as exc:
                lark.logger.warning("热门剧集预热失败: %s", exc)

        _th.Thread(target=_warm_watch, daemon=True).start()

        # 余额：先查一遍把缓存填上，不然重启后第一次点「状态」要现查 2 秒
        def _warm_wallet():
            try:
                from app import wallet as _wallet

                _wallet.deepseek_balance()
                _wallet.kimi_balance()
                _wallet.ginka_balance()
                _wallet.relay_balance()
                lark.logger.info("余额预热完成")
            except Exception as exc:
                lark.logger.warning("余额预热失败: %s", exc)

        _th.Thread(target=_warm_wallet, daemon=True).start()
        lark.logger.info("预热：模型档位 + 资源目录(%s)", _fmhy.stats())
    except Exception as exc:  # 预热失败不影响主流程
        lark.logger.warning("预热没跑起来: %s", exc)

    ws_client.start()  # 长连接，阻塞运行


if __name__ == "__main__":
    main()
