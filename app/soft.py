# -*- coding: utf-8 -*-
"""找软件：给软件名，直接回能下的文章页。

FMHY 那套是英文站目录，中文软件名基本对不上，所以单独走这条路：
打三家国内软件站的站内搜索（WordPress 的 /?s=），把结果页拆成
「软件名 + 文章页链接」，点开就是下载说明和网盘/直链。

三家都实测过（2026-12，从西安电信）：423down、大眼仔旭、果核剥壳。
都带广告和推广，下载时注意取消捆绑勾选——这话得说在前面。
"""

from __future__ import annotations

import concurrent.futures
import html as _html
import json
import re
import time
import urllib.parse
import urllib.request

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
_TIMEOUT = 5

_SITES = [
    ("423down", "https://www.423down.com/?s={q}", "423down.com"),
    ("果核剥壳", "https://www.ghxi.com/?s={q}", "ghxi.com"),
    ("大眼仔旭", "https://www.dayanzai.me/?s={q}", "dayanzai.me"),
]

# 文章链接 + 标题：h2/h3 里都有，统一抓 a 标签
_A = re.compile(r'<a[^>]+href="(https?://(?:www\.)?%s/[^"#?]+\.html)"[^>]*?(?:title="([^"]*)")?[^>]*>([^<]{2,140})</a>')

# 简称 → 全名：软件圈都这么叫，直接搜简称会搜出一堆杂项
_ALIAS = {
    "ps": "Photoshop", "pr": "Premiere", "ae": "After Effects", "ai": "Illustrator",
    "au": "Audition", "lr": "Lightroom", "id": "InDesign", "达芬奇": "DaVinci Resolve",
    "大眼仔": "大眼仔旭", "obs": "OBS Studio", "idm": "Internet Download Manager",
    "qb": "qBittorrent", "7z": "7-Zip", "7zip": "7-Zip",
    "vscode": "Visual Studio Code", "vs": "Visual Studio",
    "chrome": "Google Chrome", "edge": "Microsoft Edge",
    "obs": "OBS Studio", "potplayer": "PotPlayer", "wps": "WPS Office",
    "qq": "QQ", "微信": "WeChat", "钉钉": "DingTalk", "剪映": "CapCut",
    "office": "Microsoft Office", "steam": "Steam", "notion": "Notion",
}


_CACHE: dict = {}
_WCACHE: dict = {}
_LAST_SAVE = 0.0
_CACHE_TTL = 7 * 86400  # 软件站结果一周内基本不变，留着比每次现抓快得多
_INDEX_PATH = None


def _index_path():
    global _INDEX_PATH
    if _INDEX_PATH is None:
        import os

        _INDEX_PATH = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "soft_index.json"
        )
    return _INDEX_PATH


def load_index() -> int:
    """启动时把上次的结果读回内存（软件站 + 官方源），重启后第一句 /下 也是 0 秒。"""
    try:
        import json

        with open(_index_path(), encoding="utf-8") as f:
            raw = json.load(f)
        n = 0
        for k, v in (raw or {}).items():
            try:
                ts, items = float(v[0]), [tuple(x) for x in v[1]]
                if not items:
                    continue
                if k.startswith("w:"):
                    _WCACHE[k[2:]] = (ts, items)
                else:
                    _CACHE[k[2:] if k.startswith("s:") else k] = (ts, items)
                n += 1
            except Exception:
                continue
        return n
    except Exception:
        return 0


