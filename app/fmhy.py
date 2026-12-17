# -*- coding: utf-8 -*-
"""FMHY 资源目录检索：像搜索机器人一样"报站点、不报文件"。

FMHY（Free Media Heck Yeah）是一份志愿者维护的免费资源站清单，16000+ 条，
分 24 个页面（影视/动漫/音乐/软件/书/游戏/AI…）。它自己不放任何文件，
所以这里只回答"去哪儿看/去哪儿下"，不产出链接直链、不碰版权内容。

数据来源：npm 包 fmhy-mcp 里的预构建索引（data/index.json.gz），
定期更新只需换这个文件，代码不用动。
"""

from __future__ import annotations

import gzip
import json
import os
import re
import threading

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PATH = os.path.join(_ROOT, "data", "fmhy.json.gz")

_lock = threading.Lock()
_state = {"items": None, "mtime": 0.0}

# 中文说法 → 英文检索词。FMHY 全英文，不翻译就只能靠片名硬碰。
_CN = {
    "电影": "movie movies streaming film",
    "影视": "movie movies streaming film tv",
    "剧": "tv series show streaming",
    "电视剧": "tv series streaming",
    "美剧": "tv series streaming",
    "动漫": "anime manga",
    "动画": "anime animation",
    "番剧": "anime",
    "漫画": "manga comics",
    "音乐": "music audio song",
    "歌": "music song",
    "小说": "books novel reading",
    "电子书": "books ebook reading",
    "书": "books reading",
    "教材": "books textbook",
    "软件": "software tools apps",
    "工具": "tools software utilities",
    "游戏": "games gaming",
    "手游": "games android",
    "字幕": "subtitles subs",
    "下载": "download",
    "网盘": "cloud drive storage",
    "看": "streaming watch",
    "免费": "free",
    "在线": "online streaming",
    "破解": "cracked piracy",
    "去水印": "watermark",
    "图片": "images pictures",
    "壁纸": "wallpapers",
    "AI": "ai chatbot",
    "人工智能": "ai chatbot",
    "系统": "windows linux os",
    "安卓": "android apk",
    "苹果": "ios mac",
    "学习": "education learning",
    "教程": "tutorial course",
    "论文": "papers research",
    "种子": "torrent",
    "磁力": "torrent magnet",
    "直播": "live streaming",
    "体育": "sports",
    "足球": "sports football",
    "动漫下载": "anime download",
}

_SPECIFIC = {
    "anime", "manga", "movie", "movies", "book", "books", "ebook", "ebooks",
    "software", "torrent", "torrents", "game", "games", "ai", "subtitle", "subtitles",
    "music", "audio", "android", "apk", "streaming",
}

_SECTION_HOT = re.compile(r"(download|site|aggregat|stream|torrent|reader|search)", re.I)

_PUNCT = re.compile(r"[^\w\u4e00-\u9fa5]+", re.U)

# 这些词只表示"类型/画质/下载方式"，不能拿来当片名匹配，否则搜"奥本海默"会命中一堆通用站
_GENERIC_TOKENS = {
    "电影", "movie", "movies", "film", "films", "影视", "视频", "video", "videos",
    "电视剧", "剧", "tv", "动漫", "anime", "动画", "动画片", "番剧", "短片",
    "纪录片", "综艺", "4k", "8k", "1080p", "720p", "hdr", "高清", "超清", "蓝光",
    "中字", "双语", "下载", "download", "下载站", "在线", "online", "免费", "free",
    "资源", "磁力", "torrent", "种子", "软件", "software", "app", "apps",
    "工具", "tools", "游戏", "game", "games", "网站", "站", "最新", "推荐",
}
_QUALITY = re.compile(r"(?i)\b(4k|8k|1080p|720p|hdr|hd|蓝光|高清|超清|枪版|中字|双语|国语|粤语)\b")
_SHELL = re.compile(r"^(?:帮我|给我|帮忙|请问)?\s*(?:找|搜|查|下载|在线看|看)(?:一下|下)?\s*")
_NOISE_TAIL = re.compile(r"(?:下载站|下载|在线观看|在线看|在线|免费观看|资源站|资源|迅雷|磁力|种子|网盘)")


def _title_of(q: str) -> str:
    """从「找 4K 电影 奥本海默 下载站」里剥出「奥本海默」，给站内搜索用。"""
    s = _QUALITY.sub(" ", q or "")
    s = _SHELL.sub(" ", s)
    s = _TYPE_WORDS.sub(" ", s)
    s = _NOISE_TAIL.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip(" ，,。:：!！?？")
