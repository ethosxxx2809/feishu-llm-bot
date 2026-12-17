# -*- coding: utf-8 -*-
"""中文区的资源导航：以 FMHY 官方「华语」页为主，民间导航为辅。

FMHY 是英文目录，官方在 non-english 页里专门收了 30 个中文站；
下面第一组就是从那页里挑出来、并且实测能打开的，
第二组是中文圈自己做的大型导航（FMHY 体系里没有，但确实好用）。

所有网址 2026-12 从国内电信网络逐个访问过，打不开的没放进来。
"""

from __future__ import annotations

OFFICIAL = [
    ("FMHY 官方华语页", "https://fmhy.net/non-english", "官方整理的 30 个中文站，最权威的一份"),
    ("heji", "https://233heji.com/", "中文站点 / 工具索引，最接近「中文 FMHY」"),
    ("RecTG", "https://github.com/jackhawks/rectg", "中文 Telegram 群和机器人合集"),
    ("Anti-Ad", "https://anti-ad.net/", "中文去广告规则源，导进 uBlock 就行"),
]

LOCAL = [
    ("阿虚同学的储物间", "https://www.axutongxue.com/", "中文圈资源方法论最全，软件/影视/电子书分类清"),
    ("bajins 导航", "https://www.bajins.com/", "工具、软件、资源索引"),
    ("Tbox 资源导航", "https://www.tboxn.com/", "91 个资源站合集"),
    ("虫部落", "https://www.chongbuluo.com/", "搜索技巧 + 资源导航"),
]


def answer() -> str:
    lines = ["🧭 中文资源导航（网址实测能打开）", "", "【FMHY 官方收录】"]
    for name, url, note in OFFICIAL:
        lines.append(f"· {name}  {url}")
        lines.append(f"　{note}")
    lines.append("")
    lines.append("【民间导航】")
    for name, url, note in LOCAL:
        lines.append(f"· {name}  {url}")
        lines.append(f"　{note}")
    lines.append("")
    lines.append("都是目录站，不托管文件。要具体片子：/看 片名（在线）、/种 片名（磁力）。")
    return "\n".join(lines)
