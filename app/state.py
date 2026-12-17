# -*- coding: utf-8 -*-
"""运行时状态的唯一读取口。

之前"现在是什么状态"散在四个地方：VERSION 文件、config.json、SQLite(store)、
imgquota 记账。查一个问题要分别去看，还会互相打架（VPS 上 VERSION 停在 1.21.0，
代码已经是 1.21.2，没人发现）。这里只做**读**，不改任何存储；写仍然走各自模块。

    from app import state
    state.line()            # 一行摘要，给启动日志/状态卡用
    state.snapshot()        # 结构化字典，给卡片/排查用
"""

import json
import os
import sqlite3
import threading
import time

from . import imgquota, store

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION_FILE = os.path.join(BASE, "VERSION")
CONFIG_FILE = os.path.join(BASE, "config.json")

# 进程内共享运行时状态（所有模块读写同一份，避免 import main 拿到的第二份副本各写各的）
PAGE_STATE: dict = {}   # chat_id -> {"q","page","pages"} 资源结果翻页
RESOURCE_STATE: dict = {}   # chat_id -> {"q","ts"} 上一次资源搜索，供“最新的一部”等追问续上下文
CREATION_STATE: dict = {}   # chat_id -> 最近一次生成物（图/视频/办公文件），供“再加一列/换成夜景”等追问
CREATION_TTL = 1800
# 旧对话压缩摘要：参考 Claude Code / Anthropic context editing 的 compaction，
# 话题切换清掉旧历史前先把要点写成短摘要，后续请求再注入，避免用户觉得“像失忆”。
CONTEXT_SUMMARY: dict = {}   # chat_id -> {"text","ts"}
SUMMARY_MAX_CHARS = 900
SUMMARY_TTL = 24 * 3600
_SUMMARY_LOCK = threading.Lock()


