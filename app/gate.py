import re
# -*- coding: utf-8 -*-
"""两层意图闸门：规则预筛 + 接待模型分类。
gate.py 本身不依赖任何模型实现，llm_fn 由调用方注入，便于单测与灰度。
"""
import json, re

STRONG = ("画一张", "画个", "画幅", "生成一张", "生成图片", "来一张", "来张图", "出张图", "出图", "做成视频", "生成视频", "动起来")
EDIT = ("换成", "改成", "加点", "去掉", "换成背景", "换个背景", "调成")
QUESTION = ("怎么", "为什么", "能不能", "可不可以", "好不好", "用什么", "区别", "是不是", "吗？", "吗?")

SYS = "你是意图分诊器。只输出JSON，不要解释：{\"action\":\"image|edit|video|chat\",\"object\":\"\",\"style\":\"\",\"confidence\":0.0}"

def rule_screen(text, has_image=False):
    t = (text or "").strip()
    if t.startswith("/画"): return {"action": "image", "confidence": 1.0, "src": "prefix"}
    if t.startswith("/视频"): return {"action": "video", "confidence": 1.0, "src": "prefix"}
    hit = [w for w in STRONG if w in t]
    q = any(w in t for w in QUESTION)
    e = [w for w in EDIT if w in t]
    if hit and any(w in t for w in ("视频", "动起来")) and not q:
        return {"action": "video", "confidence": 0.9, "src": "rule"}
    if hit and not q: return {"action": "image", "confidence": 0.9, "src": "rule"}
    if e and has_image: return {"action": "edit", "confidence": 0.85, "src": "rule"}
    if q and not hit: return {"action": "chat", "confidence": 0.8, "src": "rule"}
    return {"action": None, "confidence": 0.0, "src": "rule"}

def parse(raw):
    try:
        m = re.search(r"\{.*\}", raw or "", re.S)
        d = json.loads(m.group(0)) if m else {}
    except Exception:
        return {"action": "chat", "confidence": 0.0, "src": "parse"}
    a = d.get("action", "chat")
    if a not in ("image", "edit", "video", "chat"): a = "chat"
    try: c = float(d.get("confidence", 0))
    except Exception: c = 0.0
    return {"action": a, "object": d.get("object", ""), "style": d.get("style", ""),
            "confidence": max(0.0, min(1.0, c)), "src": "llm"}

def decide(text, has_image=False, llm_fn=None, threshold=0.7):
    """返回 (action, payload, reason)。action: chat/image/edit/video"""
    r = rule_screen(text, has_image)
    if r["action"] in ("image", "video") and r["confidence"] >= 0.9:
        return r["action"], {"object": text}, "prefix" if r["src"] == "prefix" else "rule"
    if r["action"] == "edit" and r["confidence"] >= 0.85:
        return "edit", {"object": text}, "rule"
    if llm_fn is None:
        return (r["action"] or "chat"), {"object": text}, r["src"]
    try:
        out = llm_fn(SYS, text)
    except Exception as e:
        return (r["action"] or "chat"), {"object": text}, "llm_err:" + str(e)[:30]
    d = parse(out)
    if d["confidence"] < threshold and d["action"] in ("image", "edit", "video"):
        return "chat", {"ask": True, "object": d.get("object") or text}, "low_conf"
    return d["action"], d, d["src"]
