# -*- coding: utf-8 -*-
"""参考图：先搜到准确的角色/物体图，再拿去生成，别让模型凭空画。

为什么需要：纯文字提示词只能描述"看起来像什么"，模型不知道某个角色的官方设定；
先拿一张参考图，再把"按这张图的人/物"交给图生图模型，脸、配色、标志物才稳定。

图源：百度图片（中文角色命中率高、无需 key）。
"""
import json
import logging
import re

import requests

log = logging.getLogger("feiyu.refimg")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def bing_images(q: str, n: int = 20) -> list:
    """Bing 图片异步接口：返回 HTML 片段，里面 murl 就是原图地址。

    实测百度 acjson 不带 cookie 会回 "Forbid spider access"，Bing 这条直连可用。
    """
    import re

    try:
        r = requests.get(
            "https://www.bing.com/images/async",
            params={"q": q, "first": 1, "count": n, "mmasync": 1},
            timeout=12,
            headers={"User-Agent": UA},
        )
        if r.status_code != 200:
            return []
    except Exception as exc:
        log.info("Bing 图片搜索失败: %s", exc)
        return []
    urls = re.findall(r"murl&quot;:&quot;(.*?)&quot;", r.text)
    return [{"url": u, "title": ""} for u in urls if u.startswith("http")]


def baidu_images(q: str, n: int = 8) -> list:
    """百度图片搜索，返回 [{url, title}]。失败返回空列表。"""
    try:
        r = requests.get(
            "https://image.baidu.com/search/acjson",
            params={"tn": "resultjson_com", "word": q, "pn": 0, "rn": n, "ipn": "rj"},
            timeout=12,
            headers={"User-Agent": UA, "Referer": "https://image.baidu.com/"},
        )
        if r.status_code != 200:
            return []
        j = r.json()
    except Exception as exc:
        log.info("百度图片搜索失败: %s", exc)
        return []
    out = []
    for it in j.get("data") or []:
        if not isinstance(it, dict):
            continue
        url = it.get("middleURL") or it.get("thumbURL") or it.get("hoverURL")
        if url:
            out.append({"url": url, "title": (it.get("fromPageTitleEnc") or "").strip()})
    return out


def fetch(url: str, limit: int = 6 * 1024 * 1024, referer: str = "") -> bytes:
    """下载参考图，限制大小，避免抓到超大原图。萌娘 CDN 要带 Referer。"""
    try:
        hdr = {"User-Agent": UA}
        if referer:
            hdr["Referer"] = referer
        else:
            hdr["Referer"] = "https://image.baidu.com/"
        r = requests.get(url, timeout=15, headers=hdr)
        if r.status_code == 200 and r.content and len(r.content) <= limit:
            return r.content
    except Exception as exc:
        log.info("参考图下载失败 %s: %s", url[:60], exc)
    return b""


# 素材站/图库：搜角色会先蹦出一堆版权图，看着像其实不是本人，直接排掉
_BAD_HOST = (
    "699pic", "58pic", "veer", "tuchong", "lovepik", "pngtree", "shutterstock",
    "istockphoto", "dreamstime", "bigstock", "gettyimages", "123rf", "depositphotos",
    "photophoto", "huitu", "16pic", "zhitu",
)


def _ok_host(url: str) -> bool:
    low = url.lower()
    return not any(b in low for b in _BAD_HOST)


def query_of(prompt: str) -> str:
    """把「画八重神子」变成更可能搜到官方立绘的检索词。

    中文角色名在 Bing 图片里经常先命中素材站，用「英文名 + 作品 + official art」
    命中率高得多。让模型给个英文名，失败就退回原文。
    """
    try:
        from . import config

        llm = config.llm()
        key = str(llm.get("api_key") or "")
        base = str(llm.get("base_url") or "").rstrip("/")
        if key and base:
            r = requests.post(
                base + "/chat/completions",
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                json={
                    "model": llm.get("model") or "deepseek-chat",
                    "messages": [
                        {"role": "system", "content": "提取用户描述里的角色/物体名称，输出一行英文检索词，格式：英文名 + 作品名 + official art。没有具体角色就原样返回中文。只输出检索词。"},
                        {"role": "user", "content": prompt},
                    ],
                    "max_tokens": 40,
                    "temperature": 0.2,
                },
                timeout=15,
            )
            if r.status_code == 200:
                out = (r.json()["choices"][0]["message"].get("content") or "").strip().strip('"“”')
                if 3 < len(out) < 80:
                    return out
    except Exception as exc:
        log.info("检索词生成失败: %s", exc)
    return prompt