_CN_CHAR = re.compile(r"[\u4e00-\u9fa5]")


def _ad_flag(tags: list[str]) -> int:
    """1 = 明说带广告；-1 = 明确无弹窗/无跳转；0 = 没说。"""
    low = " ".join(tags).lower()
    if "w/ ads" in low or "with ads" in low or "ads" == low.strip():
        return 1
    if ("popup" in low or "pop up" in low) and "free" in low:
        return -1
    if "no ads" in low or "ad-free" in low or "adblock" in low:
        return -1
    return 0


def _norm(s: str) -> str:
    return _PUNCT.sub(" ", str(s or "").lower()).strip()


def _tokens(q: str) -> list[str]:
    """中英混合查询 → 检索词列表。中文按词典展开，也保留原词。"""
    q = _norm(q)
    if not q:
        return []
    out: list[str] = []
    for w in q.split():
        if _CN_CHAR.search(w):
            hit = False
            for k, v in _CN.items():
                if k and k in w:
                    out.extend(v.split())
                    hit = True
            if not hit:
                out.append(w)  # 中文片名/作者名，直接拿去碰
        else:
            if len(w) >= 2:
                out.append(w)
    seen, uniq = set(), []
    for t in out:
        if t in _GENERIC_TOKENS:
            continue
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq[:12]


def load() -> list[dict]:
    # 目录换了文件就自动重载，不用重启服务（定时更新脚本只管换文件）
    try:
        mt = os.path.getmtime(_PATH)
    except Exception:
        mt = 0.0
    with _lock:
        if _state["items"] is not None and _state["mtime"] == mt:
            return _state["items"]
        items: list[dict] = []
        try:
            opener = gzip.open if _PATH.endswith(".gz") else open
            with opener(_PATH, "rt", encoding="utf-8") as fh:
                raw = json.load(fh)
            pages = {p.get("slug"): p.get("title") or p.get("slug") for p in raw.get("pages") or []}
            for idx, e in enumerate(raw.get("entries") or []):
                name = str(e.get("name") or "").strip()
                url = str(e.get("primaryUrl") or "").strip()
                if not name or not url:
                    continue
                tags = e.get("tags") or []
                items.append({
                    "name": name,
                    "url": url,
                    "page": pages.get(e.get("page"), e.get("page") or ""),
                    "section": str(e.get("section") or ""),
                    "tags": [str(t) for t in tags][:12],
                    "index": bool(e.get("isIndex")),
                    "_ads": _ad_flag([str(t) for t in tags]),
                    "_slug": str(e.get("page") or ""),
                    "_idx": idx,
                    "_page_title": _norm(pages.get(e.get("page"), "") or ""),
                    "_hay": _norm(" ".join([name, str(e.get("section") or ""),
                                            " ".join(str(t) for t in tags),
                                            pages.get(e.get("page"), "") or ""])),
                    "_name": _norm(name),
                })
        except Exception:
            items = []
        _state["items"] = items
        _state["mtime"] = mt
        return items


def search(q: str, limit: int = 8) -> list[dict]:
    toks = _tokens(q)
    if not toks:
        return []
    slug = _cat_of(q)
    hits = []
    for it in load():
        name = it["_name"]
        hay = it["_hay"]
        score = 0
        matched = 0
        for t in toks:
            if t in name:
                score += 4
                matched += 1
            elif t in hay:
                score += 1
                matched += 1
        if not score:
            continue
        # 覆盖的词越多越靠前；同样覆盖数下，命中名称的优先
        score += matched * 3
        if any(t in _SPECIFIC and t in _norm(it["section"]) for t in toks):
            score += 3  # 分类名直接对上的，比只在标签里蹭到的更相关
        if slug and it["_slug"] == slug:
            score += 6  # 问"电子书"就优先 reading 页，别把阿拉伯语书站顶上来
            # 同一页里，"下载站/聚合站"比"工具/影评"更像用户想要的资源站
            if _SECTION_HOT.search(it["section"]):
                score += 4
        if it["index"]:
            score -= 2  # 目录页本身信息量低
        if it["_ads"] > 0:
            score -= 8  # 满屏广告的站，能不给就不给
        elif it["_ads"] < 0:
            score += 4
        hits.append((score, it))
    # 分数相同就按官方列表顺序（前面的就是官方更推荐的）
    hits.sort(key=lambda x: (-x[0], x[1]["_idx"]))
    return [it for _, it in hits[:limit]]