def save_index() -> None:
    try:
        import json

        data = {}
        for k, v in list(_CACHE.items())[:400]:
            data["s:" + k] = [v[0], [list(x) for x in v[1]]]
        for k, v in list(_WCACHE.items())[:200]:
            data["w:" + k] = [v[0], [list(x) for x in v[1]]]
        with open(_index_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass


# 装机/常问的软件：启动时后台先抓好，用户一开口就是秒回
_HOT = ("微信", "QQ", "WPS", "钉钉", "飞书", "剪映", "Photoshop", "Premiere",
        "After Effects", "7-Zip", "WinRAR", "Chrome", "Edge", "IDM", "OBS Studio",
        "PotPlayer", "VS Code", "Typora", "Everything", "Notepad++", "Steam")

# 这些是新闻/评测标题，不是能下的页面
_NEWS = re.compile(r"(终于|宣布|动手|被曝光|新闻|评测|体验报告|开始加入)")


def _rank(title: str, q: str = "") -> int:
    t = (title or "").lower()
    k = _key(q)
    head = 1 if (k and (_key(t).startswith(k) or k in _key(t)[:12])) else 0
    # 标题开头就是这个词的排在前面（"钉钉"别被"…被钉钉…"那种文章挤上去）
    if re.search(r"v?\d+\.\d+", t):
        base = 0
    elif "版" in t or "download" in t:
        base = 1
    else:
        base = 2
    return base * 2 - head


def clean(q: str) -> str:
    """「下个剪映」「微信电脑版怎么下载」→「剪映」「微信电脑版」。"""
    s = (q or "").strip()
    s = re.sub(r"^(?:帮我|给我|麻烦)?(?:下个|下载|下|装个|安装|装|来个)", " ", s)
    s = re.sub(r"(?:怎么|如何|在哪|哪里)?(?:下载|安装|下)(?:啊|呀|呢)?$", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ，,。:：?？!！")
    return s or (q or "").strip()


def _key(s: str) -> str:
    """比对用：去掉空格、连字符、标点，"7-zip" 和 "7zip" 算同一个。"""
    return re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", (s or "").lower())


_CLEAN_SUFFIX = re.compile(r"\s*[-–|]\s*(?:423Down|果核剥壳|大眼仔旭|Dayanzai).*$", re.I)


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return resp.read().decode("utf-8", "ignore")


def _one(site: tuple[str, str, str], q: str, limit: int = 3) -> list[tuple[str, str, str]]:
    name, tpl, host = site
    try:
        html = _fetch(tpl.format(q=urllib.parse.quote(q)))
    except Exception:
        return []
    pat = re.compile(_A.pattern % re.escape(host), re.S)
    out, seen = [], set()
    low = _key(q)
    for m in pat.finditer(html or ""):
        url, title, text = m.group(1), m.group(2) or "", m.group(3) or ""
        title = _html.unescape(re.sub(r"\s+", " ", title or text)).strip()
        title = _CLEAN_SUFFIX.sub("", title)
        if not title or url in seen or len(title) < 3:
            continue
        if _NEWS.search(title):
            continue
        if low:
            if len(low) <= 3:
                # 短词要当独立词看，不然 "ps" 会命 middle 里的 "snapShot"
                if not re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(low), (title or "").lower()):
                    continue
            elif low not in _key(title) and low not in _key(text):
                continue
        seen.add(url)
        out.append((name, title, url))
        if len(out) >= limit:
            break
    return out


def search(q: str, limit: int = 6) -> list[tuple[str, str, str]]:
    """返回 [(站点, 标题, 文章页)]：三家并发，谁先回先用，6 秒硬截止。"""
    q = clean(q)
    if not q:
        return []
    now = time.time()
    hit = _CACHE.get(q)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1][:limit]

    got: list[tuple[str, str, str]] = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=3)
    futs = [pool.submit(_one, site, q) for site in _SITES]
    deadline = now + 6.0
    pending = set(futs)
    while pending and len(got) < limit * 2:
        left = deadline - time.time()
        if left <= 0:
            break
        done, pending = concurrent.futures.wait(
            pending, timeout=left, return_when=concurrent.futures.FIRST_COMPLETED)
        for f in done:
            try:
                got.extend(f.result() or [])
            except Exception:
                continue
    pool.shutdown(wait=False)  # 不等慢站：慢的那个线程自己跑完就丢

    got.sort(key=lambda x: _rank(x[1], q))  # 有版本号的排前，资讯类排后
    seen, by = set(), {}
    for item in got:
        key = re.sub(r"\W+", "", item[1])[:24]
        if key in seen:
            continue
        seen.add(key)
        by.setdefault(item[0], []).append(item)
    out: list[tuple[str, str, str]] = []
    while len(out) < limit and any(by.values()):
        for site, _, _ in _SITES:
            if by.get(site) and len(out) < limit:
                out.append(by[site].pop(0))

    if out:
        _CACHE[q] = (time.time(), list(out))
    if len(_CACHE) > 400:
        for _k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:100]:
            _CACHE.pop(_k, None)
    global _LAST_SAVE
    if time.time() - _LAST_SAVE > 20:
        _LAST_SAVE = time.time()
        save_index()
    if len(_CACHE) > 300:
        for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:150]:
            _CACHE.pop(k, None)
    return out




# 头部软件的官方下载页（winget 索引不全，这几个写死最稳）
_OFFICIAL_PAGE = {
    "微信": ("微信", "https://pc.weixin.qq.com/"),
    "wechat": ("微信", "https://pc.weixin.qq.com/"),
    "qq": ("QQ", "https://im.qq.com/pcqq"),
    "钉钉": ("钉钉", "https://www.dingtalk.com/download"),
    "dingtalk": ("钉钉", "https://www.dingtalk.com/download"),
    "飞书": ("飞书", "https://www.feishu.cn/download"),
    "chrome": ("Google Chrome", "https://www.google.cn/chrome/"),
    "edge": ("Microsoft Edge", "https://www.microsoft.com/edge"),
    "wps": ("WPS Office", "https://www.wps.cn/"),
    "网易云": ("网易云音乐", "https://music.163.com/#/download"),
    "everything": ("Everything", "https://www.voidtools.com/zh-cn/downloads/"),
}

_WINGET = "https://api.winget.run/v2/packages?query={q}&ensureContains=true&take=40"
_WCACHE: dict = {}
_WORD = re.compile(r"[^a-z0-9]+")


def _wnorm(x: str) -> str:
    return _WORD.sub("", (x or "").lower())


