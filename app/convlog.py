# -*- coding: utf-8 -*-
"""统一对话轨迹：让聊天模型、分流 Agent 都能看到资源/图片/视频/办公任务发生过什么。

以前只有聊天链路和图片/表格会写 bot.HISTORY：
- 资源搜索、画图、视频、办公生成都不写，用户切换话题后模型“像失忆”；
- 办公生成线程用 bot.ask_llm 调内部提示词，会把几万字的内部 prompt 和 Markdown
  塞进用户对话历史，把真正的聊天内容挤掉。
这里提供：
1. note_turn(): 写一条简短的用户请求 + 助手结果摘要到 bot.HISTORY；
2. ask_internal(): 后台任务调用模型，不读写 bot.HISTORY，不污染用户对话。
"""
from __future__ import annotations

import logging

log = logging.getLogger("feiyu.convlog")

_MAX_USER = 320
_MAX_ASSISTANT = 600


def _limit(bot) -> int:
    try:
        rounds = int((getattr(bot, "LLM_CFG", {}) or {}).get("max_history_rounds", 24))
    except Exception:
        rounds = 24
    return max(40, rounds * 2)


def note_turn(chat_id: str, user_text: str, assistant_text: str = "") -> None:
    """把一次任务/资源/画图/办公交互写成两条简短历史，供后续聊天和分流引用。"""
    cid = str(chat_id or "").strip()
    if not cid:
        return
    u = " ".join(str(user_text or "").split())[:_MAX_USER]
    a = " ".join(str(assistant_text or "").split())[:_MAX_ASSISTANT]
    if not u and not a:
        return
    try:
        import bot

        with bot.HISTORY_LOCK:
            h = bot.HISTORY.setdefault(cid, [])
            if u:
                h.append({"role": "user", "content": u})
            if a:
                h.append({"role": "assistant", "content": a})
            lim = _limit(bot)
            if len(h) > lim:
                del h[: len(h) - lim]
    except Exception as exc:
        log.warning("写对话轨迹失败（不影响结果）: %s", exc)


def note_assistant(chat_id: str, assistant_text: str) -> None:
    """只补一条助手结果摘要（用于异步任务完成后更新上下文，不冒充用户发言）。"""
    cid = str(chat_id or "").strip()
    a = " ".join(str(assistant_text or "").split())[:_MAX_ASSISTANT]
    if not cid or not a:
        return
    try:
        import bot

        with bot.HISTORY_LOCK:
            h = bot.HISTORY.setdefault(cid, [])
            if h and h[-1].get("role") == "assistant":
                h[-1]["content"] = (str(h[-1].get("content") or "") + "；" + a)[:_MAX_ASSISTANT]
            else:
                h.append({"role": "assistant", "content": a})
            lim = _limit(bot)
            if len(h) > lim:
                del h[: len(h) - lim]
    except Exception as exc:
        log.warning("补写助手轨迹失败（不影响结果）: %s", exc)


def ask_internal(chat_id: str, prompt: str, system_prompt: str = "") -> str:
    """后台生成/改稿调用模型：独立单轮请求，不写用户聊天历史。

    与 bot.ask_llm 保持同样的模型通道、max_tokens 和温度配置，只是不带 HISTORY，
    避免内部提示词和整篇 Markdown 把用户真正的对话上下文挤掉。
    """
    try:
        import bot

        try:
            from . import router as _router

            if chat_id:
                _router.bind_chat(chat_id)
        except Exception:
            pass
        cfg = getattr(bot, "LLM_CFG", {}) or {}
        sys_p = system_prompt or cfg.get("system_prompt", "你是一个乐于助人的中文 AI 助手。")
        messages = [
            {"role": "system", "content": sys_p},
            {"role": "user", "content": str(prompt or "")},
        ]
        kwargs = {
            "model": cfg.get("model") or "deepseek-chat",
            "messages": messages,
            "max_tokens": int(cfg.get("max_output_tokens", 2048)),
            "timeout": int(cfg.get("timeout", 90)),
        }
        if "temperature" in cfg:
            kwargs["temperature"] = float(cfg["temperature"])
        comp = bot.llm_client.chat.completions.create(**kwargs)
        return ((comp.choices[0].message.content if comp.choices else "") or "").strip()
    except Exception as exc:
        log.warning("内部模型调用失败: %s", exc)
        return f"⚠️ 模型调用失败：{exc}"