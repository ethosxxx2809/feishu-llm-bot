# -*- coding: utf-8 -*-
"""按片名直接找"能点开就播"的页面。

FMHY 只收站点，所以 /找 只能给站；这里补一块真搜索：
打爱看机器人（ikanbot）的站内搜索，把结果页解析成「片名 + 播放页链接」，
点开就是选集和播放器，不用再自己站内搜一遍。

ikanbot 是聚合站（挂的是别人的片源），页面是服务端渲染的，正则就能拆，
不需要浏览器、不跑 JS。失败就给空，让上层退回"给站点"的老做法。
"""

from __future__ import annotations

import html as _html
import re
import time
import urllib.parse
import urllib.request

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
_BASE = "https://www.ikanbot.com"
_TIMEOUT = 7

# <a href="/play/886117" class="title-text">熊出没合集  2021</a>
_ITEM = re.compile(
    r'<a href="(/play/\d+)" class="title-text">(.*?)</a>'
    r'(?:\s*<span class="label"[^>]*>\[(\d+)条线路可播放\]</span>)?',
    re.S,
)
_EP = re.compile(r"第\s*\d{1,4}\s*[集话期]")
_SEASON = re.compile(r"第\s*[0-9一二三四五六七八九十]{1,2}\s*季")


def _fetch(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9", "Referer": _BASE + "/"},
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return resp.read().decode("utf-8", "ignore")


def _parse(html: str, limit: int) -> list[tuple[str, str, int]]:
    out: list[tuple[str, str, int]] = []
    seen = set()
    for m in _ITEM.finditer(html or ""):
        href, title, lines = m.group(1), m.group(2) or "", m.group(3)
        title = _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", title))).strip()
        if not title or href in seen:
            continue
        seen.add(href)
        out.append((title, _BASE + href, int(lines or 0)))
        if len(out) >= limit:
            break
    return out


def clean_name(q: str) -> str:
    """「哪里能看熊出没 第5集」→「熊出没」：去问句外壳和集数，只留片名。"""
    s = (q or "").strip()
    # 《沙丘》这个电影 / “沙丘”这部电影：书名号、引号、指示词都不是片名
    s = s.replace("《", " ").replace("》", " ").replace("〈", " ").replace("〉", " ")
    s = s.replace("「", " ").replace("」", " ").replace("『", " ").replace("』", " ")
    s = s.replace("“", " ").replace("”", " ").replace('"', " ")
    s = _EP.sub(" ", s)
    s = _SEASON.sub(" ", s)
    # 画质/类型/下载方式不是片名：4K、电影、下载站这些要剥掉
    s = re.sub(r"(?i)\b(4k|8k|1080p|720p|hdr|蓝光|高清|超清|中字|双语|国语|粤语)\b", " ", s)
    s = re.sub(r"^\s*(?:电影|电视剧|动漫|动画片|动画|剧|片子)\s*", " ", s)
    s = re.sub(r"(?:下载站|下载|在线观看|在线看|免费观看|资源站|迅雷|磁力|种子)\s*$", " ", s)
    s = re.sub(r"^\s*(?:请问|麻烦)?\s*(?:在)?\s*(?:哪里|哪儿|哪)\s*(?:能|可以|有)?\s*(?:看|找|下|下载)?\s*", " ", s)
    s = re.sub(r"^(?:帮我|帮忙|给我)?(?:找|搜|查)(?:一下|一哈)?", " ", s)
    s = re.sub(r"^(?:我)?(?:想|要)?(?:看下|看一下|看看)", " ", s)
    # 片名后面的“这个/这部电影/这部片子”是外壳，不是片名
    s = re.sub(r"(?:这个|这部|那部|该|此)?\s*(?:电影|影片|片子|电视剧|剧集|动漫|动画片|动画)\s*$", " ", s)
    s = re.sub(r"(?:在哪里?看|在哪看|能看吗|有吗|有没有|的资源|的资源吗)", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ，,。:：?？!！")
    return s or (q or "").strip()


def _core(q: str) -> str:
    """去掉「第几集/第几季」和标点，只留片名主干。"""
    s = _EP.sub(" ", q or "")
    s = _SEASON.sub(" ", s)
    return re.sub(r"[^\w\u4e00-\u9fa5]+", "", s).strip().lower()


def _keys(q: str) -> list[str]:
    core = _core(q)
    if len(core) < 2:
        return []
    ks = [core]
    if len(core) > 3:
        ks.append(core[:3])
    if core[-1:].isdigit():
        ks.append(core.rstrip("0123456789"))
    return [k for k in ks if len(k) >= 2]


def _relevant(title: str, q: str) -> bool:
    """ikanbot 是逐词模糊匹配，会把「不存在的…」也搜出一堆，得按片名主干回筛。"""
    keys = _keys(q)
    if not keys:
        return True
    t = re.sub(r"[^\w\u4e00-\u9fa5]", "", title or "").lower()
    return any(k in t for k in keys)


_YEAR_ANY = re.compile(r"(?:19|20)\d{2}")
_TITLE_TAIL = re.compile(r"(?:最终季|全集|合集|电影版|动画版|真人版|剧场版|大电影|国语版|粤语版|中字版|第[0-9一二三四五六七八九十]{1,3}[季部集])$")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _recency_key(title: str) -> tuple:
    """「最新的一部」排序用：年份大优先，同年份按第几季/部靠后优先。"""
    t = title or ""
    m = _YEAR_ANY.search(t)
    year = int(m.group()) if m else 0
    season = 0
    ms = re.search(r"第\s*([0-9]{1,2}|[一二三四五六七八九十]{1,2})\s*[季部]", t)
    if ms:
        raw = ms.group(1)
        season = int(raw) if raw.isdigit() else _CN_NUM.get(raw, 0)
    if "最终季" in t or "大结局" in t:
        season = max(season, 99)
    return (year, season)


def _strict_key(s: str) -> str:
    """片名严格归一：去集数/年份/「第X季」/合集等后缀，只留主干。"""
    t = _YEAR_ANY.sub("", _core(s))
    prev = None
    while t and t != prev:
        prev = t
        t = _TITLE_TAIL.sub("", t)
    return t


def _strict_relevant(title: str, q: str) -> bool:
    """裸片名走严格匹配：搜「量子力学」不能把电影《量子力学揭秘》当成结果。"""
    qk = _strict_key(q)
    if not qk:
        return True
    return _strict_key(title) == qk


def _variants(q: str) -> list[str]:
    """模糊搜索：原词 → 去掉「第几集/第几季」→ 去掉空格。"""
    out = [q]
    cut = q
    m = _EP.search(cut) or _SEASON.search(cut)
    if m:
        cut = (cut[: m.start()] + " " + cut[m.end():]).strip()
        if cut and cut != q:
            out.append(cut)
    if " " in q:
        out.append(q.replace(" ", ""))
    if len(q) > 4:
        out.append(q[:4])  # 太长时截前四个字再碰一次
    seen, uniq = set(), []
    for v in out:
        v = v.strip()
        if v and v not in seen:
            seen.add(v)
            uniq.append(v)
    return uniq[:3]


# 同一片名 90 秒内复用搜索结果：连问「第5集」「第6集」时省掉一次往返
_SCACHE: dict = {}


def search(q: str, limit: int = 6, strict: bool = False, latest: bool = False) -> list[tuple[str, str, int]]:
    """返回 [(片名(带年份), 播放页, 线路数)]，拿不到就空列表。

    strict=True：裸片名场景，只认片名主干完全对得上的（允许年份/第X季/合集后缀），
    避免把「量子力学」搜成电影《量子力学揭秘》。
    latest=True：用户说「最新的一部/最新一季」，按年份和季数从新到旧挑。
    """
    q = (q or "").strip()
    if not q:
        return []
    _now = time.time()
    _ck = (q, bool(strict), bool(latest))
    _hit = _SCACHE.get(_ck)
    if _hit and _now - _hit[0] < 300:
        return _hit[1][:limit]
    want = max(limit * 2, 10) if latest else limit
    got: list[tuple[str, str, int]] = []
    seen = set()
    for v in _variants(q):
        try:
            html = _fetch(_BASE + "/search?q=" + urllib.parse.quote(v))
            items = _parse(html, want if not strict else max(want * 3, 12))
        except Exception:
            continue
        for it in items:
            if it[1] in seen:
                continue
            if strict:
                if not _strict_relevant(it[0], q):
                    continue
            elif not _relevant(it[0], q):
                continue
            seen.add(it[1])
            got.append(it)
            if len(got) >= want:
                break
        if len(got) >= want:
            break
    if latest:
        # 最新的一部：年份新 > 季数大 > 播放线路多
        got.sort(key=lambda x: (_recency_key(x[0]), x[2] > 0, x[2]), reverse=True)
    else:
        # 有线路的排前面（能播），同名合集优先
        got.sort(key=lambda x: (-(x[2] > 0), -x[2]))
    out = got[:limit]
    _SCACHE[_ck] = (_now, out)
    if len(_SCACHE) > 300:
        for _k in sorted(_SCACHE, key=lambda k: _SCACHE[k][0])[:150]:
            _SCACHE.pop(_k, None)
    return out


def rich_text(q: str, items: list[tuple[str, str, int]]) -> str:
    lines = [f"▶ 「{q}」点开就播（爱看机器人，聚合片源）", ""]
    for i, (title, url, n) in enumerate(items, 1):
        tip = f"{n} 条线路" if n else "可播放"
        lines.append(f"{i}. {title}（{tip}）")
        lines.append(f"   {url}")
    lines.append("")
    lines.append("进去有选集；想看别的集数，直接选，不用再搜。")
    return "\n".join(lines)





# ---------- 集数直链：调爱看机器人的 /api/getResN ----------
# 播放页是服务端渲染的，点进去 JS 会带着 videoId/mtype 调这个接口拿「第几集$m3u8 地址」，
# 这里直接照做，用户点 /看 片名 第5集 就能拿到对应那一集的地址。

_EPNUM = re.compile(r"第\s*(\d{1,4})\s*[集话期]|(?:\bep?\s*)(\d{1,4})\b", re.I)
_ECACHE: dict = {}


def parse_epno(q: str) -> int:
    """从句子里的「第5集 / ep5 / E05」取出集号，没有就 0。"""
    m = _EPNUM.search(q or "")
    if not m:
        return 0
    try:
        return int(m.group(1) or m.group(2) or 0)
    except Exception:
        return 0


def _play_mtype(pid: str) -> int:
    try:
        html = _fetch(f"{_BASE}/play/{pid}")
        m = re.search(r'id="mtype"\s+value="(\d+)"', html)
        return int(m.group(1)) if m else 2
    except Exception:
        return 2


def _lines(pid: str) -> list[list[tuple[str, str]]]:
    """[线路][(第几集, m3u8)]，按站点给的顺序。"""
    import json as _json

    # 多数剧 mtype 都是 2，先按 2 试，省掉抓播放页那一趟；不成果再去看真身
    key = (pid, 2)
    now = time.time()
    hit = _ECACHE.get(key)
    if hit and now - hit[0] < 900:
        return hit[1]
    out = _fetch_lines(pid, 2)
    if not out:
        mtype = _play_mtype(pid)
        if mtype != 2:
            key = (pid, mtype)
            out = _fetch_lines(pid, mtype)
    _ECACHE[key] = (now, out)
    if len(_ECACHE) > 200:  # 每个条目是一整部剧的集表，留 60 部够了，别把内存越吃越满
        for _k in sorted(_ECACHE, key=lambda k: _ECACHE[k][0])[:30]:
            _ECACHE.pop(_k, None)
    return out


def _fetch_lines(pid: str, mtype: int) -> list[list[tuple[str, str]]]:
    import json as _json

    out: list[list[tuple[str, str]]] = []
    try:
        req = urllib.request.Request(
            f"{_BASE}/api/getResN?videoId={pid}&mtype={mtype}&token=",
            headers={"User-Agent": _UA, "Referer": f"{_BASE}/play/{pid}",
                     "X-Requested-With": "XMLHttpRequest",
                     "Accept-Language": "zh-CN,zh;q=0.9"},
        )
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "ignore")
        data = _json.loads(raw)
        for item in (data.get("data") or {}).get("list") or []:
            try:
                arr = _json.loads(item.get("resData") or "[]")
            except Exception:
                continue
            eps: list[tuple[str, str]] = []
            for a in arr:
                for seg in str(a.get("url") or "").split("#"):
                    if "$" not in seg:
                        continue
                    name, addr = seg.split("$", 1)
                    addr = addr.strip()
                    if addr.startswith("http"):
                        eps.append((name.strip(), addr))
            if eps:
                out.append(eps)
    except Exception:
        out = []
    return out


def _strict_ok(title: str, core: str) -> bool:
    """集数路径要更严：片名主干前 6 字（不足就全串）必须出现在标题里。

    否则「不存在的片子xyz」会被「不存在的罪人」这种蹭词的接走，用户会觉得在胡说。
    """
    if not core:
        return True
    t = re.sub(r"[^\w\u4e00-\u9fa5]", "", title or "").lower()
    n = 6 if len(core) >= 6 else len(core)
    return core[:n] in t


def episode(q: str, ep: int) -> dict | None:
    """按片名+集号拿直链：返回 {title, ep, page, total, lines, picks:[(序号,集名,url)]}。"""
    hits = search(clean_name(q), 5)
    if not hits:
        return None
    core = _core(clean_name(q))

    def _tcore(t: str) -> str:
        t = _SEASON.sub(" ", t or "")
        t = re.sub(r"(19|20)\d{2}", " ", t)
        return re.sub(r"[^\w\u4e00-\u9fa5]", "", t).lower()

    def _rank(item) -> tuple:
        tc = _tcore(item[0])
        if tc == core:
            return (0, 0)
        if tc.startswith(core) and len(tc) - len(core) <= 2:
            return (1, 0)
        return (2, 0)

    hits = sorted(hits, key=_rank)
    tried = 0
    fallback = None
    for title, url, _n in hits:
        if not _strict_ok(title, core):
            continue
        pid = (url or "").rstrip("/").split("/")[-1]
        if not pid.isdigit() or tried >= 3:
            break
        tried += 1
        lines = _lines(pid)
        if not lines:
            continue
        total = max(len(x) for x in lines)
        if 0 < ep <= total:
            picks = []
            for eps in lines:
                if 0 < ep <= len(eps):
                    picks.append((len(picks) + 1, eps[ep - 1][0], eps[ep - 1][1]))
            return {"title": title, "ep": ep, "page": f"{_BASE}/play/{pid}",
                    "total": total, "lines": len(lines), "picks": picks[:3]}
        if fallback is None:
            fallback = {"title": title, "ep": ep, "page": f"{_BASE}/play/{pid}",
                        "total": total, "lines": len(lines), "picks": []}
    return fallback