UA_MOE = {"User-Agent": "feiyu-bot/1.0 (personal use)"}
MOE_API = "https://zh.moegirl.org.cn/api.php"


def moegirl_images(name: str, want: int = 2) -> list:
    """萌娘百科：取角色条目主图（官方立绘），这是动漫/游戏角色最准的图源。

    主图拿不到时退回条目内「文件名含角色名」的图。
    """
    name = (name or "").strip()
    if not name:
        return []
    urls = []
    try:
        r = requests.get(
            MOE_API,
            params={
                "action": "query", "titles": name, "prop": "pageimages",
                "piprop": "original|thumbnail", "pithumbsize": 900,
                "format": "json", "redirects": 1,
            },
            timeout=12, headers=UA_MOE,
        )
        pages = list(((r.json().get("query") or {}).get("pages") or {}).values())
        for p in pages:
            src = (p.get("thumbnail") or {}).get("source") or (p.get("original") or {}).get("source")
            if src:
                urls.append(src)
    except Exception as exc:
        log.info("萌娘主图失败: %s", exc)

    if not urls:
        try:
            r = requests.get(
                MOE_API,
                params={"action": "query", "titles": name, "prop": "images", "imlimit": 40, "format": "json"},
                timeout=12, headers=UA_MOE,
            )
            pages = list(((r.json().get("query") or {}).get("pages") or {}).values())
            imgs = [i.get("title") or "" for i in (pages[0].get("images") if pages else [])]
            key = name.replace(" ", "")
            pick = [t for t in imgs
                    if t.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                    and key in t and "icon" not in t.lower()][:4]
            if pick:
                r2 = requests.get(
                    MOE_API,
                    params={"action": "query", "titles": "|".join(pick),
                            "prop": "imageinfo", "iiprop": "url|size", "format": "json"},
                    timeout=12, headers=UA_MOE,
                )
                for p in ((r2.json().get("query") or {}).get("pages") or {}).values():
                    ii = (p.get("imageinfo") or [{}])[0]
                    if ii.get("url"):
                        urls.append(ii["url"])
        except Exception as exc:
            log.info("萌娘条目图失败: %s", exc)

    return [{"url": u, "title": name} for u in urls[:want]]


def char_name(prompt: str) -> str:
    """从一句话里抠出角色/作品名（给萌娘百科用）。没把握就返回空。"""
    try:
        from . import config

        llm = config.llm()
        key = str(llm.get("api_key") or "")
        base = str(llm.get("base_url") or "").rstrip("/")
        if not key or not base:
            return ""
        r = requests.post(
            base + "/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json={
                "model": llm.get("model") or "deepseek-chat",
                "messages": [
                    {"role": "system", "content": "从描述里找出具体角色或物体的中文正式名称（如「八重神子」「初音未来」「埃菲尔铁塔」）。只输出名称本身；没有具体对象就输出 NONE。"},
                    {"role": "user", "content": prompt},
                ],
                "max_tokens": 20,
                "temperature": 0,
            },
            timeout=12,
        )
        if r.status_code == 200:
            out = (r.json()["choices"][0]["message"].get("content") or "").strip().strip('"“”《》')
            if out and out.upper() != "NONE" and len(out) <= 20:
                return out
    except Exception as exc:
        log.info("角色名提取失败: %s", exc)
    return ""


def _dims(raw: bytes):
    try:
        import io as _io

        from PIL import Image

        im = Image.open(_io.BytesIO(raw))
        return im.size
    except Exception:
        return (0, 0)


