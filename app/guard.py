# -*- coding: utf-8 -*-
"""回答自检：只抓明确坏掉的回答，命中才重答一次。

判断偏保守——宁可漏掉一次小瑕疵，也不要把正常回答逼着重答（那会白花钱、白等时间）。
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("feiyu.guard")

_REFUSAL = re.compile(
    r"(作为(一个)?(AI|人工智能|语言模型|助手)|我只是(一个)?(AI|模型)|"
    r"抱歉[，,]?\s*我(不能|无法|没办法)|我无法(提供|回答|协助)|我不能(提供|协助|帮你))"
)
# 这些话题拒答是正确行为，不能逼它重答成"什么都敢说"
_SENSITIVE = re.compile(
    r"(攻击|破解|入侵|木马|钓鱼|免杀|撞库|绕过|提权|漏洞利用|渗透|exploit|payload)", re.I
)
_PLACEHOLDER = re.compile(r"(\[你的|TODO[:：]|待补充\])")
_SENT = re.compile(r"[。！？!?\n]+")


def _table_broken(text: str) -> bool:
    """连续表格块里，超过一半的行竖线数量和表头不一致。"""
    lines = str(text or "").split("\n")
    i = 0
    while i < len(lines):
        if lines[i].strip().startswith("|"):
            block, j = [], i
            while j < len(lines) and lines[j].strip().startswith("|"):
                block.append(lines[j])
                j += 1
            if len(block) >= 3:
                base = block[0].count("|")  # 以表头为准：数据行缺列/多列都算坏
                bad = sum(1 for l in block[1:] if l.count("|") != base)
                if bad / max(1, len(block) - 1) >= 0.3:
                    return True
            i = j
        else:
            i += 1
    return False


def check(text: str, question: str = "") -> tuple:
    """返回 (问题代码, 中文说明)；没问题返回 (None, "")。"""
    t = str(text or "").strip()
    if len(t) < 2:
        return "empty", "内容为空"
    q = str(question or "")
    if len(t) < 90 and _REFUSAL.search(t) and not _SENSITIVE.search(q):
        return "refusal", "是一句没有内容的拒答"
    if t.rstrip().endswith(("、", "，", ",")):
        return "truncated", "结尾停在半句，像被截断"
    if len(t) > 200 and t.rstrip().endswith(("：", ":", "（", "(")):
        return "truncated", "结尾突然断掉，像被截断"
    parts = [p.strip() for p in _SENT.split(t) if len(p.strip()) >= 2]
    if len(parts) >= 5:
        uniq = len(set(parts))
        if uniq / len(parts) < 0.55:
            return "repeat", "有大量整句重复"
    if _PLACEHOLDER.search(t):
        return "placeholder", "还留着没填的占位符"
    if _table_broken(t):
        return "table", "表格行列对不齐"
    return None, ""
