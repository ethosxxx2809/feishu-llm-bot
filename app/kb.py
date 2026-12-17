# -*- coding: utf-8 -*-
"""专业库查询：穴位（Acu361, CC BY-SA 4.0）+ 中医药知识图谱。纯本地，不调模型。"""
import json, os, functools
BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")

@functools.lru_cache(maxsize=1)
def _acu():
    return json.load(open(os.path.join(BASE, "acu", "acupoints.json"), encoding="utf-8"))

def acu_lookup(name):
    q = (name or "").strip().lower()
    for p in _acu():
        if q in (p["code"].lower(), p["name"].lower(), p["pinyin"].lower()):
            return p
    for p in _acu():
        if q and (q in p["name"].lower() or q in p["pinyin"].lower()):
            return p
    return None

def acu_region(name):
    p = acu_lookup(name)
    if not p: return None
    c = p["sides"].get("L") or p["sides"].get("R")
    return {"name": p["name"], "bone": p["bone"], "x": c[0], "y": c[1], "z": c[2]}

@functools.lru_cache(maxsize=1)
def _fangji():
    m = {}
    for line in open(os.path.join(BASE, "tcm", "nodes_fangji.txt"), encoding="utf-8", errors="ignore"):
        p = line.rstrip("\n").split("\t")
        if len(p) >= 2 and p[0] == "方名":
            m.setdefault(p[1], []).append(line.strip())
    return m

def fangji_has(name):
    return (name or "") in _fangji()

CIRC = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"


def clean_gejue(s):
    for c in CIRC:
        s = s.replace(c, "")
    s = s.replace("\u3000", " ")
    return " ".join(s.split())


@functools.lru_cache(maxsize=1)
def _std():
    p = os.path.join(BASE, "tcm_std", "tangtou_gejue.json")
    d = json.load(open(p, encoding="utf-8"))
    idx = {}
    for f in d["formulas"]:
        sec = {s["title"]: "\n".join(b["text"] for b in s.get("blocks", [])) for s in f.get("sections", [])}
        idx[f["name"]] = {"name": f["name"], "title": f.get("title", ""),
                          "gejue": clean_gejue(sec.get("歌诀", "")), "zucheng": clean_gejue(sec.get("组成", "")),
                          "yongfa": sec.get("用法", ""), "gongyong": sec.get("功用", ""),
                          "zhuzhi": sec.get("主治", "")}
    return idx

def fangji_std(name):
    q = (name or "").strip()
    idx = _std()
    if q in idx: return idx[q]
    q2 = q.replace("汤", "").replace("丸", "").replace("散", "")
    for k, v in idx.items():
        if q2 and q2 in k: return v
    return None

def fangji_card(name):
    f = fangji_std(name)
    if not f: return None
    return "【%s】\n歌诀：%s\n组成：%s\n功用：%s\n主治：%s\n用法：%s" % (
        f["name"], f["gejue"].replace("\n", " "), f["zucheng"], f["gongyong"], f["zhuzhi"][:80], f["yongfa"])
