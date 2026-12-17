# -*- coding: utf-8 -*-
"""本地参考图库：把常用角色图存下来，出图时说名字就能调，不用每次发图。

用法：
  /参考图 存 yae https://...   存一张（下载后落盘）
  /参考图 列表                 看有哪些
  /参考图 删 yae               删掉
出图时在提示词里写 @yae 或「用参考图 yae」，会自动带上这张图。
"""
import json
import os
import re
import time

import requests

_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "refs")
_IDX = os.path.join(_DIR, "index.json")


def _load() -> dict:
    try:
        with open(_IDX, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_idx(d: dict):
    os.makedirs(_DIR, exist_ok=True)
    with open(_IDX, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def slug(name: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fa5-]+", "_", (name or "").strip())[:40] or "ref"


def save(name: str, url: str) -> str:
    name = (name or "").strip()
    if not name or not url.startswith("http"):
        raise ValueError("用法：/参考图 存 名字 https://图片地址")
    r = requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
    if r.status_code != 200 or len(r.content) < 2000:
        raise RuntimeError(f"下载失败 {r.status_code}，{len(r.content)} 字节")
    ext = ".png" if r.content[:4] == b"\x89PNG" else ".jpg"
    fn = slug(name) + ext
    os.makedirs(_DIR, exist_ok=True)
    with open(os.path.join(_DIR, fn), "wb") as f:
        f.write(r.content)
    idx = _load()
    idx[name] = {"file": fn, "ts": int(time.time()), "bytes": len(r.content)}
    _save_idx(idx)
    return f"已存「{name}」：{fn}，{len(r.content)//1024}KB"


def get(name: str) -> bytes:
    item = _load().get((name or "").strip())
    if not item:
        raise KeyError(f"没有叫「{name}」的参考图")
    with open(os.path.join(_DIR, item["file"]), "rb") as f:
        return f.read()


def list_all() -> str:
    idx = _load()
    if not idx:
        return "参考图库是空的。用 /参考图 存 名字 https://图片地址 加一张。"
    rows = [f"{n}（{v['bytes']//1024}KB）" for n, v in sorted(idx.items())]
    return "参考图库：\n" + "\n".join(rows) + "\n出图时写 @名字 即可调用。"


def delete(name: str) -> str:
    idx = _load()
    item = idx.pop((name or "").strip(), None)
    if not item:
        return f"没有叫「{name}」的参考图"
    try:
        os.remove(os.path.join(_DIR, item["file"]))
    except OSError:
        pass
    _save_idx(idx)
    return f"已删「{name}」"


def names_in(raw: str) -> list:
    """从提示词里认出要用的图库名字：@yae 或「用参考图 yae」。"""
    idx = _load()
    hits = []
    for token in re.findall(r"@([\w\u4e00-\u9fa5-]{1,40})", raw or ""):
        if token in idx and token not in hits:
            hits.append(token)
    for token in re.findall(r"参考图[：: ]?([\w\u4e00-\u9fa5-]{1,40})", raw or ""):
        if token in idx and token not in hits:
            hits.append(token)
    return hits