def _wscore(pkg: dict, key: str) -> int:
    """名字对得上的才要：同名 > 名字首词/尾词 > 包含 > 包名段。"""
    latest = pkg.get("Latest") or {}
    raw = (latest.get("Name") or "")
    nname = _wnorm(raw)
    words = re.findall(r"[a-z0-9]+", raw.lower())
    segs = [_wnorm(x) for x in str(pkg.get("Id") or "").split(".")]
    has_cn = bool(re.search(r"[\u4e00-\u9fa5]", raw))
    if not has_cn and nname and nname == key:
        return 100
    ascii_name = bool(re.fullmatch(r"[A-Za-z0-9 ._+\-()]+", raw or ""))
    if ascii_name and words and len(words) > 1 and _wnorm(words[0]) == key:
        return 85
    if len(words) > 1 and _wnorm(words[-1]) == key:
        return 80
    if not has_cn and nname and key in nname:
        return 40
    if key in segs:
        return 75
    if any(key == _wnorm(t) for t in (latest.get("Tags") or [])):
        return 20
    return 0


def official(q: str, limit: int = 2) -> list[tuple[str, str, str, str]]:
    """返回 [(名称, 官网, 包ID, 版本)]：winget 里能一键装的官方包。"""
    q = clean(q)
    if not q:
        return []
    key = _wnorm(_ALIAS.get(q.lower(), q))
    if len(key) < 2:
        return []
    page = _OFFICIAL_PAGE.get(q.lower()) or _OFFICIAL_PAGE.get(key)
    if page:
        return [(page[0], page[1], "", "")]
    now = time.time()
    hit = _WCACHE.get(key)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1][:limit]
    try:
        req = urllib.request.Request(_WINGET.format(q=urllib.parse.quote(_ALIAS.get(q.lower(), q))),
                                     headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return []
    scored = []
    for pkg in data.get("Packages") or []:
        sc = _wscore(pkg, key)
        if sc >= 70:
            scored.append((sc, pkg))
    scored.sort(key=lambda x: -x[0])
    out = []
    for sc, pkg in scored[:limit]:
        latest = pkg.get("Latest") or {}
        out.append((latest.get("Name") or pkg.get("Id"), latest.get("Homepage") or "",
                    pkg.get("Id") or "", (pkg.get("Versions") or [""])[0]))
    _WCACHE[key] = (now, out)
    global _LAST_SAVE
    if time.time() - _LAST_SAVE > 20:
        _LAST_SAVE = time.time()
        save_index()
    if len(_WCACHE) > 80:
        for _k in sorted(_WCACHE, key=lambda k: _WCACHE[k][0])[:40]:
            _WCACHE.pop(_k, None)
    return out

def answer(q: str, limit: int = 6) -> str:
    q = (q or "").strip()
    if not q:
        return "发「/下 软件名」，比如：/下 Photoshop、/下 剪映。"
    name = clean(q)
    alias = _ALIAS.get(name.lower())
    # 官方源和三站搜索同时跑，别一个等一个
    off, items = [], []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    f_off = pool.submit(official, name, 2)
    f_items = pool.submit(search, alias or name, limit)
    # 官方源秒回的话，搜索最多再等 1.2 秒就收网；官方源没有才等满 4.5 秒
    try:
        off = f_off.result(timeout=3.0) or []
    except Exception:
        off = []
    try:
        items = f_items.result(timeout=(1.2 if off else 3.5)) or []
    except Exception:
        items = []
    pool.shutdown(wait=False)

    if not off and not items:
        return (f"🔍 「{name}」官方源和三家软件站都没搜到。\n"
                "· 换英文名/简称再试（/下 photoshop）\n"
                f"· 要是找片子：/看 {name}（在线）或 /种 {name}（磁力）")

    head = f"⬇ 「{name}」"
    if alias:
        head += f"（{alias}）"
    lines = [head, ""]

    if off:
        lines.append("【官方版 · 最稳】")
        for _n, home, pid, _v in off:
            lines.append(f"· {_n}")
            if home:
                lines.append(f"  官网 {home}")
            if pid:
                lines.append(f"  Windows 一键装：winget install {pid}")
        lines.append("")

    if items:
        lines.append("【第三方站（绿色版/破解版，广告和捆绑自己留意）】")
        for i, (site, title, url) in enumerate(items, 1):
            lines.append(f"{i}. {title}")
            lines.append(f"   {site}｜{url}")
        lines.append("")

    official_hit = any(re.search(r"(官方|正式版|电脑版|PC版|安卓版|APP版)", t) for _, t, _ in items)
    if items and not official_hit and not off:
        lines.append("这几条里没看到官方安装包——要原版就去搜「软件名 官网」。")
    lines.append("官方版没有版本号提示，装了会自己更新；第三方站的是离线包装版。")
    return "\n".join(lines)


def warm_hot(limit: int = 6) -> int:
    """后台把常问软件先抓好；每个之间歇 1.5 秒，别把人家站当靶子打。"""
    import time as _t

    done = 0
    for name in _HOT:
        if name in _CACHE:
            continue
        try:
            if not search(name, limit):
                _t.sleep(1.0)
                search(name, limit)
            if not official(name, 2):
                _t.sleep(1.0)
                official(name, 2)
            done += 1
        except Exception:
            pass
        _t.sleep(1.5)
    save_index()
    return done
