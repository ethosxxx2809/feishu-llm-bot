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

def rewrite_query(query: str) -> str:
    """把口语问题改写成检索词。失败就用原句，绝不因此中断。"""
    cfg = _cfg()
    if not cfg.get("rewrite", True):
        return query
    llm = config.llm()
    try:
        client = OpenAI(
            api_key=llm.get("api_key"),
            base_url=llm.get("base_url"),
            timeout=6,
        )
        prompt = (
            "把用户的问题改写成适合搜索引擎的中文查询词。\n"
            "要求：保留专有名词、地名、机构名；时效性问题补上具体年月；"
            "去掉“今天”“最新”这类口语和时间模糊词；只输出查询词本身，不要解释、不要引号。\n"
            f"今天是 {date.today().isoformat()}。\n\n问题：" + query
        )
        resp = client.chat.completions.create(
            model=llm.get("model"),
            messages=[{"role": "user", "content": prompt}],
            max_tokens=60,
            temperature=0.2,
        )
        out = (resp.choices[0].message.content or "").strip().strip('"“”')
        return out or query
    except Exception as exc:
        log.warning("查询改写失败，用原句检索: %s", exc)
        return query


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
    try:
        return fn(query, max_results)
    except Exception as exc:
        log.warning("后端 %s 失败（%s），退回 bing_cn", provider, exc)
        if fn is not _bing_cn:
            try:
                return _bing_cn(query, max_results)
            except Exception as exc2:
                log.error("兜底搜索也失败: %s", exc2)
        return []


def format_for_prompt(results: list) -> str:
    if not results:
        return ""
    lines = ["以下是联网检索到的资料，回答时优先采用，并在结尾列出用到的来源序号："]
    for i, r in enumerate(results, 1):
        snippet = str(r.get("snippet") or "")[:400]
        lines.append(f"[{i}] {r['title']}\n    {snippet}\n    {r['url']}")
    return "\n".join(lines)