def pick_full(q: str, want: int = 2) -> list:
    """角色参考图专用：优先找「全身立绘」，别拿半身头像当身份依据。

    萌娘主图经常是裁过的半身，耳朵/尾巴/头冠都在画外；角色卡就会漏特征。
    这里按高宽比筛：h/w >= 1.5 才算立绘，萌娘不够就去 Bing 搜「角色名 立绘」。
    """
    name = q if len(q) <= 20 else char_name(q)
    if not name:
        return pick(q, want)
    out = []
    seen = set()

    def add(item, raw):
        w, h = _dims(raw)
        if w and h and h / w >= 1.45 and h >= 700:
            key = (w, h, len(raw))
            if key not in seen:
                seen.add(key)
                out.append(item)

    for it in moegirl_images(name, 2):
        raw = fetch(it["url"], referer="https://zh.moegirl.org.cn/")
        if raw:
            add({"bytes": _crop_wm(raw), "url": it["url"], "title": name, "src": "moegirl"}, raw)
        # 实测奥黛塔：萌娘主图已是全身官方立绘（h/w≥1.45、h≥700），
        # 继续扫 Bing 第二张会卡在失效域名上白等 28 秒；第一张达标就立即返回。
        if out:
            return out[:1]

    for c in bing_images(name + " 立绘", 24):
        if not _ok_host(c["url"]):
            continue
        raw = fetch(c["url"], referer="https://www.bing.com/")
        if raw:
            add({"bytes": _crop_wm(raw), "url": c["url"], "title": name, "src": "web"}, raw)
        if len(out) >= want:
            break
    return out[:want] if out else pick(q, want)


def pick(q: str, want: int = 1) -> list:
    """搜参考图：萌娘百科（官方立绘）→ Bing 图片（通用，带图库黑名单）。

    q 可以是完整描述，也可以只是名字；内部会先抠名字。
    """
    name = q if len(q) <= 20 else char_name(q)
    got = []

    if name:
        for item in moegirl_images(name, want):
            raw = fetch(item["url"], referer="https://zh.moegirl.org.cn/")
            if raw:
                got.append({"bytes": _crop_wm(raw), "url": item["url"], "title": name, "src": "moegirl"})
                if len(got) >= want:
                    return got

    query = name or q
    cands = [c for c in bing_images(query, 20) if _ok_host(c["url"])]
    if not cands:
        cands = [c for c in baidu_images(query, 8) if _ok_host(c["url"])]
    for item in cands:
        raw = fetch(item["url"])
        if raw:
            got.append({"bytes": raw, "url": item["url"], "title": item.get("title") or "", "src": "web"})
            if len(got) >= want:
                break
    return got

def terms(prompt: str) -> tuple:
    """拆要素：返回 (人物/主体, [其他要素...])。

    用户的意思很明确——不只人物要找参考图，他顺口提的服装、鞋、场景、道具也都要参考。
    所以这里把一句话拆成一个主体 + 最多三个可搜图的具体要素。
    """
    t = (prompt or "").strip()
    if not t:
        return "", []
    try:
        from app import config as _c

        llm = _c.llm()
        api = str(llm.get("api_key") or "")
        base = str(llm.get("base_url") or "").rstrip("/")
        if api and base:
            sys_p = ("从用户的画图描述里拆要素，只输出 JSON："
                     '{"subject":"人物或主体，没有就空串","items":["其他可搜图的要素，最多3个，每个2~8字"]}。'
                     "items 只放能搜到图的具体东西（服装、鞋、场景、道具、动物），不要放画风词。")
            r = requests.post(
                base + "/chat/completions",
                headers={"Authorization": "Bearer " + api, "Content-Type": "application/json"},
                json={
                    "model": llm.get("model") or "deepseek-chat",
                    "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": t}],
                    "max_tokens": 120,
                    "temperature": 0.2,
                },
                timeout=15,
            )
            if r.status_code == 200:
                txt = (r.json()["choices"][0]["message"].get("content") or "").strip()
                m = re.search(r"\{.*\}", txt, re.S)
                if m:
                    d = json.loads(m.group(0))
                    subj = str(d.get("subject") or "").strip()
                    items = [str(x).strip() for x in (d.get("items") or []) if str(x).strip()][:3]
                    log.info("要素拆分：主体=%s 要素=%s", subj, items)
                    return subj, items
    except Exception as exc:
        log.info("要素拆分失败，用逗号兜底: %s", exc)

    parts = [x.strip(" ，,。") for x in re.split(r"[，,。]", t) if x.strip()]
    subj = char_name(t) or ""
    items = [p for p in parts if p and p != subj][:3]
    return subj, items

def _crop_wm(raw: bytes, ratio: float = 0.94) -> bytes:
    """裁掉萌娘立绘底部的站名水印——编辑模型会把水印当画面内容照抄下来。"""
    try:
        import io as _io

        from PIL import Image

        im = Image.open(_io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        box = im.crop((0, 0, w, int(h * ratio)))
        out = _io.BytesIO()
        box.save(out, "JPEG", quality=92)
        return out.getvalue()
    except Exception:
        return raw
