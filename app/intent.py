# -*- coding: utf-8 -*-
"""意图判定：一句话到底要干什么（先判一次，再交给对应模块执行）。

以前是 main.py 里一串 try_handle 按顺序问"是不是我的活"，判据散在各自模块里，
"生成一段视频"既像画图又像视频，谁排前面谁吃掉。这里把"动作"提前算出来，
模块只做执行，不抢活。
"""

import re

# 视频：必须有"制作动作 + 视频名词"或明确的"动起来"，不能只出现"生成一段"
_VIDEO_MAKE = re.compile(
    r"(?:做成|生成|制作|做个|做一个|做一段|来一段|来一个|出个|剪成|转成|变成|渲染|合成)"
    r"[^。！？\n]{0,12}(?:视频|短片|片子|影片|vlog)",
    re.I,
)
_VIDEO_MAKE2 = re.compile(
    r"(?:视频|短片|片子|影片)[^。！？\n]{0,8}(?:生成|制作|做|剪|来一段|来一个)",
    re.I,
)
# "视频"里这些说法其实是在聊功能，不是下单
_VIDEO_TALK = (
    "怎么生成视频", "视频怎么", "能不能生成视频", "视频功能", "视频教程",
    "如何生成视频", "视频在哪", "视频支持", "视频收费", "视频多长",
    "视频脚本", "视频文案", "视频分镜", "视频提示词", "视频构思", "视频方案",
)

# 画图：必须像"画一张/画个/画一只"这种下单句
_STRONG_DRAW = ("画一张", "画个", "画一幅", "画一只", "来一张", "来张图", "生成一张",
                "生成图片", "出张图", "出图", "帮我画", "给我画", "画一下")
_IMAGE_WORDS = ("插画", "壁纸", "头像", "立绘", "改图", "换背景", "背景换成",
                "换装", "换身", "换衣服", "重画", "改画风", "修图", "p图")
# 这些不是出图，是表格/图示/文字
_DRAW_STOP = ("表格", "表单", "列表", "流程图", "思维导图", "架构图", "框架图", "结构图", "关系图", "示意图", "拓扑图",
              "重点", "划线", "画圈", "饼图", "柱状图", "折线图", "计划", "规划",
              "刻画", "画家", "笔画", "画风", "画法", "画质")
_ASK_WORDS = ("吗", "?", "？", "怎么", "为什么", "能不能", "会不会", "可不可以",
              "用什么", "区别", "是不是", "什么是", "如何")


def _is_video(t: str) -> bool:
    if any(w in t for w in _VIDEO_TALK):
        return False
    if "视频教程" in t or "教程视频" in t:
        return False
    if t.startswith("/视频") or t.startswith("/video"):
        return True
    if "动起来" in t or "做成片" in t:
        return True
    return bool(_VIDEO_MAKE.search(t) or _VIDEO_MAKE2.search(t))


def _is_draw(t: str) -> bool:
    # 先排除"画个表格/画重点"这类假出图，别被"画个"抢先
    if re.search(r"一张表(?!情)|画(?:个|一张|张)?表$", t):
        return False
    if any(w in t for w in _DRAW_STOP):
        return False
    if any(w in t for w in _IMAGE_WORDS):
        return True
    if re.search(r"把这张图.{0,6}(?:换成|改成|修成|变成)", t):
        return True
    if any(w in t for w in _STRONG_DRAW):
        return True
    if "画" not in t:
        return False
    if any(w in t for w in _ASK_WORDS):
        return False
    return bool(re.search(r"画(?:一张|一幅|一个|一只|一位|张|幅|只|位|个|下|出)", t))


def classify(text: str, has_image: bool = False) -> str:
    """返回 'video' / 'image' / 'chat'。

    只用于分流闸门，不追求语义完备：
    - 判成 video → 跳过画图模块，交给视频模块
    - 判成 image → 跳过视频模块，交给画图模块
    - chat → 两个模块都照常按自己的规则判断
    """
    t = (text or "").strip().lower()
    if not t:
        return "image" if has_image else "chat"
    if _is_video(t):
        return "video"
    if _is_draw(t):
        return "image"
    return "chat"


def explain(text: str, has_image: bool = False) -> str:
    """给日志用的一句话结论，出问题能一眼看出谁把活抢了。"""
    act = classify(text, has_image)
    return f"intent={act} has_image={has_image} text={(text or '')[:30]!r}"
