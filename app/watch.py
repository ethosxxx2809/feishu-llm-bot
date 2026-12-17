# -*- coding: utf-8 -*-
"""在线看：给片名，优先回"点开就播"的具体页面，其次给免费站。

第一层是 app/finder.py 打爱看机器人的站内搜索，直接给 /play/ 页面
（进去就有选集和播放器，模糊词、带「第几集」都能碰）；
第二层是没有具体结果时，给几家免费站让人自己搜，不要会员那种。

所有域名 2026-12 从天火云（西安电信）逐个访问过，打不开的没放进来。
"""

from __future__ import annotations

import urllib.parse

# 同一片名 10 分钟内复用结果，别每次都去碰人家站
_CACHE: dict = {}


def _hits(q: str, limit: int = 5, strict: bool = False, latest: bool = False):
    import time

    now = time.time()
    key = (q, bool(strict), bool(latest))
    hit = _CACHE.get(key)
    if hit and now - hit[0] < 1800:
        return hit[1]
    try:
        from app import finder

        got = finder.search(q, limit, strict=strict, latest=latest)
    except Exception:
        return []
    _CACHE[key] = (now, got)
    if len(_CACHE) > 200:
        for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:100]:
            _CACHE.pop(k, None)
    return got

# 备选：直接给搜索页 / 站内搜
_CN = [
    ("爱看机器人", "https://www.ikanbot.com/search?q={q}", "聚合多家片源，结果最多"),
    ("LIBVIO", "https://www.libvio.me/", "进站搜片名，更新快"),
    ("Voflix", "https://www.voflix.cc/", "进站搜片名，中文字幕"),
]

# 英文聚合站：4K + 多字幕
_EN = [
    ("CineLite", "https://cinelite.st/"),
    ("Vivarium", "https://vivarium.st/"),
    ("ArrowTV", "https://arrowtv.net/"),
    ("Flixer", "https://flixer.gd/"),
]


def answer(q: str, strict: bool = False, latest: bool = False) -> str:
    q = (q or "").strip()
    if not q:
        return "发「/看 片名」，比如：/看 熊出没。"
    try:
        from app import finder

        base = finder.clean_name(q)
    except Exception:
        base = q
    # 搜索框只放片名：整句「4K 电影 奥本海默 下载站」编进 URL 会搜不到
    kw = urllib.parse.quote(base or q)
    kw_info = kw

    # 「/看 电影」这种没有具体片名的情况，别去搜"电影"两个字
    try:
        from app import fmhy

        if fmhy.is_type_query(base or q):
            return (f"「{q}」是类型词，没有具体片名没法找播放页。\n"
                    f"· 要看这一类的站点目录：/找 {base or q}\n"
                    "· 要看某部片子：/看 片名（比如 /看 熊出没）")
    except Exception:
        pass

    # 0 层：带集号就直捣那一集（「/看 熊出没 第5集」）
    try:
        from app import finder as _f

        ep = _f.parse_epno(q)
    except Exception:
        ep = 0
    if ep:
        got = None
        try:
            got = _f.episode(q, ep)
        except Exception:
            got = None
        if got and got.get("picks"):
            out = [f"▶ 「{got['title']}」第 {ep} 集　共 {got['total']} 集"]
            for i, _name, u in got["picks"]:
                out.append(f"线路{i}：{u}")
            out.append("")
            out.append("点开就能播：iPhone 自带浏览器直接播，安卓/电脑用 VLC 打开这个地址。")
            out.append(f"选集页：{got['page']}")
            return "\n".join(out)
        if got and not got.get("picks"):
            return (f"「{got['title']}」在线版只有 {got['total']} 集，没有第 {ep} 集。\n"
                    f"选集页：{got['page']}")

    # 第一层：能直接点开播的具体页面（用去掉问句外壳的片名去搜）
    hits = _hits(base or q, 5, strict=strict, latest=latest)

    if hits:
        from app import finder

        txt = finder.rich_text(base or q, hits)
        lines = [txt, ""]
        lines.append("都不是想看的那部？这几家也搜得到：")
        for name, tpl, note in _CN[1:]:
            lines.append(f"· {name} {tpl.format(q=kw) if '{q}' in tpl else tpl}")
        lines.append(f"· 豆瓣看评分 https://www.douban.com/search?q={kw_info}")
        return "\n".join(lines)

    # 第二层：没搜到具体条目，退回给站
    lines = [f"▶ 「{q}」没搜到现成页面，进这几家自己搜（免费，带广告）", ""]
    for name, tpl, note in _CN:
        lines.append(f"· {name}　{note}")
        lines.append(f"　{tpl.format(q=kw) if '{q}' in tpl else tpl}")
    lines.append("")
    lines.append("【英文聚合站（4K/多字幕）】")
    lines.append("　" + "　".join(f"{n} {u}" for n, u in _EN))
    lines.append("")
    lines.append(f"豆瓣看评价：https://www.douban.com/search?q={kw_info}")
    lines.append(f"实在搜不到：/种 {q}（给磁力，自己下）｜/nav（更多站）")
    return "\n".join(lines)
