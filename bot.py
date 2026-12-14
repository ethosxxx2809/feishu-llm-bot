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
    ws_client.start()  # 长连接，阻塞运行


if __name__ == "__main__":
    main()
