# -*- coding: utf-8 -*-
"""多对话：一个飞书群 = 一个独立对话。

单聊窗口只有一个，但群聊天然是多个——每个群的 chat_id 不同，
上下文、运行模式、模型选择全都按 chat_id 存，所以进来就是全新的一套。
群名就是对话名，飞书里能搜、能置顶、能改名。

建群/改名/列群需要应用有 im:chat 权限；没开权限时给一句人话提示。
"""
from __future__ import annotations

import json
import threading
import time

import requests

from . import config

API = "https://open.feishu.cn/open-apis"
_TOKEN = {"v": "", "exp": 0.0}
_LOCK = threading.Lock()
_USERS: dict = {}


def remember_user(chat_id: str, open_id: str) -> None:
    if chat_id and open_id:
        _USERS[chat_id] = open_id


def user_of(chat_id: str) -> str:
    return _USERS.get(chat_id, "")


def _token() -> str:
    with _LOCK:
        if _TOKEN["v"] and time.time() < _TOKEN["exp"]:
            return _TOKEN["v"]
        fe = config.load().get("feishu", {})
        r = requests.post(
            API + "/auth/v3/tenant_access_token/internal",
            json={"app_id": fe.get("app_id"), "app_secret": fe.get("app_secret")},
            timeout=15,
        ).json()
        if r.get("code") != 0:
            raise RuntimeError(f"取 token 失败 {r.get('code')}: {r.get('msg')}")
        _TOKEN["v"] = r.get("tenant_access_token") or ""
        _TOKEN["exp"] = time.time() + int(r.get("expire") or 7200) - 120
        return _TOKEN["v"]


def _call(method: str, path: str, **kw) -> dict:
    headers = kw.pop("headers", {})
    headers["Authorization"] = f"Bearer {_token()}"
    r = requests.request(method, API + path, headers=headers, timeout=20, **kw).json()
    if r.get("code") != 0:
        code, msg = r.get("code"), r.get("msg") or ""
        if code == 99991672:
            raise PermissionError(
                "还差一个权限：im:chat（建群、改名）。点下面链接开通，然后我可以一键建对话。\n"
                f"https://open.feishu.cn/app/{((config.load().get('feishu') or {}).get('app_id') or 'your_app_id')}/auth?q=im:chat&op_from=openapi&token_type=tenant"
            )
        raise RuntimeError(f"{code}: {msg}")
    return r.get("data") or {}


def create(name: str, open_id: str = "") -> str:
    """建一个只有你和机器人的群，返回 chat_id。"""
    body = {"name": (name or "新对话")[:40], "chat_mode": "group", "chat_type": "private"}
    if open_id:
        body["user_id_list"] = [open_id]
    return str(_call("POST", "/im/v1/chats", json=body).get("chat_id") or "")


def rename(chat_id: str, name: str) -> None:
    _call("PATCH", f"/im/v1/chats/{chat_id}", json={"name": (name or "")[:40]})


def list_chats() -> list:
    out, page = [], ""
    while True:
        params = {"page_size": 50}
        if page:
            params["page_token"] = page
        d = _call("GET", "/im/v1/chats", params=params)
        out.extend(d.get("items") or [])
        page = d.get("page_token") or ""
        if not d.get("has_more") or not page:
            break
    return out


def send_text(chat_id: str, text: str) -> bool:
    try:
        _call(
            "POST",
            "/im/v1/messages?receive_id_type=chat_id",
            json={
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        )
        return True
    except Exception:
        return False


def send_card(chat_id: str, payload: dict) -> bool:
    """发一张 interactive 卡片。放在 app 层，避免 app 模块去 import main 导致 main 被重复加载。"""
    try:
        _call(
            "POST",
            "/im/v1/messages?receive_id_type=chat_id",
            json={
                "receive_id": chat_id,
                "msg_type": "interactive",
                "content": json.dumps(payload, ensure_ascii=False),
            },
        )
        return True
    except Exception as exc:
        try:
            import logging

            logging.getLogger("feiyu.convs").warning("卡片发送失败: %s", exc)
        except Exception:
            pass
        return False
