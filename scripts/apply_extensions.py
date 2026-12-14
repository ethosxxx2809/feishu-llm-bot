#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 app/router.py 接上「链接直读」和「运行时自检」两个模块。

为什么用脚本而不是直接改好：
    router.py 是项目里最大的文件（近 900 行），整份替换容易覆盖掉别人本地
    改过的版本。这里只做三处精确改动，重复执行无副作用。

用法：
    python3 scripts/apply_extensions.py           # 打补丁
    python3 scripts/apply_extensions.py --check   # 只看状态，不写文件

装完怎么验：
    重启机器人，在飞书里发一个网址，它应该读正文而不是把链接当搜索词；
    再问一句「你现在什么状态」，它应该报得出模型、开关和缺件。
"""

import argparse
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROUTER = os.path.join(ROOT, "app", "router.py")

MARK_LINK = "        # 链接直读："
MARK_HEALTH = "        # 自检："
ANCHOR = "        # 联网开关只听会话设置，任何模式都不替用户关"

WEBFETCH = '''        # 链接直读：消息里带网址就先抓正文（只在开 features.webfetch 的配置生效）
        link_only = False
        if feats.get("webfetch"):
            try:
                urls = webfetch.extract_urls(_last_user(payload))
                if urls:
                    docs = webfetch.fetch_all(urls, int(feats.get("webfetch_max_chars", 6000)))
                    block = webfetch.format_for_prompt(docs)
                    if block:
                        mw = payload.get("messages") or []
                        head = mw[:1] if mw and mw[0].get("role") == "system" else []
                        payload["messages"] = (
                            head + [{"role": "system", "content": block}] + mw[len(head):]
                        )
                        log.info("链接直读：%d 个网址已处理", len(urls))
                        rest = _last_user(payload)
                        for u in urls:
                            rest = rest.replace(u, "")
                        link_only = len(rest.strip()) < 10
            except Exception as exc:  # 抓取挂了照常回答
                log.warning("链接直读失败，按原文继续: %s", exc)

'''

HEALTH = '''        # 自检：问"你什么状态/缺什么"就把实测数据摆出来，别让它凭印象编
        if health.looks_like_ask(_last_user(payload)):
            try:
                hb = health.report(chat_id)
                mw = payload.get("messages") or []
                head = mw[:1] if mw and mw[0].get("role") == "system" else []
                payload["messages"] = (
                    head + [{"role": "system", "content": hb}] + mw[len(head):]
                )
                log.info("自检：已注入运行时状态")
            except Exception as exc:
                log.warning("自检失败，按原样回答: %s", exc)

'''

OLD_SEARCH = '        search_on = bool(chat_id and feats.get("search") and store.get(chat_id)["search"])'
NEW_SEARCH = '''        search_on = bool(
            chat_id and feats.get("search") and store.get(chat_id)["search"] and not link_only
        )'''

_IMPORT_RE = re.compile(r"^from \. import ([a-z_, ]+)$", re.M)


def _fix_import(src: str) -> str:
    def repl(m):
        names = [x.strip() for x in m.group(1).split(",") if x.strip()]
        for need in ("health", "webfetch"):
            if need not in names:
                names.append(need)
        return "from . import " + ", ".join(sorted(set(names)))

    return _IMPORT_RE.sub(repl, src, count=1)


def _strip_link_block(src: str) -> str:
    """把旧的链接直读块（没有 link_only 的那版）摘掉，等着重插。"""
    if MARK_LINK not in src:
        return src
    i = src.index(MARK_LINK)
    j = src.index(MARK_HEALTH, i) if MARK_HEALTH in src[i:] else src.index(ANCHOR, i)
    return src[:i] + src[j:]


def main() -> int:
    ap = argparse.ArgumentParser(description="接入链接直读与运行时自检")
    ap.add_argument("--check", action="store_true", help="只检查，不写文件")
    args = ap.parse_args()

    if not os.path.exists(ROUTER):
        print("找不到 app/router.py，请在项目根目录执行", file=sys.stderr)
        return 2

    with open(ROUTER, encoding="utf-8") as f:
        src = f.read()
    orig = src

    src = _fix_import(src)

    # 老版本接入（没有 link_only）先摘掉，按新版本重插
    if "link_only = False" not in src:
        src = _strip_link_block(src)

    if "webfetch.extract_urls" not in src or "health.looks_like_ask" not in src:
        if ANCHOR not in src:
            print("找不到插入点：router.py 结构可能已变，请手动接入", file=sys.stderr)
            return 2
        block = ""
        if "webfetch.extract_urls" not in src:
            block += WEBFETCH
        if "health.looks_like_ask" not in src:
            block += HEALTH
        src = src.replace(ANCHOR, block + ANCHOR, 1)

    # 纯链接消息别再拿 URL 去联网检索：5 条无关结果会盖掉刚抓到的正文
    if OLD_SEARCH in src:
        src = src.replace(OLD_SEARCH, NEW_SEARCH, 1)

    if src != orig:
        try:
            compile(src, ROUTER, "exec")
        except SyntaxError as exc:
            print(f"改完语法不过，已放弃写入：{exc}", file=sys.stderr)
            return 1
        if "link_only = False" in src and "not link_only" not in src:
            print("link_only 定义了但没在联网判断里用上，已放弃写入", file=sys.stderr)
            return 1

    if src == orig:
        print("已经接好了，不用重复执行")
        return 0

    if args.check:
        print("需要打补丁：跑一次不带 --check 的命令即可")
        return 0

    with open(ROUTER, "w", encoding="utf-8") as f:
        f.write(src)
    print("已接入：链接直读 + 运行时自检")
    print("记得重启：bash install.sh restart（或 supervisorctl restart feishu-bot）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
