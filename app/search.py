# -*- coding: utf-8 -*-
"""联网搜索层（可插拔后端 + 查询改写）。

后端：
- kimi_pro   Kimi 联网搜索 Pro（返回按相关性排好的正文片段，适合问答）
- kimi_basic Kimi 联网搜索 Basic（标题+摘要，快、便宜）
- bocha      博查 Web Search（中文为主，返回结构化摘要）
- bing_cn    抓 cn.bing.com 结果页，免密钥兜底

为什么需要改写：Kimi/博查都按提交的 query 原样搜索，不会自动补全或改写，
口语问题（"今天有啥新闻"）直接送进去只会命中字面词。所以先用模型把问题
改写成带实体和时间的检索词，再交给搜索接口。
"""

import html
import json
import logging
import re
import threading
import time
from datetime import date

import requests
from openai import OpenAI

from . import config

log = logging.getLogger("feiyu.search")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
_TAG_RE = re.compile(r"<[^>]+>")


def _strip(s: str) -> str:
    return html.unescape(_TAG_RE.sub("", s or "")).strip()


def _cfg() -> dict:
    return config.load().get("search", {})


# ---------- 后端实现 ----------

def _kimi(query: str, max_results: int, pro: bool) -> list:
    cfg = _cfg()
    key = cfg.get("kimi_api_key", "")
    if not key:
        raise RuntimeError("未配置 search.kimi_api_key")
    endpoint = "/v1/tools/search_pro" if pro else "/v1/tools/search"
    resp = requests.post(
        "https://api.moonshot.cn" + endpoint,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json={"text_query": query, "limit": max_results, "timeout_seconds": 8},
        timeout=12,
    )
    resp.raise_for_status()
    data = resp.json()
    out = []
    for item in data.get("search_results") or []:
        chunks = item.get("chunks") or []
        body = " ".join(str(c.get("text", "")) for c in chunks[:3]).strip()
        snippet = body or item.get("snippet", "")
        out.append(
            {
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": snippet[:700],
            }
        )
    return out


def _kimi_pro(query: str, max_results: int) -> list:
    return _kimi(query, max_results, pro=True)


def _kimi_basic(query: str, max_results: int) -> list:
    return _kimi(query, max_results, pro=False)


def _bocha(query: str, max_results: int) -> list:
    cfg = _cfg()
    key = cfg.get("bocha_api_key", "")
    if not key:
        raise RuntimeError("未配置 search.bocha_api_key")
    resp = requests.post(
        "https://api.bocha.cn/v1/web-search",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json={"query": query, "count": max_results, "summary": True},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    pages = ((data.get("data") or {}).get("webPages") or {}).get("value") or []
    out = []
    for item in pages:
        out.append(
            {
                "title": item.get("name", ""),
                "url": item.get("url", ""),
                "snippet": (item.get("summary") or item.get("snippet") or "")[:700],
            }
        )
    return out


def _bing_cn(query: str, max_results: int) -> list:
    resp = requests.get(
        "https://cn.bing.com/search",
        params={"q": query, "setlang": "zh-Hans", "count": max_results},
        headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        timeout=8,
    )
    resp.raise_for_status()
    blocks = re.findall(r'<li class="b_algo".*?</li>', resp.text, re.S)
    out = []
    for b in blocks:
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
        if not m:
            continue
        url, title = m.group(1), _strip(m.group(2))
        p = re.search(r"<p[^>]*>(.*?)</p>", b, re.S)
        snippet = _strip(p.group(1)) if p else ""
        if url.startswith("http"):
            out.append({"title": title, "url": url, "snippet": snippet})
        if len(out) >= max_results:
            break
    return out


_BACKENDS = {
    "kimi_pro": _kimi_pro,
    "kimi_basic": _kimi_basic,
    "kimi": _kimi_pro,
    "bocha": _bocha,
    "bing_cn": _bing_cn,
}


# ---------- 查询改写 ----------

_DROP_PREFIX = re.compile(r"^(请问|帮我|麻烦|我想知道|想问一下|问一下|你知道|能不能|可以|你告诉我)+")
_DROP_WORD = re.compile(r"(今天|今晚|昨天|明天|现在|目前|最近|最新|实时|一下子|大概|大约|一下)")
_KEEP_TAIL = re.compile(r"(价格|多少钱|天气|汇率|股价|比分|赛程|新闻|地址|电话|官网|政策|规定)")


def rewrite_query(query: str) -> str:
    """把口语问题清成检索词。

    这里原来是调一次 LLM 改写，实测单这一步就吃掉 5-6 秒（18:46 那次：
    收到消息 6 秒后才开始检索）。检索词本来就要靠搜索引擎自己模糊匹配，
    不值得为它多等一次大模型往返，所以改成纯本地规则，零延迟。
    """
    q = str(query or "").strip()
    if not q:
        return q
    cfg = _cfg()
    if not cfg.get("rewrite", True):
        return q
    t = _DROP_PREFIX.sub("", q)
    t = re.sub(r"[？?！!。，,、]+$", "", t).strip()
    keep_tail = _KEEP_TAIL.search(t)
    t2 = _DROP_WORD.sub("", t).strip(" 　的是了")
    # 全是时间词（"今天怎么样"）就别删了，删完没词可搜
    if len(t2) < 3 and not keep_tail:
        return t
    return t2 or t


# ---------- 对外 ----------

def available(provider: str) -> bool:
    return provider in _BACKENDS


def search(query: str, max_results: int = 5, provider: str = None) -> list:
    cfg = _cfg()
    provider = provider or cfg.get("provider") or "bing_cn"
    fn = _BACKENDS.get(provider)
    if fn is None:
        log.warning("未知搜索后端 %s，退回 bing_cn", provider)
        fn = _bing_cn
    # 硬超时：搜索是"锦上添花"，绝不能因为它把一句闲聊拖到十几秒。
    # 超时就当没搜到，让模型凭已有知识答（比让人干等强）。
    limit = float(cfg.get("timeout") or 8)
    box = {}

    def _go(f):
        try:
            box["r"] = f(query, max_results)
        except Exception as exc:  # noqa: BLE001
            box["e"] = exc

    th = threading.Thread(target=_go, args=(fn,), daemon=True)
    t0 = time.time()
    th.start()
    th.join(limit)
    if th.is_alive():
        log.warning("搜索超过 %.0f 秒未返回，放弃本次检索（不影响回答）", limit)
        return []
    if "e" in box:
        exc = box["e"]
        log.warning("后端 %s 失败（%s），退回 bing_cn", provider, exc)
        if fn is not _bing_cn:
            try:
                return _bing_cn(query, max_results)
            except Exception as exc2:
                log.error("兜底搜索也失败: %s", exc2)
        return []
    log.info("检索完成 %.1fs", time.time() - t0)
    return box.get("r") or []


def format_for_prompt(results: list) -> str:
    if not results:
        return ""
    lines = ["以下是联网检索到的资料，回答时优先采用，并在结尾列出用到的来源序号："]
    for i, r in enumerate(results, 1):
        snippet = str(r.get("snippet") or "")[:400]
        lines.append(f"[{i}] {r['title']}\n    {snippet}\n    {r['url']}")
    return "\n".join(lines)
