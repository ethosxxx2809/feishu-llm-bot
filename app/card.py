# -*- coding: utf-8 -*-
"""控制台卡片：把"换模型、开联网"做成能点的按钮。

按钮 value 约定：
    {"a": "model",  "v": "<档案id>"}   切换模型
    {"a": "search", "v": "on"|"off"}   开关联网
    {"a": "status"}                    仅刷新
"""

import logging
import time

from . import commands, store

log = logging.getLogger("feiyu.card")

_MODEL_SHORT = {"deepseek": "DeepSeek", "ginka": "GPT系", "kimi": "Kimi", "kilo": "免费池"}


def _model_buttons(chat_id: str) -> list:
    cur = commands.current_model_id(chat_id)
    actions = []
    for p in commands._profiles():
        is_cur = p["id"] == cur
        name = _MODEL_SHORT.get(p["id"], p["label"])
        if p.get("tier") == "free":
            name = "🆓" + name
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": ("● " if is_cur else "") + name},
                "type": "primary" if is_cur else "default",
                "value": {"a": "model", "v": p["id"]},
            }
        )
    return actions


def build_model_card(chat_id: str) -> dict:
    """只放模型按钮的小卡，供悬浮菜单「换模型」入口用。"""
    cur = commands.current_model_id(chat_id)
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": "🧠 选择模型"}},
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"当前：**{commands._label(cur)}**　点一下切换，立刻生效。\n🆓 免费池不扣费、有速率限制；其余为付费模型，按量计费。",
                },
            },
            {"tag": "action", "actions": _model_buttons(chat_id)},
            {"tag": "div", "text": {"tag": "lark_md", "content": "**多对话**（一个群就是一个独立对话）"}},
            {
                "tag": "action",
                "actions": [
                    {"tag": "button", "text": {"tag": "plain_text", "content": "➕ 新建对话"},
                     "type": "default", "value": {"a": "newconv"}},
                    {"tag": "button", "text": {"tag": "plain_text", "content": "📋 对话列表"},
                     "type": "default", "value": {"a": "listconv"}},
                ],
            },
        ],
    }


def build_search_card(chat_id: str) -> dict:
    """只放联网开关的小卡，供悬浮菜单「联网」入口用。"""
    on = store.get(chat_id)["search"]
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": "green" if on else "grey",
            "title": {"tag": "plain_text", "content": "🌐 联网搜索"},
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"当前：**{'开启' if on else '关闭'}**"},
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": ("● " if on else "") + "开"},
                        "type": "primary" if on else "default",
                        "value": {"a": "search", "v": "on"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": ("● " if not on else "") + "关"},
                        "type": "default" if on else "primary",
                        "value": {"a": "search", "v": "off"},
                    },
                ],
            },
        ],
    }


def _mode_buttons(chat_id: str) -> list:
    cur = store.get(chat_id).get("mode") or "normal"
    items = [
        ("think", "🧠 思考"),
        ("collab", "🧩 协同"),
        ("fast", "⚡ 速度"),
        ("normal", "关闭"),
    ]
    out = []
    for mid, text in items:
        on = cur == mid
        out.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": ("● " if on else "") + text},
                "type": "primary" if on else "default",
                "value": {"a": "mode", "v": mid},
            }
        )
    return out


def build_panel(chat_id: str) -> dict:
    state = store.get(chat_id)
    mid = commands.current_model_id(chat_id)
    _prof = next((p for p in commands._profiles() if p["id"] == mid), {})
    label = ("🆓 " if _prof.get("tier") == "free" else "") + commands._label(mid)
    search_on = state["search"]
    mode = state.get("mode") or "normal"

    elements = [
        {
            "tag": "div",
            "fields": [
                {"is_short": True, "text": {"tag": "lark_md", "content": f"**当前模型**\n{label}"}},
                {
                    "is_short": True,
                    "text": {"tag": "lark_md", "content": f"**联网搜索**\n{'开启' if search_on else '关闭'}"},
                },
                {
                    "is_short": True,
                    "text": {"tag": "lark_md", "content": f"**运行模式**\n{commands._MODE_LABEL.get(mode, mode)}"},
                },
            ],
        },
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content": "**运行模式**"}},
        {"tag": "action", "actions": _mode_buttons(chat_id)},
        {"tag": "div", "text": {"tag": "lark_md", "content": "**切换模型**"}},
        {"tag": "action", "actions": _model_buttons(chat_id)},
        {"tag": "div", "text": {"tag": "lark_md", "content": "**联网搜索**"}},
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": ("● " if search_on else "") + "开"},
                    "type": "primary" if search_on else "default",
                    "value": {"a": "search", "v": "on"},
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": ("● " if not search_on else "") + "关"},
                    "type": "default" if search_on else "primary",
                    "value": {"a": "search", "v": "off"},
                },
            ],
        },
        {
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": "改动即时生效，只影响本会话。也可以用 /model、/mode、/search 打字操作。"}
            ],
        },
    ]

    return {
        # update_multi 必须为 true，飞书才允许卡片按钮回传交互（否则点击无回调）
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "turquoise", "title": {"tag": "plain_text", "content": "🐟 控制台"}},
        "elements": elements,
    }


def _reply(chat_id: str, toast: str, ok: bool = True):
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        CallBackCard,
        CallBackToast,
        P2CardActionTriggerResponse,
    )

    resp = P2CardActionTriggerResponse()
    resp.toast = CallBackToast({"type": "success" if ok else "error", "content": toast})
    resp.card = CallBackCard({"type": "raw", "data": build_panel(chat_id)})
    return resp


def handle(data):
    """卡片按钮回调。任何异常都返回提示，不让飞书那边一直转圈。"""
    t0 = time.time()
    try:
        log.info("收到卡片回调 %s", str(data)[:400])
        event = getattr(data, "event", None)
        action = getattr(event, "action", None)
        value = getattr(action, "value", None) or {}
        if not isinstance(value, dict):
            value = {}
        ctx = getattr(event, "context", None)
        chat_id = getattr(ctx, "open_chat_id", "") or ""

        kind = value.get("a")
        arg = value.get("v")

        if not chat_id:
            return _reply("", "拿不到会话 ID，请重新发送面板", ok=False)

        if kind == "mode":
            m = str(arg)
            store.set_mode(chat_id, m)
            return _reply(chat_id, f"已切到 {commands._MODE_LABEL.get(m, m)}")
        if kind == "model":
            store.set_model(chat_id, str(arg))
            return _reply(chat_id, f"已切换到 {commands._label(str(arg))}")
        if kind == "search":
            on = str(arg) == "on"
            store.set_search(chat_id, on)
            return _reply(chat_id, "联网搜索已开启" if on else "联网搜索已关闭")
        if kind == "newconv":
            import threading

            def _mk():
                try:
                    from . import commands as _c

                    _c.handle(chat_id, "/new")
                except Exception as exc:
                    log.warning("建对话失败: %s", exc)

            threading.Thread(target=_mk, daemon=True).start()
            return _reply(chat_id, "正在新建对话，稍等几秒看聊天列表")
        if kind == "listconv":
            from . import commands as _c

            return _reply(chat_id, _c.handle(chat_id, "/convs") or "暂时拉不到列表")
        return _reply(chat_id, "已刷新")
    except Exception as exc:
        log.error("卡片回调异常: %s", exc)
        return _reply("", "操作失败，请用 /model、/mode 或 /search 口令", ok=False)
    finally:
        log.info("卡片回调处理耗时 %.0fms", (time.time() - t0) * 1000)
