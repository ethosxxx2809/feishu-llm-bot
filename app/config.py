# -*- coding: utf-8 -*-
"""配置热加载：config.json 一变就重读，不用重启进程。

只按 mtime 判断，没变就返回缓存，几乎零开销。
这样换 key、加模型档案、开关键功能都能即时生效；只有改代码才需要重启。
"""

import json
import os
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.environ.get("BOT_CONFIG", os.path.join(BASE_DIR, "config.json"))

_LOCK = threading.Lock()
_CACHE = {"mtime": None, "data": {}}


def load() -> dict:
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        return _CACHE["data"]

    if mtime == _CACHE["mtime"]:
        return _CACHE["data"]

    with _LOCK:
        if mtime != _CACHE["mtime"]:
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                _CACHE["data"] = data
                _CACHE["mtime"] = mtime
            except Exception:
                # 配置写坏了就继续用上一版，不能让机器人因此停摆
                pass
    return _CACHE["data"]


def llm() -> dict:
    return load().get("llm", {})


def features() -> dict:
    return load().get("features", {})


def profiles() -> list:
    """可用档案：enabled=false 或没填 base_url 的还没接好，不参与切换。"""
    out = []
    for p in load().get("llm_profiles") or []:
        if p.get("enabled") is False or not str(p.get("base_url") or "").strip():
            continue
        out.append(p)
    return out
