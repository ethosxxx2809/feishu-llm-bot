# -*- coding: utf-8 -*-
"""链接直读：把用户丢过来的网址抓成正文，塞进上下文。

只做一件事：给定 URL，返回干净正文。不做搜索、不做改写。
抓不到就明说抓不到——不许拿标题瞎编。

开关：config.json 的 features.webfetch（轻量版默认不开）。
"""

import html
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

import requests

log = logging.getLogger("feiyu.webfetch")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
MAX_BYTES = 3 * 1024 * 1024
TIMEOUT = 10
MAX_URLS = 3

_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")

_SKIP = {
    "script", "style", "noscript", "svg", "iframe", "header", "footer",
    "nav", "aside", "form", "button", "select", "textarea", "template",
}
_BLOCK = {
    "p", "div", "br", "li", "tr", "td", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "blockquote", "pre", "figcaption",
}


class _Extractor(HTMLParser):
    """不依赖第三方库的正文提取：跳过脚本样式，块级标签处断行。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.parts = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag in _SKIP:
            self.skip += 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in _SKIP and self.skip:
            self.skip -= 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self.skip:
            return
        t = data.strip()
        if t:
            self.parts.append(t)


def _squash(s: str) -> str:
    s = s.replace("\u3000", " ").replace("\xa0", " ").replace("\r", "")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def extract_urls(text: str) -> list:
    """从一段文本里抽 URL，去重、限量。"""
    out = []
    for raw in _URL_RE.findall(text or ""):
        url = raw.rstrip(".,;:!?)]}'\"")
        if url and url not in out:
            out.append(url)
        if len(out) >= MAX_URLS:
            break
    return out


def _pick_container(page: str) -> str:
    """优先抠出正文容器，否则退回整页。导航和侧栏就是这么被挡掉的。"""
    for pat in (r"<article\b[^>]*>(.*?)</article>", r"<main\b[^>]*>(.*?)</main>"):
        m = re.search(pat, page, re.S | re.I)
        if m and len(m.group(1)) > 500:
            return m.group(1)
    for key in ('id="js_content"', "id='js_content'", 'class="rich_media_content'):
        i = page.find(key)
        if i > 0:
            return page[i:i + 40000]
    return page


def fetch(url: str, max_chars: int = 6000, timeout: int = 0) -> dict:
    """抓一个页面。返回 {url, title, text} 或 {url, error}。"""
    try:
        with requests.get(
            url,
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            timeout=timeout or TIMEOUT,
            stream=True,
            allow_redirects=True,
        ) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            if ctype and not ("html" in ctype or "text" in ctype):
                return {"url": url, "error": f"不是网页（{ctype.split(';')[0].strip() or '未知类型'}）"}

            raw = b""
            for chunk in r.iter_content(64 * 1024):
                raw += chunk
                if len(raw) >= MAX_BYTES:
                    break

            enc = r.encoding
            if not enc or enc.lower() in ("iso-8859-1", "ascii"):
                m = re.search(rb'charset=["\']?([\w-]+)', raw[:4096], re.I)
                enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
            try:
                page = raw.decode(enc, errors="ignore")
            except LookupError:
                page = raw.decode("utf-8", errors="ignore")
    except Exception as exc:
        return {"url": url, "error": f"打不开（{exc.__class__.__name__}）"}

    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    page_title = _squash(html.unescape(m.group(1))) if m else ""

    parser = _Extractor()
    try:
        parser.feed(_pick_container(page))
    except Exception:
        pass

    body = _squash("".join(parser.parts))
    title = page_title or _squash(parser.title)

    if len(body) < 120:
        low = body.lower()
        if "verify" in low or "安全验证" in body or "请登录" in body or "环境异常" in body:
            return {"url": url, "error": "站点要求登录或人机验证，抓不到正文"}
        return {"url": url, "error": "抓到页面但抽不出正文（可能是纯图片或前端渲染）"}

    if len(body) > max_chars:
        body = body[:max_chars] + "\n…（后文已截断）"

    return {"url": url, "title": title or url, "text": body}


def fetch_all(urls: list, max_chars: int = 6000) -> list:
    """并发抓多个，保持原顺序。"""
    urls = urls[:MAX_URLS]
    if not urls:
        return []
    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        futures = [pool.submit(fetch, u, max_chars) for u in urls]
        docs = []
        for fu in futures:
            try:
                docs.append(fu.result(timeout=TIMEOUT + 5))
            except Exception as exc:
                docs.append({"url": "", "error": f"抓取超时（{exc.__class__.__name__}）"})
    # 网络抖动很常见：失败的补一次，超时缩到 5 秒，别让用户干等
    for i, d in enumerate(docs):
        if not d.get("text") and d.get("url"):
            time.sleep(0.4)
            again = fetch(d["url"], max_chars, 5)
            if again.get("text"):
                docs[i] = again
                log.info("链接直读：重试成功 %s", d["url"])
            else:
                log.warning("链接直读失败：%s → %s", d["url"], again.get("error"))

    ok = [d for d in docs if d.get("text")]
    log.info("链接直读：%d/%d 成功", len(ok), len(docs))
    return docs


def format_for_prompt(docs: list) -> str:
    """拼成一段 system 内容。抓不到的也写进去，逼模型如实说打不开。"""
    ok = [d for d in docs if d.get("text")]
    bad = [d for d in docs if d.get("error")]
    if not ok and not bad:
        return ""

    parts = ["用户在消息里给了链接，下面是抓取到的网页正文。请优先依据这些内容回答。"]
    parts.append("规矩：链接里没写的，不要编；抓取失败的，直接告诉用户打不开，别猜内容。")

    for i, d in enumerate(ok, 1):
        parts.append(f"\n【链接 {i}】{d['title']}\n{d['url']}\n\n{d['text']}")

    for d in bad:
        parts.append(f"\n【链接打不开】{d['url']}：{d['error']}")

    return "\n".join(parts)