def _ranked(q: str) -> list[dict]:
    """和 search 同一套打分，但返回全部命中（分页要用完整列表）。"""
    toks = _tokens(q)
    if not toks:
        return []
    slug = _cat_of(q)
    hits = []
    for it in load():
        name = it["_name"]
        hay = it["_hay"]
        score = 0
        matched = 0
        for t in toks:
            if t in name:
                score += 4
                matched += 1
            elif t in hay:
                score += 1
                matched += 1
        if not score:
            continue
        score += matched * 3
        if any(t in _SPECIFIC and t in _norm(it["section"]) for t in toks):
            score += 3
        if slug and it["_slug"] == slug:
            score += 6
            if _SECTION_HOT.search(it["section"]):
                score += 4
        if it["index"]:
            score -= 2
        if it["_ads"] > 0:
            score -= 8
        elif it["_ads"] < 0:
            score += 4
        hits.append((score, it))
    hits.sort(key=lambda x: (-x[0], x[1]["_idx"]))
    return [it for _, it in hits]


# 分类候选池常驻内存：目录是静态的，没必要每次翻 1.6 万条再筛一遍（0.8s → 0ms）
_POOL_CACHE: dict = {}
_POOL_TTL = 3600.0


def _cat_pool(slug: str, sub: str = "") -> list[dict]:
    """某个分类的完整候选池，顺序就是显示顺序。"""
    import re as _r
    import time as _t

    ck = f"{slug}|{sub}"
    hit = _POOL_CACHE.get(ck)
    if hit and _t.time() - hit[0] < _POOL_TTL:
        return hit[1]

    hint = _r.compile(_CAT_HINT.get(slug, r"(download|site|stream)"), _r.I)
    pool = by_category(slug, 400)
    if sub:
        sub_re = _r.compile(sub, _r.I)
        only = [it for it in pool if sub_re.search(it["section"]) or sub_re.search(it["name"])]
        if len(only) >= 3:
            pool = only
    pool.sort(key=lambda it: (it["_ads"] > 0, 0 if hint.search(it["section"]) else 1, it["_idx"]))
    out = pool[:60]
    _POOL_CACHE[ck] = (_t.time(), out)
    if len(_POOL_CACHE) > 60:
        for _k in list(_POOL_CACHE)[:30]:
            _POOL_CACHE.pop(_k, None)
    return out