def _one_line(text: str, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s[:limit]


def combine_summary(text: str, max_chars: int = SUMMARY_MAX_CHARS) -> str:
    """把摘要压到预算内：太长时保留开头（早期事实）和结尾（最近上下文），中间省略。"""
    s = " ".join(str(text or "").split())
    if len(s) <= max_chars:
        return s
    head = max(60, max_chars // 3)
    tail = max(60, max_chars - head - 1)
    return s[:head] + "…" + s[-tail:]


def summarize_messages(messages, max_chars: int = SUMMARY_MAX_CHARS) -> str:
    """零成本抽取式摘要：用户请求优先保留，助手回答只留开头要点。不调用模型。"""
    parts = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        c = _one_line(m.get("content") or "", 120)
        if not c:
            continue
        if role == "user":
            parts.append("用户：" + c[:100])
        elif role == "assistant":
            parts.append("助手：" + c[:70])
    return combine_summary("；".join(parts), max_chars)


def compact_history(chat_id: str, messages) -> str:
    """把即将被清掉的旧消息压成摘要保存到会话状态。"""
    cid = str(chat_id or "").strip()
    if not cid:
        return ""
    new = summarize_messages(messages)
    if not new:
        return ""
    with _SUMMARY_LOCK:
        item = CONTEXT_SUMMARY.get(cid) or {}
        old = str(item.get("text") or "")
        merged = combine_summary((old + "；" + new) if old else new)
        CONTEXT_SUMMARY[cid] = {"text": merged, "ts": time.time()}
    return merged


def summary_get(chat_id: str, ttl: int = SUMMARY_TTL) -> str:
    cid = str(chat_id or "").strip()
    if not cid:
        return ""
    with _SUMMARY_LOCK:
        item = CONTEXT_SUMMARY.get(cid)
        if not item:
            return ""
        if ttl and time.time() - float(item.get("ts") or 0) > float(ttl):
            CONTEXT_SUMMARY.pop(cid, None)
            return ""
        return str(item.get("text") or "")


def clear_summary(chat_id: str) -> None:
    with _SUMMARY_LOCK:
        CONTEXT_SUMMARY.pop(str(chat_id or "").strip(), None)


def remember_creation(chat_id: str, type_: str, **data) -> None:
    """记住会话里最近一次创作（image / video / office），供下一句口语追问续上下文。"""
    if not chat_id or not type_:
        return
    item = dict(data or {})
    item["type"] = type_
    item["ts"] = time.time()
    CREATION_STATE[chat_id] = item


def creation_get(chat_id: str, kind: str = "", ttl: int = CREATION_TTL):
    """读取最近一次创作上下文；过期或类型不符返回 None。"""
    item = CREATION_STATE.get(chat_id or "")
    if not item:
        return None
    if time.time() - float(item.get("ts") or 0) > float(ttl or CREATION_TTL):
        CREATION_STATE.pop(chat_id or "", None)
        return None
    if kind and item.get("type") != kind:
        return None
    return item


def version() -> str:
    try:
        return open(VERSION_FILE, encoding="utf-8").read().strip()
    except OSError:
        return "?"


def config() -> dict:
    try:
        return json.load(open(CONFIG_FILE, encoding="utf-8"))
    except Exception:
        return {}


def image() -> dict:
    """出图相关的有效配置（把分散的 key 归一到一处）。"""
    img = config().get("image") or {}
    ms = img.get("modelscope") or {}
    zp = img.get("zhipu") or {}
    return {
        "enabled": img.get("enabled", True),
        "edit_model": img.get("edit_model") or ms.get("edit_model") or ms.get("model") or "",
        "modelscope_key": bool(ms.get("api_key")),
        "zhipu_key": bool(zp.get("api_key")),
        "ref_enabled": (img.get("ref") or {}).get("enabled", True),
        "ref_slow": (img.get("ref") or {}).get("slow", True),
        "size": img.get("size") or 1024,
    }


def db_columns() -> list:
    try:
        conn = sqlite3.connect(store.DB_PATH, timeout=3)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(settings)").fetchall()]
        conn.close()
        return cols
    except Exception:
        return []


def chat(chat_id: str) -> dict:
    """会话设置：模型/联网/模式/通道/画风。读失败给出安全默认，不抛。"""
    try:
        return store.get(chat_id) if chat_id else {}
    except Exception:
        return {}


def snapshot(chat_id: str = "") -> dict:
    img = image()
    cols = db_columns()
    need = ("model", "search", "mode", "draw", "style")
    warnings = []
    missing = [c for c in need if c not in cols]
    if missing:
        warnings.append("库缺列: " + ",".join(missing))
    if not img["edit_model"]:
        warnings.append("没配图生图编辑模型")
    if not img["modelscope_key"] and not img["zhipu_key"]:
        warnings.append("两个出图通道都没有 key")
    try:
        quota = imgquota.quiet_line()
    except Exception as exc:
        quota = f"读不出来 {exc}"
    try:
        from . import styles as _st

        style_n = len(_st.STYLES)
    except Exception:
        style_n = 0
    snap = {
        "version": version(),
        "image": img,
        "styles": style_n,
        "db_columns": cols,
        "db_ok": not missing,
        "quota": quota,
        "chat": chat(chat_id),
        "warnings": warnings,
    }
    return snap


def line(chat_id: str = "") -> str:
    """一行摘要：版本｜图通道｜画风数｜库结构｜额度。"""
    s = snapshot(chat_id)
    img = s["image"]
    head = (
        f"v{s['version']} | 图: 编辑模型={img['edit_model'] or '未配置'} "
        f"魔搭={'有key' if img['modelscope_key'] else '无key'} "
        f"智谱={'有key' if img['zhipu_key'] else '无key'} "
        f"图生图={'开' if img['ref_enabled'] else '关'} "
        f"档={'慢' if img['ref_slow'] else '快'}"
    )
    return (
        f"{head} | 画风预设={s['styles']} | "
        f"库: {'结构正常' if s['db_ok'] else '缺列'} | 额度: {s['quota']}"
    )
