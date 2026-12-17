# -*- coding: utf-8 -*-
"""磁力搜索：给片名，直接回磁力链。

FMHY 那种站点目录解决的是"去哪儿看"，搜具体片名永远是空的；
这里换成 BT 索引直查（apibay = The Pirate Bay 的公开 JSON 接口，不用 key），
返回名字、体积、做种数和磁力链，飞书里点开或复制就能用。

中文片名先翻成英文再查（索引站全是英文），翻译结果内存里缓存，一个片名只翻一次。
"""

from __future__ import annotations

import logging
import re
import time
import urllib.parse

import requests

from app import config

log = logging.getLogger("feiyu.magnet")

API = "https://apibay.org/q.php"
_TIMEOUT = 12
_CN = re.compile(r"[\u4e00-\u9fa5]")
_TR_CACHE: dict[str, str] = {}
_TR_LOCK_TIME: dict[str, float] = {}

TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
]


def _translate(q: str) -> str:
    """中文 → 英文作品名。只做一次，缓存在内存里。"""
    q = (q or "").strip()
    if not q or not _CN.search(q):
        return q
    if q in _TR_CACHE:
        return _TR_CACHE[q]
    try:
        llm = config.llm()
        key = str(llm.get("api_key") or "")
        base = str(llm.get("base_url") or "").rstrip("/")
        if not key or not base:
            return q
        r = requests.post(
            base + "/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json={
                "model": llm.get("model") or "deepseek-chat",
                "messages": [
                    {
                        "role": "system",
                        "content": "把用户给的作品名译成英文检索词（电影/剧/游戏/软件都可能是），"
                                   "保留年份和副标题，只输出英文本身，不要解释、不要引号。",
                    },
                    {"role": "user", "content": q},
                ],
                "max_tokens": 40,
                "temperature": 0,
            },
            timeout=12,
        )
        en = (r.json().get("choices") or [{}])[0].get("message", {}).get("content", "")
        en = (en or "").strip().strip('"“”').split("\n")[0][:80]
        if en:
            _TR_CACHE[q] = en
            return en
    except Exception as exc:
        log.warning("片名翻译失败，按原词搜: %s", exc)
    return q


def _size(n) -> str:
    try:
        v = float(n)
    except Exception:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{v:.1f} {unit}" if unit not in ("B", "KB") else f"{v:.0f} {unit}"
        v /= 1024
    return "?"


def magnet(info_hash: str, name: str) -> str:
    tr = "".join("&tr=" + urllib.parse.quote(t, safe="") for t in TRACKERS)
    dn = urllib.parse.quote(name or "file", safe="")
    return f"magnet:?xt=urn:btih:{info_hash}&dn={dn}{tr}"


def _fetch(query: str) -> list:
    try:
        r = requests.get(API, params={"q": query}, timeout=_TIMEOUT)
        data = r.json()
        return data if isinstance(data, list) else []
    except Exception as exc:
        log.warning("apibay 查询失败(%s): %s", query[:30], exc)
        return []


def search(q: str, limit: int = 6) -> tuple[str, list[dict]]:
    en = _translate(q)
    data = _fetch(en)
    # 多词查不到时放宽：先取前两个词，再取第一个词（"Dune Part Two" → "Dune"）
    if (not data or data[0].get("id") == "0") and len(en.split()) > 1:
        for cand in (" ".join(en.split()[:2]), en.split()[0]):
            data = _fetch(cand)
            if data and data[0].get("id") != "0":
                break
    if not data:
        return en, []
    rows = []
    for it in data:
        if not isinstance(it, dict) or it.get("id") == "0":
            continue
        try:
            seeds = int(it.get("seeders") or 0)
            leech = int(it.get("leechers") or 0)
        except Exception:
            seeds = leech = 0
        if seeds <= 0:  # 0 做种的基本下不动
            continue
        h = str(it.get("info_hash") or "").upper()
        name = str(it.get("name") or "").strip()
        if not h or not name:
            continue
        rows.append({
            "name": name,
            "hash": h,
            "seeds": seeds,
            "leech": leech,
            "size": _size(it.get("size")),
            "magnet": magnet(h, name),
        })
    rows.sort(key=lambda x: (-x["seeds"], x["name"].lower()))
    return en, rows[:limit]


def answer(q: str, limit: int = 5) -> str:
    q = (q or "").strip()
    if not q:
        return "发「/种 片名」或者直接说片名，比如：/种 沙丘、/种 熊出没。"
    t0 = time.time()
    en, rows = search(q, limit)
    if not rows:
        tip = f"（英文名：「{en}」）" if en and en != q else ""
        return (f"🧲 「{q}」没搜到{tip}。\n"
                "索引站基本只有英文名和正版发布组，试试：英文原名、带年份、或者换个关键词。")
    lines = [f"🧲 「{q}」→ 搜「{en}」，{len(rows)} 条（按做种排）", ""]
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}. {r['name'][:70]}")
        lines.append(f"   {r['size']}｜种子 {r['seeds']} / 下载 {r['leech']}")
        lines.append(f"   {r['magnet']}")
        lines.append("")
    lines.append(f"共 {time.time() - t0:.1f}s。磁力链复制到下载器即可，版权风险自负。")
    return "\n".join(lines)