def _paginate(pool: list[dict], page: int, per: int) -> tuple[list[dict], int, int]:
    pages = max(1, (len(pool) + per - 1) // per)
    page = min(max(1, int(page or 1)), pages)
    return pool[(page - 1) * per: page * per], page, pages


def _render(head: str, pool: list[dict], page: int, per: int) -> tuple[str, int]:
    items, page, pages = _paginate(pool, page, per)
    if not items:
        return (head + "\n\n这一类还没取到，换个说法试试：/找 电影、/找 动漫、/找 软件。"), 1
    lines = [head, ""]
    for i, it in enumerate(items, 1):
        n = (page - 1) * per + i
        tags = "、".join([t for t in it["tags"] if "http" not in t][:2])
        if it["_ads"] > 0:
            tags = (tags + "｜⚠ 站内带广告").strip("｜")
        elif it["_ads"] < 0:
            tags = (tags + "｜✓ 无弹窗").strip("｜")
        where = it["page"] or "FMHY"
        if it["section"]:
            where += f" › {it['section']}"
        lines.append(f"{n}. {it['name']}（{where}）")
        if tags:
            lines.append(f"   {tags}")
        lines.append(f"   {it['url']}")
    lines.append("")
    if pages > 1:
        lines.append(f"第 {page}/{pages} 页　下一页：/翻　上一页：/回")
    lines.append("站点目录，不是文件本身；能不能打开看你的网络。")
    return "\n".join(lines), pages


def format_text(q: str, items: list[dict]) -> str:
    if not items:
        return (f"🔍 「{q}」在 FMHY 目录里没对上。\n"
                "换个英文名或更短的词试试（比如 dune、anime、subtitle）。")
    lines = [f"🔍 「{q}」找到 {len(items)} 个站", ""]
    for i, it in enumerate(items, 1):
        tags = "、".join([t for t in it["tags"] if "http" not in t][:2])
        if it["_ads"] > 0:
            tags = (tags + "｜⚠ 站内带广告").strip("｜")
        elif it["_ads"] < 0:
            tags = (tags + "｜✓ 无弹窗").strip("｜")
        where = it["page"] or "FMHY"
        if it["section"]:
            where += f" › {it['section']}"
        lines.append(f"{i}. {it['name']}（{where}）")
        if tags:
            lines.append(f"   {tags}")
        lines.append(f"   {it['url']}")
    lines.append("")
    lines.append("这些是站点目录，不是文件本身；能不能打开看你的网络。")
    return "\n".join(lines)


_CATS = {
    # 专类放前面：同一句话同时命中"工具"和"修图"时，专类赢
    "ai": ("AI 工具", ["ai", "人工智能", "大模型", "chatgpt", "绘画"]),
    "image-tools": ("图片/修图/壁纸", ["图片", "照片", "修图", "抠图", "去背景", "壁纸", "海报", "p图",
                                      "图片编辑", "图像", "模板", "字体", "设计", "photoshop",
                                      "image", "photo", "wallpaper", "template", "font"]),
    "video-tools": ("视频剪辑/压制", ["视频剪辑", "剪辑", "压制", "转码", "格式转换", "转换", "录屏", "字幕压制", "视频工具",
                                    "video edit", "encode", "converter"]),
    "text-tools": ("文字/OCR/翻译", ["文字", "ocr", "文字识别", "翻译", "文档转换", "pdf转换", "pdf", "word", "office",
                                    "text", "translate", "converter"]),
    "file-tools": ("文件工具", ["文件", "压缩", "解压", "重命名", "批量改名", "文件管理",
                                "file", "unzip", "renamer"]),
    "system-tools": ("系统工具", ["系统优化", "清理", "开机启动", "分区", "驱动", "system", "cleaner"]),
    "internet-tools": ("浏览器/扩展", ["浏览器", "扩展", "插件", "油猴", "userscript", "browser",
                                      "extension", "tampermonkey"]),
    "privacy": ("去广告/隐私/代理", ["去广告", "广告拦截", "隐私", "代理", "机场", "adblock", "privacy",
                                   "vpn", "proxy"]),
    "developer-tools": ("开发者工具", ["开发", "编程", "代码", "developer", "ide", "vscode", "api"]),
    "social-media-tools": ("社媒下载", ["社媒", "无水印", "b站下载", "油管下载", "ins下载", "tiktok",
                                      "youtube download", "instagram"]),
    "video": ("电影/剧/在线看", ["电影", "影视", "看片", "追剧", "剧", "电视剧", "美剧", "日剧", "韩剧",
                              "在线看", "视频", "动漫", "番剧", "anime", "streaming", "movie", "movies", "tv"]),
    "audio": ("音乐/音频", ["音乐", "歌", "歌曲", "音频", "听歌", "music", "audio", "song"]),
    "reading": ("电子书/漫画", ["书", "电子书", "小说", "漫画", "教材", "文献", "ebook", "books",
                              "manga", "comic", "novel"]),
    "downloading": ("软件下载", ["软件", "工具", "程序", "破解", "软件站", "software", "tools", "apps"]),
    "gaming": ("游戏下载", ["游戏", "单机", "手游", "游戏下载", "game", "games"]),
    "mobile": ("安卓 APK", ["安卓", "apk", "手机应用", "android"]),
    "torrenting": ("种子/磁力站", ["种子", "磁力", "bt", "torrent", "magnet"]),
    "storage": ("网盘/存储", ["网盘", "云盘", "存储", "drive", "cloud", "storage"]),
    "educational": ("纪录片/学习", ["纪录片", "综艺", "课程", "学习", "听力", "英语", "教程",
                                          "documentary", "course", "learning"]),
    "misc": ("索引站/合集", ["索引", "合集", "导航", "index", "indexes"]),
}


def _cat_of(q: str) -> str | None:
    t = _norm(q)
    if not t:
        return None
    best, best_key = None, (0, 0)
    for order, (slug, (_, words)) in enumerate(_CATS.items()):
        for w in words:
            w = _norm(w)
            # 词越长越具体；同长就选排在前面的专类
            if w and w in t:
                key = (len(w), -order)
                if key > best_key:
                    best, best_key = slug, key
    return best


def by_category(slug: str, limit: int = 10) -> list[dict]:
    """某个页面里的前排站点：官方列表本身就是按推荐顺序排的，取前面的就够。"""
    out = []
    for it in load():
        if it["_slug"] == slug and not it["index"]:
            out.append(it)
            if len(out) >= limit:
                break
    return out


_CAT_HINT = {
    "image-tools": r"(edit|tool|upscal|remove|generat)",
    "video-tools": r"(edit|tool|encode|convert|record)",
    "text-tools": r"(ocr|tool|translat|text)",
    "file-tools": r"(tool|file|compress|manage)",
    "system-tools": r"(tool|clean|optimiz|system)",
    "internet-tools": r"(extension|addon|userscript|tool|browser)",
    "privacy": r"(adblock|privacy|vpn|proxy|filter)",
    "developer-tools": r"(tool|ide|editor|api|community)",
    "social-media-tools": r"(download|tool|instagram|tiktok|youtube)",
    "video": r"(stream|download|aggregat)",
    "reading": r"(book|ebook|download|library|comic)",
    "audio": r"(stream|download|music)",
    "downloading": r"(site|download|freeware)",
    "gaming": r"(download|site|repack)",
    "torrenting": r"(torrent|aggregat)",
    "mobile": r"(apk|store|download)",
}


_TYPE_WORDS = re.compile(
    r"(电影|影视|纪录片|综艺|动画片|动漫|番剧|剧|电子书|书|小说|漫画|软件|工具|游戏|种子|磁力|资源|"
    r"图片|照片|修图|抠图|壁纸|海报|剪辑|转码|录屏|文字|识别|翻译|文档|文件|压缩|系统|清理|"
    r"浏览器|扩展|插件|去广告|隐私|代理|开发|编程|模板|字体|设计|安卓|apk|网盘|音乐|歌|教程|"
    r"ai|movie|movies|anime|book|books|software|tools|game|games|"
    r"torrent|torrents|music|audio|streaming|tv|image|photo)", re.I)


def warm_pools() -> int:
    """启动时把每个分类的候选池先算好，第一句 /找 也不用等那 0.2 秒。"""
    n = 0
    for slug in _CAT_HINT:
        try:
            _cat_pool(slug)
            n += 1
        except Exception:
            pass
    return n


def is_type_query(q: str) -> bool:
    """整句就是个类型词（"动漫""电子书"）——只问去哪，不指名具体作品。"""
    slug = _cat_of(q)
    if not slug:
        return False
    return not _TYPE_WORDS.sub(" ", _norm(q)).strip()


_SUB = (
    ("anime", r"(anime|manga|dub|sub)"),
    ("manga", r"(manga|comic)"),
)


def category_text(slug: str, limit: int = 10, sub: str = "") -> str:
    label = _CATS.get(slug, ("", []))[0] or slug
    import re as _r

    hint = _r.compile(_CAT_HINT.get(slug, r"(download|site|stream)"), _r.I)
    pool = by_category(slug, 60)
    if sub:
        sub_re = _r.compile(sub, _r.I)
        only = [it for it in pool if sub_re.search(it["section"]) or sub_re.search(it["name"])]
        if len(only) >= 3:
            pool = only
    # 先放"真能拿到东西"的章节，再放工具/影评/新闻类
    pool.sort(key=lambda it: (it["_ads"] > 0, 0 if hint.search(it["section"]) else 1, it["_idx"]))
    items = pool[:limit]
    if not items:
        return f"「{label}」这一类暂时没取到，发 /找 换个说法试试。"
    lines = [f"🔍 {label}：FMHY 推荐 {len(items)} 个站", ""]
    for i, it in enumerate(items, 1):
        lines.append(f"{i}. {it['name']} — {it['section']}")
        lines.append(f"   {it['url']}")
    lines.append("")
    lines.append(f"完整列表：https://fmhy.net/{slug}")
    lines.append("站是公开目录里的，能不能打开看你的网络；具体某部片子自己站内搜。")
    return "\n".join(lines)


# 看起来是软件/工具名，而不是片名——资源模式下别拿它去搜影视站
_SOFT_WORDS = re.compile(
    r"(软件|工具|插件|扩展|安装包|破解版|绿色版|exe|apk|"
    r"剪映|capcut|photoshop|lightroom|达芬奇|davinci|premiere|after effects|"
    r"office|wps|excel|powerpoint|chrome|edge|firefox|vscode|obs|potplayer|"
    r"7-?zip|winrar|bandizip|格式工厂|idm|motrix|qbittorrent|clash|"
    r"网易云|qq音乐|win11|win10|pe系统|matlab|autocad|spss|acrobat|notion|"
    r"微信|钉钉|飞书|telegram|discord|steam|哔哩哔哩客户端)", re.I)
_TOOL_SLUGS = {"downloading", "system-tools", "image-tools", "video-tools", "text-tools",
               "file-tools", "internet-tools", "developer-tools", "mobile", "privacy",
               "ai", "social-media-tools", "linux-macos"}


def looks_software(q: str) -> bool:
    """这句更像"找软件"而不是"找片子"。"""
    q = q or ""
    if _SOFT_WORDS.search(q):
        return True
    t = _norm(q)
    for it in _ranked(q)[:6]:
        if it["_name"] == t and it["_slug"] in _TOOL_SLUGS:
            return True
    return False


# 整页成品缓存：同一句话反复翻页不重算，命中就是 0ms
_PAGE_CACHE: dict = {}


def answer_page(q: str, per: int = 5, page: int = 1) -> tuple[str, int]:
    """分页回答，返回 (文本, 总页数)。每页默认 5 条，翻页 /翻、/回。"""
    q = (q or "").strip()
    if not q:
        return "发「/找 关键词」，比如 /找 沙丘、/找 动漫、/找 软件。", 1
    import time as _t

    ck = (q, per, page)
    hit = _PAGE_CACHE.get(ck)
    if hit and _t.time() - hit[0] < 600:
        return hit[1]
    got = _answer_page_uncached(q, per, page)
    _PAGE_CACHE[ck] = (_t.time(), got)
    if len(_PAGE_CACHE) > 400:
        for _k in sorted(_PAGE_CACHE, key=lambda k: _PAGE_CACHE[k][0])[:200]:
            _PAGE_CACHE.pop(_k, None)
    return got


def _answer_page_uncached(q: str, per: int = 5, page: int = 1) -> tuple[str, int]:
    slug0 = _cat_of(q)
    plain = _norm(q)
    # 只有"整句就是一个类型词"才走分类精选；"4K 电影"这种还带着条件，得走检索
    rest = _TYPE_WORDS.sub(" ", plain).strip()
    if slug0 and not rest:
        sub = ""
        if re.search(r"动漫|番剧|anime", plain):
            sub = r"(anime|manga|dub)"
        elif re.search(r"漫画|manga", plain):
            sub = r"(manga|comic)"
        pool = _cat_pool(slug0, sub)
        label = _CATS.get(slug0, ("", []))[0] or slug0
        if sub and "anime" in sub:
            label = "动漫/番剧"
        elif sub:
            label = "漫画"
        return _render(f"🔍 {label}：FMHY 收录 {len(pool)} 个站（按推荐排序）", pool, page, per)
    hits = _ranked(q)
    # 关键词命中够多就直接列；否则补一份"这一类去哪儿"
    if len(hits) >= 3 and not (slug0 and len(hits) > 300):
        return _render(f"🔍 「{q}」找到 {len(hits)} 个相关站（前 60 个）", hits[:60], page, per)
    if slug0:
        pool = _cat_pool(slug0)
        head = f"🔍 「{q}」没有精确条目，给你「{_CATS[slug0][0]}」这批站："
        title = _title_of(q)
        if title and len(title) >= 2:
            from urllib.parse import quote as _quote

            head += f"\n\n直接搜：爱看机器人 https://www.ikanbot.com/search?q={_quote(title)}"
        return _render(head, pool, page, per)
    if hits:
        return _render(f"🔍 「{q}」找到 {len(hits)} 个相关站", hits, page, per)
    # 什么都没对上：软件名给软件站，其它给最常用的影视站，让人进站内搜
    if looks_software(q):
        pool = _cat_pool("downloading")
        head = (f"🔍 「{q}」在 FMHY 目录里没对上（它只收站点，不收录具体软件）。\n"
                "这几个软件站能搜到；也可以直接去官网下：")
        return _render(head, pool, page, per)
    pool = _cat_pool("video")
    head = (f"🔍 「{q}」在 FMHY 目录里没对上（它只收站点，不收录片名/文件名）。\n"
            "进下面任意一个站，用站内搜索找它：")
    title = _title_of(q)
    if title and len(title) >= 2:
        from urllib.parse import quote as _quote

        head += f"\n\n直接搜：爱看机器人 https://www.ikanbot.com/search?q={_quote(title)}"
    return _render(head, pool, page, per)


def answer(q: str, per: int = 5, page: int = 1) -> str:
    return answer_page(q, per, page)[0]


def pages(q: str, per: int = 5) -> int:
    return answer_page(q, per, 1)[1]


def stats() -> str:
    return f"FMHY 目录：{len(load())} 条"
