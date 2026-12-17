# -*- coding: utf-8 -*-
"""文生图：说「画一张…」→ 生图通道出图 → 飞书回图片。

通道（config.json 的 image 段，改完即时生效，不用重启）：
- ark          火山方舟 Seedream，要 api_key，画质最好
- pollinations 免费无 key，限速 1 张 / 45 秒 / IP，超了会返回 402 + retry-after
provider=auto 时有 ark key 走 ark，否则走 pollinations。

发图复用 charts 里的上传 + 回复，不重复造轮子。
"""
from __future__ import annotations

import base64
import concurrent.futures
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
import urllib.parse

import requests

from app import config, imgquota, state, store

log = logging.getLogger("feiyu.imagegen")

_MAX_CONCURRENT = 2               # 同时最多画两张；第三张排队。文字问答不受影响（本来就后台跑）
_SEM = threading.Semaphore(_MAX_CONCURRENT)
_INFLIGHT = [0]
_LAST_TS = [0.0]

# 每次「画…」先问免费/付费；待确认请求放内存，10 分钟过期。
# 卡片按钮和纯文字回答都靠它取回原 prompt / 原消息 id / 参考图。
_PENDING: dict = {}
_PENDING_TTL = 600

_ROUTE_FREE = re.compile(r"(?:用|走|要|使用|按|选)\s*(?:免费|白嫖|魔搭)|^(?:免费|白嫖|魔搭)\s*(?:画|出图|生成|来|做)|不花钱|(?:免费|免费的)\s*$", re.I)
_ROUTE_PAID = re.compile(r"(?:用|走|要|使用|按|选)\s*(?:方舟|付费|收费|seedream|ark)|^(?:方舟|付费|收费)\s*(?:画|出图|生成|来|做)|不免费|不用\s*免费|不要\s*免费|别\s*免费", re.I)
_ROUTE_ZHIPU = re.compile(r"(?:用|走|要|使用|按|选)\s*(?:智谱|清言|cogview)|^(?:智谱|清言|cogview)\s*(?:画|出图|生成|来|做)", re.I)
_ROUTE_PREFIX = re.compile(
    r"^(?:(?:不用|不要|别)\s*(?:免费|白嫖|魔搭|方舟|付费|收费)|"
    r"(?:用|走|要|使用|按|选)\s*(?:免费|白嫖|魔搭|方舟|付费|收费|seedream|ark|智谱|清言|cogview)|"
    r"(?:免费|白嫖|魔搭))\s*(?:通道|模式)?\s*[，,。:：]?\s*",
    re.I,
)


def _requested_route(text: str) -> str:
    """用户这句话有没有直接点名通道；点名就不弹确认，直接画。"""
    t = str(text or "")
    if re.search(r"(?:不用|不要|别)\s*(?:方舟|付费|收费)", t, re.I):
        return "free"
    if _ROUTE_ZHIPU.search(t):
        return "zhipu"
    if _ROUTE_PAID.search(t):
        return "paid"
    if _ROUTE_FREE.search(t):
        return "free"
    return ""


def _strip_route_prefix(text: str) -> str:
    """「用免费画一只猫」先把通道词摘掉，parse 才认得出「画一只猫」。"""
    t = str(text or "").strip()
    prev = None
    while t and t != prev:
        prev = t
        t = _ROUTE_PREFIX.sub(" ", t, count=1).strip(" 　，,。")
        t = re.sub(r"\s{2,}", " ", t).strip(" 　，,。")
    return t


def _strip_route_words(prompt: str) -> str:
    """把句尾/句中的通道词从画面描述里去掉，别把「免费」画进图里。"""
    p = str(prompt or "")
    p = re.sub(
        r"[，, ]*(?:不用|不要|别)\s*(?:免费|白嫖|魔搭|方舟|付费|收费)\s*(?:画|出图|生成|通道)?[。！!]?$",
        "",
        p,
        flags=re.I,
    )
    p = re.sub(
        r"[，, ]*(?:用|走|要|使用|按|选)\s*(?:免费|白嫖|魔搭|方舟|付费|收费|seedream|ark|智谱|清言|cogview)\s*(?:画|出图|生成|通道)?[。！!]?$",
        "",
        p,
        flags=re.I,
    )
    p = re.sub(r"[，, ]*(?:免费的?|不花钱)[。！!]?$", "", p, flags=re.I)
    return re.sub(r"\s{2,}", " ", p).strip(" 　，,。") or str(prompt or "")


def _confirm_choice(text: str) -> str:
    """解析用户对「免费还是付费」的回答，返回 free / paid / zhipu / cancel。"""
    t = str(text or "").strip()
    if not t:
        return ""
    if re.match(r"^(取消|不画了|算了|不用了|先不画|不了)", t):
        return "cancel"
    if re.search(r"智谱|清言|cogview", t, re.I):
        return "zhipu"
    if re.search(r"(?:不用|不要|别)\s*(?:免费|白嫖|魔搭)", t):
        return "paid"
    if re.match(r"^(不用|不要|不|不免费|付费|收费)$", t):
        return "paid"
    if re.search(r"免费|白嫖|魔搭|不花钱", t):
        return "free"
    if re.search(r"方舟|付费|收费|seedream|ark", t, re.I):
        return "paid"
    if re.match(r"^(可以|行|好|好的|嗯|要|用吧|画吧)", t):
        return "free"
    return ""


def _pure_route_choice(text: str) -> bool:
    """这句是不是只在说画图通道（如“用智谱清言模型吧”），没有新的画面描述。"""
    t = str(text or "").strip()
    if not t or len(t) > 24 or not _requested_route(t):
        return False
    rest = _strip_route_prefix(t)
    rest = re.sub(r"(?:清言|模型|通道|模式|画图|生成|画)", "", rest)
    rest = re.sub(r"[\s，,。！!？?吧呀啊了的]+", "", rest)
    return len(rest) <= 1


def _pending_put(chat_id: str, prompt: str, mid: str, ref_bytes: bytes = None, high: bool = False, ref_mode: str = "") -> None:
    if not chat_id:
        return
    _PENDING[chat_id] = {
        "prompt": prompt,
        "mid": mid,
        "ref": ref_bytes,
        "high": bool(high),
        "ref_mode": str(ref_mode or ""),
        "ts": time.time(),
    }


def _pending_get(chat_id: str):
    item = _PENDING.get(chat_id)
    if not item:
        return None
    if time.time() - float(item.get("ts") or 0) > _PENDING_TTL:
        _PENDING.pop(chat_id, None)
        return None
    return item


def _pending_pop(chat_id: str):
    item = _pending_get(chat_id)
    _PENDING.pop(chat_id, None)
    return item


_STARTED = {}
_STARTED_TTL = 900


def _already_started(chat_id: str, mid: str) -> bool:
    it = _STARTED.get(chat_id or "")
    if not it or not mid:
        return False
    if time.time() - float(it.get("ts") or 0) > _STARTED_TTL:
        _STARTED.pop(chat_id, None)
        return False
    return it.get("mid") == mid


def _recent_started(chat_id: str, ttl: float = 240.0):
    """最近是否刚开过一张画图任务（用来拦住确认后又补一句“用智谱”导致的重复出图）。"""
    it = _STARTED.get(chat_id or "")
    if not it:
        return None
    if time.time() - float(it.get("ts") or 0) > min(float(ttl), _STARTED_TTL):
        _STARTED.pop(chat_id, None)
        return None
    return it


def _mark_started(chat_id: str, mid: str, choice: str = "", prompt: str = "") -> None:
    if not chat_id:
        return
    _STARTED[chat_id] = {"mid": mid, "ts": time.time(), "choice": choice, "prompt": prompt}
    if len(_STARTED) > 200:
        for _k in sorted(_STARTED, key=lambda k: _STARTED[k]["ts"])[:100]:
            _STARTED.pop(_k, None)


def _clear_started(chat_id: str, mid: str = "") -> None:
    """直画后台任务结束后清掉本次 _STARTED 记录（不动后来新起的另一张图）。"""
    it = _STARTED.get(chat_id or "")
    if it and (not mid or it.get("mid") == mid):
        _STARTED.pop(chat_id or "", None)


def start_confirmed_draw(chat_id: str, choice: str, prompt: str = "", mid: str = "") -> str:
    """用户点了「免费/方舟」或回了文字后，真正开始画。

    卡片按钮的 value 里也带 prompt/mid，服务重启丢了内存还能兜底。
    """
    item = _pending_pop(chat_id) or {}
    p = str(prompt or item.get("prompt") or "").strip()
    m = str(mid or item.get("mid") or "").strip()
    ref = item.get("ref")
    ref_mode = str(item.get("ref_mode") or "")
    choice = str(choice or "").lower()
    if m and _already_started(chat_id, m):
        # 同一张图重复点按钮（或文字回完又点卡片）：二次点击直接拦住，别画两张、别烧两次额度
        return "这张已经在画了，别重复点～"
    if choice == "cancel":
        return "好，这张先不画"
    if not p or not m:
        return "这张的确认过期了，重新发一次「画…」"
    _mark_started(chat_id, m, choice=choice, prompt=p)
    if choice == "free":
        route, only = "free", ""
        ack = "🐢 好，走免费魔搭，约 60~80 秒，画好直接发你"
    elif choice == "zhipu":
        route, only = "", "zhipu4"
        ack = "⚡ 好，直接用智谱 CogView-4，约 10 秒"
    else:
        route, only = "paid", ""
        if ref_mode == "web":
            ack = "🔥 好，走方舟 Seedream，先找角色参考图再画，约 30~60 秒；画好直接发你"
        else:
            ack = "🔥 好，走方舟 Seedream，约 10~20 秒；画不出来自动落智谱 CogView-4"

    def _bg():
        try:
            note = draw(m, p, chat_id, fast=(choice != "free"), ref_bytes=ref, route=route, only=only, ref_mode=ref_mode)
            if note:
                from . import convs

                convs.send_text(chat_id, note)
            try:
                from . import convlog as _convlog

                _convlog.note_turn(chat_id, f"确认画图：{p}", note or "图片已发送")
            except Exception:
                pass
        except Exception as exc:
            log.warning("确认后画图异常: %s", exc)
            try:
                from . import convlog as _convlog

                _convlog.note_turn(chat_id, f"确认画图：{p}", f"画图失败：{exc}")
            except Exception:
                pass

    threading.Thread(target=_bg, daemon=True).start()
    return ack

# ---- 意图识别 ----
_CMD = re.compile(r"^/(draw|image|img|paint|画|画图|生图|绘图)\s+(.+)$", re.I | re.S)

_VERBS = r"(?:画|绘制|生成|来|出|做|搞|整|弄)"
_NOUNS = r"(?:图片|图像|照片|插画|海报|壁纸|头像|表情包|logo|图标|封面|画作|漫画|图|画)"
_LEAD = r"(?:请问|问一下|麻烦你?|麻烦|你帮我|帮我|帮忙|给我|替我|我想|我要|能不能|能否|可不可以|能不能帮我|可以|能|行不行|好不好)*"

_ASK = re.compile(r"^(怎么|如何|为什么|为啥|什么|哪|是不是|能不能|可不可以|有没有)")
_QUESTION = re.compile(r"(怎么|如何|为什么|为啥|什么原理|吗|呢|哪个|哪些|教程|代码|实现)")

_IMG_WORD = re.compile(_NOUNS, re.I)

# 只剩这些词 = 没给具体内容，不能直接开画
_HOLLOW = re.compile(
    r"^(?:一张|一幅|一个|张|幅|个)?\s*(?:图片|图像|照片|插画|海报|壁纸|头像|表情包|"
    r"logo|图标|封面|画作|漫画|图|画)$",
    re.I,
)

# 「像要画图，但没说画什么」：命中就回一句引导，别把消息丢给语言模型去解释
_IMG_INTENT = re.compile(
    r"(?:画|绘制|生成|做|出|来|搞|整|弄)(?:一下|个|张|幅|一张|一幅)?"
    r"[^，。,.!?！？]{0,6}(?:图片|图像|照片|插画|海报|壁纸|头像|表情包|logo|图标|封面|漫画|图|画)",
    re.I,
)
_NON_IMAGE = re.compile(r"视频|配音|音乐|歌曲|语音|转写|纪要|表格|表单|列表|一张表(?!情)|框架图|结构图|代码|文档|重点|笔记|提纲", re.I)
# “别给我画图/不用画/不是要你画/只是想问问…”是咨询或否定，不能当成“要图但没说画什么”
_NEGATED_DRAW = re.compile(
    r"^(?:那|嗯|哦|啊)?[，,、\s]*(?:我)?(?:不是|不想要|不需要|不想|不用|不要|别|没让你|谁让你|"
    r"只是问|只是想问|只是想了解|想问|问问|想知道|问一下)"
)
# 菜单「默认出图」待用期间，纯寒暄/感谢不是画面描述，别自动拼成“画一张 谢谢”。
_MENU_CHAT_ONLY = re.compile(
    r"^(?:谢谢|谢了|多谢|你好|您好|在吗|嗨|hi|hello|好的|好|行|可以|收到|明白|知道了|辛苦了|"
    r"没事|算了|不用了|不画了|先不画|取消|ok|okay|嗯|哦|哈哈+)[\s，,。！!？?~～…]*$",
    re.I,
)

# 「画一张」「帮我画个」这类只说了动作没说画什么：要给引导，
# 不能把「一张」当成描述词丢进画图确认卡。
_BARE_DRAW = re.compile(
    r"^(?:请|麻烦|帮我|帮忙|给我|替我|我想|我要|能|可以)*\s*(?:"
    r"(?:画|绘制|涂)(?:一下)?(?:\s*(?:一[张幅个只条头匹棵朵面]|张|幅|个|只|条|头|匹))?"
    r"|生成(?:一下)?\s*(?:一[张幅个只条头匹棵朵面]|张|幅|个|只|条)"
    r"|(?:整|搞|弄)(?:一下)?\s*一[张幅个只]"
    r")\s*[。.!！~～]*$"
)
# 「一张」「一幅图」「个」这类量词残余，不是画面描述
_MEASURE_ONLY = re.compile(
    r"^一?[张幅个只条头匹棵朵面]\s*(?:图片|图像|照片|插画|海报|壁纸|头像|表情包|logo|图标|封面|画作|漫画|图|画|绘画|作品)?$",
    re.I,
)


def want_image(text) -> bool:
    """明显是「要一张图」的口气，但没交代画什么——用来拦住语言模型抢答。"""
    t = str(text or "").strip()
    if not t or len(t) > 200:
        return False
    if "?" in t or "？" in t or _ASK.match(t) or _QUESTION.search(t):
        return False
    if _NON_IMAGE.search(t) or _NEGATED_DRAW.match(t):
        return False
    if _BARE_DRAW.match(t):
        return True
    return bool(_IMG_INTENT.search(t))


def _image_cfg() -> dict:
    return config.load().get("image") or {}


# ---- 快档：只在句首/句尾出现才算，免得「画一张快速奔跑的马」被误判成加急 ----
_FAST_ANCHOR = re.compile(
    r"(?:^|[\s，,。])(快点|快一点|快些|赶紧|马上|加急|急用|急着|quick|fast)"
    r"(?=[\s，,。]|$|画|绘|生成|来|出|做|搞|弄)",
    re.I,
)


def is_fast(text: str) -> bool:
    """用户催不催？催就走 CogView-4（13 秒，0.06 元/张）。"""
    return bool(_FAST_ANCHOR.search(str(text or "")))


def strip_fast(text: str) -> str:
    """把催单词从提示词里摘掉，别让它们混进画面描述。"""
    t = _FAST_ANCHOR.sub(" ", str(text or ""))
    return re.sub(r"\s{2,}", " ", t).strip(" 　，,。")


_PROMPT_TAIL = (
    re.compile(r"(?:的|之)\s*(?:图片|图像|照片|插画|海报|壁纸|头像|表情包|漫画|画作|图|画)$"),
    re.compile(r"(?:图片|图像|照片|插画|海报|壁纸|表情包|漫画|画作)$"),
)


_SOFT_TAIL_WORDS = ("谢谢", "谢了", "多谢", "看看", "呗", "啦", "哈", "呀", "啊", "哦", "嘛", "吧")
_SOFT_TAIL_BLACKLIST = ("酒吧", "网吧", "贴吧", "书吧", "水吧", "氧吧", "茶吧", "餐吧")


def _strip_soft_tail(p: str) -> str:
    """「画一只猫吧，谢谢」→ 猫；句尾客套/语气词别混进画面描述。"""
    out = str(p or "").strip(" 　:：,，。")
    for _ in range(4):
        changed = False
        for w in _SOFT_TAIL_WORDS:
            if out.endswith(w) and len(out) > len(w):
                base = out[:-len(w)].rstrip(" 　:：,，。!！~～")
                if not base:
                    continue
                if out in _SOFT_TAIL_BLACKLIST or (w == "吧" and len(out) >= 2 and out[-2:] in _SOFT_TAIL_BLACKLIST):
                    continue
                out = base
                changed = True
                break
        if not changed:
            break
    return out


def _strip_prompt_tail(p: str) -> str:
    """「画一只黄色橘猫…的图片」：句尾的“的图片/的照片”是句式外壳，不是画面内容。"""
    s = str(p or "").strip(" 　:：,，。")
    for pat in _PROMPT_TAIL:
        s2 = pat.sub("", s).strip(" 　:：,，。")
        if s2 and s2 != s:
            return s2
    return s


_POLITE_DRAW_TAIL = re.compile(r"[\s，,。.!！~～]*(?:可以么|好不好|行不行)[\s，,。.!！~～]*$")


def parse(text: str):
    """从一句话里认出「要画什么」，认不出返回 None。"""
    t = str(text or "").strip()
    if not t or len(t) > 200:
        return None
    # 分流 Agent 归一化后的句子可能保留「用免费通道画一只猫」这种通道前缀；
    # 通道由 try_handle 另行读取，这里先把前缀剥掉再抽画面。
    if _requested_route(t):
        _body = _strip_route_prefix(t)
        if _body:
            t = _body
    m = _CMD.match(t)
    if m:
        prompt = _strip_soft_tail(m.group(2).strip(" 　:：,，。"))
        if _MEASURE_ONLY.match(prompt):
            return None
        return _strip_prompt_tail(prompt) or None  # /draw 后面写一个字也行（"猫"）
    if _NON_IMAGE.search(t):
        return None  # 「画个表格/写段代码」不是出图
    # 「帮我画一只猫可以么/好不好/行不行」把客套问尾剥掉，别画成“猫可以么”。
    if _POLITE_DRAW_TAIL.search(t):
        cand = _POLITE_DRAW_TAIL.sub("", t).strip()
        if cand and re.search(r"(?:画|绘制|生成|做|出|来|搞|整|弄)", cand):
            t = cand
    # 礼貌问句「请问可以帮我画一只猫吗」先剥句尾“吗”再当请求识别；
    # “画一只猫好吗/行吗”不剥，避免把“好/行”吃进描述或把真提问当出图。
    if t.endswith("吗") and not _QUESTION.search(t[:-1]) and not re.search(r"(?:好|行|可以|对|是|够|能)吗$", t):
        cand = t[:-1].strip()
        if re.search(r"(?:画|绘制|生成|做|出|来|搞|整|弄)", cand):
            t = cand
    _am = _ASK.match(t)
    _polite_draw_ask = bool(
        _am
        and _am.group(1) in ("能不能", "可不可以")
        and re.match(r"^(?:能不能|可不可以)\s*(?:帮我|帮忙|给我|替我)?\s*(?:画|绘制|生成)", t)
    )
    if "?" in t or "？" in t or (_am and not _polite_draw_ask) or _QUESTION.search(t):
        return None
    m = re.match(
        r"^" + _LEAD + r"\s*" + _VERBS + r"(?:一下)?\s*"
        r"(?:一[张幅个只条头匹棵朵面]|张|幅|个|只|条|头|匹)?\s*" + _NOUNS + r"?\s*[：:，,、]?\s*(.+)$",
        t,
    )
    if not m:
        return None
    prompt = _strip_soft_tail(m.group(1).strip(" 　:：,，。"))
    # 只是「生成一段代码」这类，不算画图：句子里得有图/画类字眼，
    # 或者明确是"生成一张/一幅 + 具体描述"（图像类量词才算）
    if not _IMG_WORD.search(t) and not t.startswith("画"):
        if not re.match(
            r"^" + _LEAD + r"(?:生成|绘制|做|出|来)\s*(?:一张|一幅|张|幅)\s*.{2,}$", t
        ):
            return None
    # 只有"图片/照片/一张图"这种空洞词，说明他还没想好画什么：问一句，别默认出图
    if _HOLLOW.match(prompt.strip(" 　")) or _MEASURE_ONLY.match(prompt.strip(" 　")):
        return None
    # "生成图片"会被切成"片"：单字且是图类字残余，就当没说清楚
    if len(prompt) <= 1 and prompt in "片图图画影":
        return None
    # 一个字也算（"画只猫"里就剩"猫"），空洞词上面已经挡掉了
    return _strip_prompt_tail(prompt) or None


# ---- 最近一张图的自然追问（“再来一张，换成夜景”“把雨改成雪”）----
_IMG_FOLLOW_CUE = re.compile(
    r"(?:再来一[张幅个]|再画|重新画|重画|重新生成|换个(?:风格|背景|颜色|姿势|季节|场景|角度|画风)|换一种|"
    r"改成|换成|改为|把[^，。,.!?]{1,30}(?:改成|换成|改为)|加(?:上|点|个)|去掉|删掉|少一点|多一点|更[^，。,.!?]{1,8}一点)"
)
_IMG_FOLLOW_STOP = re.compile(r"(?:代码|程序|函数|python|sql|bug|excel|表格|ppt|word|文档|视频|资源|电影|搜索)", re.I)
_IMG_CLARIFY = re.compile(r"^(?:(?:我的意思是|我的意思就是|我是说|我说的是|准确地说|准确说|更正一下|应该是|不是[，,]\s*)\s*[，,：:]?\s*)+")


def _common_tail_merge(old: str, new: str):
    """「下雨天的长沙老街，烟火气」+「下雪的长沙老街」→ 保留尾部风格要求，只换前半段。"""
    old, new = str(old or "").strip(), str(new or "").strip()
    for k in range(min(len(new), 12), 2, -1):
        suf = new[-k:]
        if not re.search(r"[\u4e00-\u9fa5A-Za-z]{2,}", suf):
            continue
        idx = old.find(suf)
        if idx >= 0:
            return (new + old[idx + k:]).strip()
    return ""


def _followup_prompt(chat_id: str, raw: str):
    """本地图上下文还在时，把「改成…/再来一张…/把A换成B」变成新的画图描述。"""
    try:
        st = state.creation_get(chat_id, kind="image")
    except Exception:
        st = None
    if not st or not st.get("prompt"):
        return None
    t = str(raw or "").strip()
    if not t or len(t) > 180 or _IMG_FOLLOW_STOP.search(t):
        return None
    if re.match(r"^(?:怎么|如何|为什么|为啥|什么是|介绍一下)", t):
        return None
    clarify = bool(_IMG_CLARIFY.match(t))
    if not clarify and not _IMG_FOLLOW_CUE.search(t):
        return None
    old = str(st.get("prompt") or "").strip()
    s = _IMG_CLARIFY.sub("", t).strip() if clarify else t
    s = re.sub(r"^(?:那|嗯|哦|哎)[，,、\s]*", "", s)
    s = re.sub(r"^(?:再来一[张幅个]|再画一?[张幅个]?|重新画一?[张幅个]?|重画一?[张幅个]?|重新生成一?[张幅个]?)[，,、：:\s]*", "", s)
    s = s.strip(" 。！!？?")
    if not s:
        return None
    if clarify and len(s) >= 4 and not re.search(r"(?:改成|换成|改为|把)", s):
        return s
    m = re.search(r"把(.{1,24}?)(?:改成|换成|改为|换为)(.+)", s)
    if m and m.group(1).strip() in old:
        return old.replace(m.group(1).strip(), m.group(2).strip(" 。"), 1)
    m2 = re.match(r"^(?:改成|换成|改为|换为)(.+)$", s)
    if m2:
        newpart = m2.group(1).strip(" 。")
        merged = _common_tail_merge(old, newpart)
        return merged or f"{old}；调整为：{newpart}"
    return f"{old}；按追加要求调整：{s}"


# ---- 提示词英文化：flux 对中文理解一般，先翻一遍更像样 ----
def _translate(prompt: str) -> str:
    llm = config.llm()
    key = str(llm.get("api_key") or "")
    base = str(llm.get("base_url") or "").rstrip("/")
    if not key or not base or not re.search(r"[\u4e00-\u9fa5]", prompt):
        return prompt
    try:
        r = requests.post(
            base + "/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json={
                "model": llm.get("model") or "deepseek-chat",
                "messages": [
                    {"role": "system", "content": "把用户的画图描述译成简洁英文提示词，补上合适的风格与画面细节词，只输出英文提示词本身，不要解释。"},
                    {"role": "user", "content": prompt},
                ],
                "max_tokens": 120,
                "temperature": 0.4,
            },
            timeout=25,
        )
        if r.status_code == 200:
            out = (r.json()["choices"][0]["message"].get("content") or "").strip()
            if out and len(out) < 600:
                return out
    except Exception as exc:
        log.info("提示词翻译失败，直接用原文: %s", exc)
    return prompt


# ---- 出图前补设定：别让模型凭印象瞎编角色 ----
_ENH_CACHE = {}
_NAME_HINT = re.compile(
    r"《|》|神子|雷神|将军|胡桃|初音|刻晴|甘雨|芙宁娜|纳西妲|明日香|绫波|saber|Saber|"
    r"[A-Za-z]{4,}|角色|人物|cos|动漫|游戏里的",
)


def _enhance(prompt: str, cfg: dict) -> str:
    """把一句话扩成可执行的画面描述；涉及已知角色就先查设定再写。

    为什么做这一步：直接丢「画八重神子」给生图模型，它只会按自己看到过的碎片
    拼一个大概，发型、配色、服装经常错。先补准设定，出图才像本人。
    """
    sub = cfg.get("enhance") or {}
    if sub.get("enabled", True) is False:
        return prompt
    key = (prompt or "").strip()
    if not key:
        return prompt
    if key in _ENH_CACHE:
        return _ENH_CACHE[key]
    llm = config.llm()
    api = str(llm.get("api_key") or "")
    base = str(llm.get("base_url") or "").rstrip("/")
    if not api or not base:
        return prompt

    facts = ""
    try:
        if _NAME_HINT.search(prompt):
            from . import search as _s

            for it in (_s.search(f"{prompt} 角色 设定 外观 服装", 3) or [])[:3]:
                snip = str(it.get("snippet") or it.get("content") or "").strip()
                if snip:
                    facts += snip[:260] + "\n"
            if facts:
                log.info("已查到角色资料 %d 字", len(facts))
    except Exception as exc:
        log.info("角色资料检索跳过: %s", exc)

    # 先按 Qwen 官方的中文改写规范跑一遍（app/promptspec.py，直接搬的开源代码）；
    # 跑不通再退回下面这段自己写的短提示。
    try:
        from . import promptspec

        if not facts and _NAME_HINT.search(prompt):
            try:
                from . import search as _s

                for it in (_s.search(f"{prompt} 角色 设定 外观 服装", 3) or [])[:3]:
                    snip = str(it.get("snippet") or it.get("content") or "").strip()
                    if snip:
                        facts += snip[:260] + "\n"
            except Exception as exc:
                log.info("角色资料检索跳过: %s", exc)
        got = promptspec.polish(prompt, config.llm(), facts)
        if got:
            _ENH_CACHE[key] = got
            log.info("官方规范改写成功 %s → %s", key[:16], got[:50])
            return got
    except Exception as exc:
        log.info("官方规范不可用，用内置短提示: %s", exc)

    sys_p = (
        "你是画图提示词工程师。把用户的一句话改写成一段具体、可执行的画面描写（80~160 字，中文）："
        "如果涉及已知的动漫/游戏角色或影视人物，严格按公认设定写准发型发色、瞳色、服装款式与配色、"
        "标志性配饰和体态，绝不改变角色身份、绝不编造不存在的设定；资料不足就只做合理补充。"
        "补上镜头、光线、画风。只输出描述本身，不要解释、不要加引号。"
    )
    user_p = prompt if not facts else f"用户描述：{prompt}\n可参考的资料：\n{facts}"
    try:
        r = requests.post(
            base + "/chat/completions",
            headers={"Authorization": "Bearer " + api, "Content-Type": "application/json"},
            json={
                "model": llm.get("model") or "deepseek-chat",
                "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}],
                "max_tokens": 300,
                "temperature": 0.5,
            },
            timeout=25,
        )
        if r.status_code == 200:
            out = (r.json()["choices"][0]["message"].get("content") or "").strip().strip('"“”')
            if 10 < len(out) < 600:
                _ENH_CACHE[key] = out
                log.info("提示词已补设定 %s → %s", key[:20], out[:50])
                if len(_ENH_CACHE) > 200:
                    _ENH_CACHE.clear()
                return out
    except Exception as exc:
        log.info("提示词增强失败，用原话: %s", exc)
    _ENH_CACHE[key] = prompt
    return prompt


# ---- 参考图通道：先搜到「长什么样」，再按图生成 ----
def _shrink_ref(raw: bytes, max_side: int = 1024) -> bytes:
    try:
        import io as _io

        from PIL import Image

        im = Image.open(_io.BytesIO(raw)).convert("RGB")
        im.thumbnail((max_side, max_side))
        out = _io.BytesIO()
        im.save(out, "JPEG", quality=85)
        return out.getvalue()
    except Exception:
        return raw


_REF_DESC_CACHE = {}
_REF_DESC_BY_URL = {}


def _ref_hash(ref: bytes) -> str:
    import hashlib

    return hashlib.sha1(ref or b"").hexdigest()


def _ref_describe(ref: bytes) -> str:
    """看图说话：把参考图里的人物外观写成文字，给快档文生图复用。

    快档（CogView-4）吃不了参考图，但吃得下准确的外观描述——这比让纯文本
    模型凭记忆编要准，也比图生图排队快一个数量级。成功结果按图片哈希缓存；
    视觉模型偶发 429/超时时，同一张参考图下次还能复用旧描述，不再退回瞎画。
    """
    key = _ref_hash(ref)
    if key in _REF_DESC_CACHE:
        return _REF_DESC_CACHE[key]
    try:
        from . import vision

        q = ("客观描述图中人物的外观，逐项写清楚：发型与发色、瞳色、脸型、服装款式与主配色、"
             "标志性配饰、身材与气质。只输出描述本身，200 字以内。")
        out = vision._ask(ref, q)
        if isinstance(out, (tuple, list)):   # _ask 返回 (文本, 档案id)
            out = out[0] if out else ""
        txt = str(out or "").strip()[:400]
        if txt:
            _REF_DESC_CACHE[key] = txt
        return txt
    except Exception as exc:
        log.info("参考图转文字失败: %s", exc)
        return ""


def _looks_blank(data: bytes) -> bool:
    """识别"空图"：纯白、纯黑、几乎没细节。魔搭偶尔返回一块白板，不能直接甩给用户。"""
    try:
        import io as _io

        from PIL import Image, ImageStat

        im = Image.open(_io.BytesIO(data)).convert("L")
        im.thumbnail((128, 128))
        return float(ImageStat.Stat(im).stddev[0]) < 6.0
    except Exception:
        return False


def _sf_conf(cfg: dict) -> dict:
    return cfg.get("siliconflow") or {}


def _edit_chain(cfg: dict) -> list:
    """图生图通道顺序：付费（硅基 Qwen-Edit）优先，魔搭免费兜底。

    用户 2026-12-15 明确：付费可以，免费当备用。没配 key 时自动只剩免费档，
    不会因为"想付费"反而画不出来。
    """
    chain = []
    ark = cfg.get("ark") or {}
    if ark.get("enabled", True) and str(ark.get("api_key") or "").strip():
        chain.append("ark")
    sf = _sf_conf(cfg)
    if sf.get("enabled", True) and str(sf.get("api_key") or "").strip():
        chain.append("siliconflow")
    if str(((cfg.get("modelscope") or {}).get("api_key")) or "").strip():
        chain.append("modelscope")
    return chain


def _gen_sf_edit(prompt: str, ref: bytes, cfg: dict) -> bytes:
    """硅基流动 Qwen-Image-Edit（付费 0.3 元/张，不用排队）。

    接口与魔搭不同：底图字段叫 image（data URL），尺寸叫 image_size，
    steps/guidance 叫 num_inference_steps/guidance_scale，返回的是图片 URL。
    """
    sf = _sf_conf(cfg)
    key = str(sf.get("api_key") or "")
    if not key:
        raise RuntimeError("没配 siliconflow api_key")
    base = str(sf.get("base") or "https://api.siliconflow.cn").rstrip("/")
    b64 = base64.b64encode(_shrink_ref(ref)).decode()
    size = str(sf.get("size") or "1024x1024")
    r = requests.post(
        base + "/v1/images/generations",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json={
            "model": sf.get("model") or "Qwen/Qwen-Image-Edit-2509",
            "prompt": prompt,
            "image": "data:image/jpeg;base64," + b64,
            "image_size": size,
            "batch_size": 1,
            "num_inference_steps": int(sf.get("steps") or 30),
            "guidance_scale": float(sf.get("guidance") or 4.0),
            "negative_prompt": str(sf.get("negative") or (
                "低分辨率，低画质，肢体畸形，手指畸形，画面过饱和，蜡像感，人脸无细节，"
                "过度光滑，画面具有AI感，构图混乱，文字模糊，扭曲，水印，logo，多余的手指，"
                "纯色背景，大面积单色，过曝，荧光色，扁平背景"
            )),
        },
        timeout=float(sf.get("timeout") or 180),
    )
    if r.status_code != 200:
        raise RuntimeError(f"硅基 HTTP {r.status_code}: {r.text[:120]}")
    body = r.json()
    imgs = body.get("images") or []
    url = (imgs[0] or {}).get("url") if imgs else ""
    if not url:
        raise RuntimeError(f"硅基没返回图片: {str(body)[:120]}")
    d = requests.get(url, timeout=60)
    if d.status_code != 200 or len(d.content) < 1024:
        raise RuntimeError(f"硅基图下载失败 {d.status_code}")
    return d.content


def _ark_allowed(prompt: str, cfg: dict) -> bool:
    """方舟 Seedream 的输出审核会按版权拦二次元 IP（八重神子直接 400），
    命中已知 IP 词就别浪费那 25 AFP 和 18 秒，直接走魔搭。"""
    sub = cfg.get("ark") or {}
    words = sub.get("ip_skip") or []
    low = (prompt or "").lower()
    return not any(str(w).lower() in low for w in words if w)


def _gen_edit(prompt: str, ref: bytes, cfg: dict):
    """图生图总入口：按 _edit_chain 依次试，返回 (字节, 通道名)。"""
    errs = []
    chain = _edit_chain(cfg)
    if "ark" in chain and not _ark_allowed(prompt, cfg):
        chain = [p for p in chain if p != "ark"]
        log.info("提示词命中 IP 跳过方舟，链=%s", chain)
    for provider in chain:
        try:
            if provider == "ark":
                data = _gen_ark_edit(prompt, ref, cfg)
            elif provider == "siliconflow":
                data = _gen_sf_edit(prompt, ref, cfg)
            else:
                data = _gen_ms_edit(prompt, ref, cfg)
            if _looks_blank(data):
                raise RuntimeError("返回空白图")
            return data, {"ark": "arkedit", "siliconflow": "siliconflow"}.get(provider, "msedit")
        except Exception as exc:
            log.warning("图生图通道 %s 失败: %s", provider, exc)
            errs.append(f"{provider}:{exc}")
    raise RuntimeError("；".join(errs) or "没有可用的图生图通道")


def _gen_ms_edit(prompt: str, ref, cfg: dict) -> bytes:
    """魔搭 Qwen-Image-Edit：拿参考图当主角，按提示词重画场景。

    ref 可以是单张 bytes，也可以是 [场景底图, 角色参考图] 两张力度的列表。
    Qwen-Image-Edit-2509 的 image_url 传数组就是多图参考；实测两图能走通，
    第一张管姿势/构图，第二张管角色身份。
    """
    sub = cfg.get("modelscope") or {}
    key = str(sub.get("api_key") or "")
    if not key:
        raise RuntimeError("没配 modelscope token")
    base = str(sub.get("base") or "https://api-inference.modelscope.cn").rstrip("/")
    hdr = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    _refs = list(ref) if isinstance(ref, (list, tuple)) else [ref]
    _imgs = ["data:image/jpeg;base64," + base64.b64encode(_shrink_ref(_r)).decode() for _r in _refs]
    _sz = sub.get("edit_size") or sub.get("size")
    if not _sz:
        _base = cfg.get("size") or 1024
        _sz = f"{int(_base)}x{int(_base)}" if isinstance(_base, (int, float)) else str(_base)
    if "x" not in str(_sz):
        _sz = f"{int(_sz)}x{int(_sz)}"
    r = requests.post(
        base + "/v1/images/generations",
        headers={**hdr, "X-ModelScope-Async-Mode": "true"},
        json={
            "model": sub.get("edit_model") or "Qwen/Qwen-Image-Edit-2509",
            "prompt": prompt,
            # 单图传字符串；多图传数组（Qwen-Image-Edit-2509 多图参考）。
            # 之前注释说数组会出空白图，是只试过旧版 2509 的单图接口，实测多图可用。
            "image_url": _imgs if len(_imgs) > 1 else _imgs[0],
            "size": str(_sz),
            "steps": int(sub.get("edit_steps") or 40),
            "guidance": float(sub.get("edit_guidance") or 4.0),
            # 官方示例里的中文负向词，照抄（Qwen-Image README）
            "negative_prompt": str(sub.get("negative") or (
                "低分辨率，低画质，肢体畸形，手指畸形，画面过饱和，蜡像感，人脸无细节，"
                "过度光滑，画面具有AI感，构图混乱，文字模糊，扭曲，水印，logo，多余的手指，"
                "纯色背景，大面积单色，过曝，荧光色，扁平背景"
            )),
        },
        timeout=40,
    )
    if r.status_code != 200:
        raise RuntimeError(f"参考图提交失败 {r.status_code}: {r.text[:120]}")
    j = r.json() or {}
    tid = j.get("task_id") or ""
    if not tid:
        raise RuntimeError(f"参考图没拿到 task_id: {str(j)[:100]}")

    tmo = float(sub.get("edit_timeout") or sub.get("timeout") or 200)
    t0 = time.time()
    delay = 5.0
    while time.time() - t0 < tmo:
        time.sleep(delay)
        delay = min(8.0, delay + 0.5)
        try:
            q = requests.get(
                f"{base}/v1/tasks/{tid}",
                headers={**hdr, "X-ModelScope-Task-Type": "image_generation"},
                timeout=30,
            )
            s = q.json() if q.status_code == 200 else {}
        except Exception:
            continue
        st = str(s.get("task_status") or "").upper()
        if st in ("SUCCEED", "SUCCEEDED"):
            urls = s.get("output_images") or []
            if not urls:
                raise RuntimeError("参考图任务成功但没图片")
            img = requests.get(urls[0], timeout=90)
            if img.status_code != 200:
                raise RuntimeError("参考图下载失败")
            if _looks_blank(img.content):
                raise RuntimeError("参考图通道返回空白图")
            return _trim_border(img.content)
        if st in ("FAILED", "FAIL", "CANCELED"):
            raise RuntimeError(f"参考图生成失败: {str(s)[:120]}")
    raise RuntimeError("参考图生成超时")


# ---- 生图通道 ----
def _gen_pollinations(prompt: str, cfg: dict) -> bytes:
    sub = cfg.get("pollinations") or {}
    base = str(sub.get("base") or "https://image.pollinations.ai/prompt/").rstrip("/") + "/"
    size = int(cfg.get("size") or 1024)
    params = {
        "width": size, "height": size, "nologo": "true",
        "model": sub.get("model") or "flux", "seed": random.randint(1, 10 ** 6),
        "enhance": "false", "safe": "false",
    }
    url = base + urllib.parse.quote(prompt, safe="") + "?" + urllib.parse.urlencode(params)
    deadline = time.time() + float(cfg.get("timeout") or 120)
    wait = 0
    for i in range(3):
        r = requests.get(url, timeout=90)
        ct = (r.headers.get("content-type") or "").lower()
        if r.status_code == 200 and ct.startswith("image"):
            return r.content
        if r.status_code == 402:  # 免费额度：1 张 / 45 秒 / IP
            try:
                wait = int((r.json().get("error") or {}).get("retryAfter") or 0) or 40
            except Exception:
                wait = 40
        elif r.status_code >= 500:
            wait = 5 * (i + 1)
        else:
            raise RuntimeError(f"生图通道返回 {r.status_code}: {r.text[:120]}")
        if time.time() + wait > deadline:
            raise RuntimeError(f"免费通道限速中，还需等约 {wait} 秒")
        log.info("生图等待 %ds 后重试（第 %d 次）", wait, i + 1)
        time.sleep(wait)
    raise RuntimeError("生图通道连续失败")


def _gen_ark_edit(prompt: str, ref: bytes, cfg: dict) -> bytes:
    """火山方舟 Seedream 图生图（Agent Plan 套餐内：25 输入 + 65 输出 = 90 AFP）。

    和文生图的区别只有三处：image 传底图、size 用档位名、watermark 关掉。
    """
    sub = cfg.get("ark") or {}
    key = str(sub.get("api_key") or "")
    if not key:
        raise RuntimeError("没配 ark key")
    _size = str(sub.get("edit_size") or "1536x1536")
    _need = imgquota.ark_afp_cost(_size, inputs=1)
    if imgquota.afp_left() < _need:
        raise RuntimeError(f"Agent Plan AFP 不足（本次约 {_need}，剩 {imgquota.afp_left()}），切备用通道")
    b64 = base64.b64encode(_shrink_ref(ref)).decode()
    r = requests.post(
        str(sub.get("base") or "https://ark.cn-beijing.volces.com/api/v3").rstrip("/") + "/images/generations",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json={
            "model": sub.get("edit_model") or sub.get("model") or "doubao-seedream-5-5",
            "prompt": prompt,
            "image": "data:image/jpeg;base64," + b64,
            "size": _size,
            "response_format": "b64_json",
            "watermark": False,
        },
        timeout=float(sub.get("timeout") or 180),
    )
    if r.status_code != 200:
        raise RuntimeError(f"方舟图生图 {r.status_code}: {r.text[:140]}")
    item = (r.json().get("data") or [{}])[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    if item.get("url"):
        img = requests.get(item["url"], timeout=90)
        if img.status_code == 200:
            return img.content
    raise RuntimeError("方舟图生图没返回图片")


def _gen_ark(prompt: str, cfg: dict) -> bytes:
    sub = cfg.get("ark") or {}
    key = str(sub.get("api_key") or "")
    if not key:
        raise RuntimeError("没配 ark key")
    size = int(cfg.get("size") or 1024)
    _size = str(sub.get("size") or f"{size}x{size}")
    _need = imgquota.ark_afp_cost(_size, inputs=0)
    if imgquota.afp_left() < _need:
        raise RuntimeError(f"Agent Plan AFP 不足（本次约 {_need}，剩 {imgquota.afp_left()}），切备用通道")
    r = requests.post(
        str(sub.get("base") or "https://ark.cn-beijing.volces.com/api/v3").rstrip("/") + "/images/generations",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json={
            "model": sub.get("model") or "doubao-seedream-5-0-flash-260915",
            "prompt": prompt,
            "size": _size,
            "response_format": "b64_json",
            "watermark": False,
        },
        timeout=float(cfg.get("timeout") or 120),
    )
    if r.status_code != 200:
        raise RuntimeError(f"方舟返回 {r.status_code}: {r.text[:120]}")
    data = r.json().get("data") or [{}]
    item = data[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    if item.get("url"):
        img = requests.get(item["url"], timeout=90)
        if img.status_code == 200:
            return img.content
    raise RuntimeError("方舟没返回图片")


def _gen_modelscope(prompt: str, cfg: dict) -> bytes:
    """魔搭 ModelScope：OpenAI 兼容但走异步任务，先拿 task_id 再轮询。

    每天有免费额度，适合先试效果；免费额度按「非商用试用」定位，别拿去批量刷。
    """
    sub = cfg.get("modelscope") or {}
    key = str(sub.get("api_key") or "")
    if not key:
        raise RuntimeError("没配 modelscope token")
    base = str(sub.get("base") or "https://api-inference.modelscope.cn").rstrip("/")
    hdr = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    # 魔搭超时单独算：免费通道排队时 120 秒也不一定出，死等没意义，
    # 到点就让它失败，好让后面的 CogView-4 顶上（70 秒是实测的成功/失败分界附近）
    tmo = float(sub.get("timeout") or cfg.get("timeout") or 120)
    r = requests.post(
        base + "/v1/images/generations",
        headers={**hdr, "X-ModelScope-Async-Mode": "true"},
        json={
            "model": sub.get("model") or "Qwen/Qwen-Image",
            "prompt": prompt,
            "size": sub.get("size") or "1024x1024",
        },
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"魔搭提交失败 {r.status_code}: {r.text[:120]}")
    task_id = (r.json() or {}).get("task_id")
    if not task_id:
        raise RuntimeError("魔搭没返回 task_id")

    t0 = time.time()
    delay, last = 5.0, "-"
    while time.time() - t0 < tmo:
        # 3 秒一滚会被限流（实测：同一条提示词 5 秒间隔 30 秒出图，3 秒间隔轮询 300 秒都没结果）
        time.sleep(delay)
        delay = min(8.0, delay + 0.5)
        try:
            q = requests.get(
                f"{base}/v1/tasks/{task_id}",
                headers={**hdr, "X-ModelScope-Task-Type": "image_generation"},
                timeout=30,
            )
            j = q.json() if q.status_code == 200 else {}
            st = str(j.get("task_status") or "").upper()
            last = f"{q.status_code}/{st or '-'}"
            if q.status_code != 200:
                log.warning("魔搭轮询 %s: %s", q.status_code, q.text[:100])
        except Exception as exc:
            last = f"异常 {type(exc).__name__}"
            log.warning("魔搭轮询异常: %s", exc)
            continue
        if st in ("SUCCEED", "SUCCEEDED"):
            urls = j.get("output_images") or []
            if not urls:
                raise RuntimeError("魔搭任务成功但没图片")
            img = requests.get(urls[0], timeout=90)
            if img.status_code != 200:
                raise RuntimeError(f"魔搭图片下载失败 {img.status_code}")
            return img.content
        if st in ("FAILED", "FAIL", "CANCELED"):
            raise RuntimeError(f"魔搭生成失败: {str(j)[:120]}")
    raise RuntimeError(f"魔搭生成超时（最后状态 {last}）")


def _relay_usage(cfg: dict) -> dict:
    """中转站余额：GET {base}/usage，官方协议，返回点数。查不到就空 dict。"""
    sub = cfg.get("relay") or {}
    key = str(sub.get("api_key") or "")
    base = str(sub.get("base") or "").rstrip("/")
    if not key or not base:
        return {}
    try:
        r = requests.get(base + "/usage", headers={"Authorization": "Bearer " + key}, timeout=6)
        if r.status_code != 200:
            return {}
        return r.json() or {}
    except Exception as exc:
        log.info("中转站余额查不到: %s", exc)
        return {}


def _pick_image_refs(obj, out: list) -> None:
    """在任意嵌套 JSON 里找图片地址/b64，兼容中转站几种返回写法。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            lk = str(k).lower()
            if isinstance(v, str):
                if v.startswith("http") and any(x in lk for x in ("url", "image", "output", "result")):
                    out.append(v)
                elif v.startswith("data:image"):
                    out.append(v)
            else:
                _pick_image_refs(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _pick_image_refs(v, out)


def _gen_relay(prompt: str, cfg: dict) -> bytes:
    """中转站（自有协议）：POST {base}/images，支持 generate/edit 同一地址。

    注意：这个站点的图片后端目前 502/524（Cloudflare 源站超时），
    所以 config 里 relay.enabled 保持 false，只在手动切过去时才走这里。
    """
    sub = cfg.get("relay") or {}
    key = str(sub.get("api_key") or "")
    if not key:
        raise RuntimeError("没配中转站 key")
    base = str(sub.get("base") or "").rstrip("/")
    body = {
        "model": sub.get("model") or "Seedream 5.5",
        "prompt": prompt,
        "aspect_ratio": sub.get("aspect_ratio") or "1:1",
        "quality": sub.get("quality") or "1K",
    }
    r = requests.post(
        base + "/images",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json=body,
        timeout=float(cfg.get("timeout") or 150),
    )
    if r.status_code != 200:
        raise RuntimeError(f"中转站 {r.status_code}: {r.text[:120]}")
    try:
        j = r.json()
    except Exception:
        raise RuntimeError(f"中转站返回的不是 JSON（{r.text[:80]}）")
    refs = []
    _pick_image_refs(j, refs)
    for ref in refs:
        if ref.startswith("data:image"):
            return base64.b64decode(ref.split(",", 1)[1])
        img = requests.get(ref, timeout=90)
        if img.status_code == 200 and img.content:
            return img.content
    raise RuntimeError(f"中转站没带回图片：{str(j)[:120]}")


def _gen_zhipu(prompt: str, cfg: dict, model: str = "") -> bytes:
    """智谱图像：cogview-3-flash 免费但只画半身，cogview-4 六分钱一张出全身。

    同一个 key，模型名决定画质。model 传空就用 config 里的默认值。
    """
    sub = cfg.get("zhipu") or {}
    key = str(sub.get("api_key") or "")
    if not key:
        raise RuntimeError("没配智谱 key")
    size = str(sub.get("size") or "1024x1024")
    r = requests.post(
        str(sub.get("base") or "https://open.bigmodel.cn/api/paas/v4").rstrip("/") + "/images/generations",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json={"model": model or sub.get("model") or "cogview-3-flash", "prompt": prompt, "size": size},
        timeout=float(cfg.get("timeout") or 120),
    )
    if r.status_code != 200:
        raise RuntimeError(f"智谱返回 {r.status_code}: {r.text[:120]}")
    data = r.json().get("data") or [{}]
    item = data[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    if item.get("url"):
        img = requests.get(item["url"], timeout=90)
        if img.status_code == 200:
            return img.content
    raise RuntimeError("智谱没返回图片")


def _crop_watermark(data: bytes, cfg: dict, ratio: float = 0.055) -> bytes:
    """免费/智谱通道右下角有水印，切掉底部一条。"""
    if cfg.get("crop_watermark") is False:
        return data
    try:
        import io

        from PIL import Image

        im = Image.open(io.BytesIO(data)).convert("RGB")
        w, h = im.size
        cut = int(h * ratio)
        if cut <= 0:
            return data          # 源头已关水印（image.zhipu.crop=0）就别切画面
        cut = max(16, cut)
        out = io.BytesIO()
        im.crop((0, 0, w, h - cut)).save(out, format="JPEG", quality=92)
        return out.getvalue()
    except Exception as exc:
        log.info("裁水印失败，用原图: %s", exc)
        return data


_LABEL = {
    "siliconflow": "硅基 Qwen-Edit（付费）",
    "arkedit": "方舟 Seedream（付费）",
    "modelscope": "魔搭 Qwen-Image",
    "zhipu": "智谱 CogView-3-Flash",
    "zhipu4": "智谱 CogView-4",
    "pollinations": "免费池",
    "ark": "方舟 Seedream",
    "relay": "中转站 Seedream",
    "msedit": "魔搭 Qwen-Image-Edit（参考图）",
}


def _providers(cfg: dict, fast: bool = False) -> list:
    """通道顺序：显式指定就只走它；auto 时按 ark_first 决定谁先。

    fast=True（用户说「快点」）：以前固定 CogView-4 先；开了 ark_first 后
    Seedream 5.5 实测 10~15 秒，也让方舟先，避免套餐额度闲着。
    """
    has_zp = bool((cfg.get("zhipu") or {}).get("api_key"))
    ms = str(((cfg.get("modelscope") or {}).get("api_key")) or "").strip()
    ark = str(((cfg.get("ark") or {}).get("api_key")) or "").strip()
    if fast and has_zp and not (ark and cfg.get("ark_first")):
        return ["zhipu4"] + (["modelscope"] if ms else [])
    p = str(cfg.get("provider") or "auto").lower()
    if p != "auto":
        return [p]
    order = ["pollinations"]
    # 注意：cogview-3-flash（只画半身）不进默认链路，要用得显式 provider="zhipu"
    if ms:
        order.insert(0, "modelscope")   # 默认免费额度先用；ark_first=true 时下面会把方舟提到最前
    if ark and cfg.get("ark_first"):
        order.insert(0, "ark")          # 明确要先用套餐额度时，方舟排最前
    elif ark and not ms:
        order.insert(0, "ark")          # 没有魔搭 key 时，方舟至少能兜底
    # 兜底顺序：魔搭慢/挂了别干等，花 6 分钱让 CogView-4 顶上；免费池垫最后
    if has_zp and "zhipu4" not in order:
        idx = order.index("pollinations") if "pollinations" in order else len(order)
        order.insert(idx, "zhipu4")
    # 中转站默认不参与：它的图后端 502/524，排进去只会让每张图白等两分钟
    rl = cfg.get("relay") or {}
    if rl.get("enabled") and str(rl.get("api_key") or "").strip():
        order.append("relay")
    return order


def _run_one(provider: str, prompt: str, cfg: dict) -> bytes:
    if provider == "modelscope":
        return _gen_modelscope(prompt, cfg)
    if provider == "ark":
        return _gen_ark(prompt, cfg)
    if provider == "relay":
        return _gen_relay(prompt, cfg)
    if provider == "zhipu4":
        # 水印只占右下角，裁整条底边会把脚/高跟切掉。比例交给配置，
        # 控制台关掉「AI生成」水印后设 image.zhipu.crop=0 就完全不裁
        ratio = float((cfg.get("zhipu") or {}).get("crop", 0.05))
        return _crop_watermark(_gen_zhipu(prompt, cfg, model="cogview-4"), cfg, ratio)
    if provider == "zhipu":
        ratio = float((cfg.get("zhipu") or {}).get("crop", 0.05))
        return _crop_watermark(_gen_zhipu(prompt, cfg), cfg, ratio)
    # 免费池不认中文，先翻英文
    return _crop_watermark(_gen_pollinations(_translate(prompt), cfg), cfg)


def generate(prompt: str, cfg: dict = None, fast: bool = False, only: str = ""):
    """按顺序试通道，返回 (图片字节, 实际用的通道)。

    only 指定了就只走它；另外两个特殊值：
    - free：魔搭 -> pollinations，绝不碰付费通道
    - paid：方舟 -> 智谱 CogView-4，方舟画不出来才落智谱
    """
    cfg = cfg or _image_cfg()
    errs = []
    if only == "free":
        seq = ["modelscope", "pollinations"]
    elif only == "paid":
        seq = ["ark", "zhipu4"]
    elif only == "modelscope":
        # 选了「免费」就别偷偷花钱：魔搭挂了还有免费池兜底
        seq = ["modelscope", "pollinations"]
    elif only:
        seq = [only]
    else:
        seq = _providers(cfg, fast=fast)
    for provider in seq:
        if provider == "ark" and not _ark_allowed(prompt, cfg):
            log.info("提示词命中二次元 IP，跳过方舟以免版权拦截: %s", prompt[:40])
            continue
        try:
            data = _run_one(provider, prompt, cfg)
            if _looks_blank(data):
                raise RuntimeError("返回空白图")
            imgquota.charge(provider)      # 记一笔额度；记账失败绝不影响出图
            return data, provider
        except Exception as exc:
            log.warning("通道 %s 失败: %s", provider, exc)
            errs.append(f"{provider}:{exc}")
    raise RuntimeError("；".join(errs) or "没有可用通道")


def _ext(data: bytes) -> str:
    return ".png" if data[:8].startswith(b"\x89PNG") else ".jpg"


def _start_refine(message_id: str, ask: str, level: str, desc: str, ref: bytes, t0: float, chat_id: str = "") -> None:
    """后台按参考图精修：图生图最贴官方立绘，但排队久，所以草稿先发、精修后补。

    独立线程跑，绝不阻塞对话；失败就只吞掉，草稿版已经给用户了。
    """

    def _work():
        path = None
        try:
            cfg = _image_cfg()
            data = _gen_ms_edit(_ref_edit_prompt(ask, level, desc), ref, cfg)
            imgquota.charge("modelscope")
            from app import charts

            fd, path = tempfile.mkstemp(suffix=_ext(data), prefix="feiyu_ref_")
            os.close(fd)
            with open(path, "wb") as f:
                f.write(data)
            key = charts._upload(path)
            used = round(time.time() - t0, 1)
            if key and charts._reply_image(message_id, key):
                note = f"🖌 精修版（按立绘图生图）· 从开口到现在共 {used}s"
            else:
                note = "🖌 精修版没传上去，草稿版先用着"
            if chat_id:
                try:
                    from app import convs

                    ok = convs.send_text(chat_id, note)
                    if not ok:                      # 偶发失败，隔一秒再试一次
                        time.sleep(1)
                        ok = convs.send_text(chat_id, note)
                    log.info("精修提示已发 chat=%s ok=%s", chat_id, ok)
                    if not ok:
                        log.warning("精修提示两次都没发出去 chat=%s", chat_id)
                except Exception as exc:
                    log.info("精修提示没发出去: %s", exc)
        except Exception as exc:
            log.warning("精修失败（草稿已发，不影响）: %s", exc)
        finally:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    try:
        threading.Thread(target=_work, daemon=True).start()
    except Exception as exc:
        log.warning("精修线程起不来: %s", exc)


_STRICT_HINT = re.compile(r"严格照|完全照|照立绘|一模一样|按原图|照原图|别改|不要改|保持原样")
_USER_HINT = re.compile(r"换成|改成|穿上|换一身|改造|变成")

# 「参考图 vs 用户提示词」的权重档位。默认 balance：参考图只管"这是谁"，
# 用户写到的服装/鞋/场景优先。档位措辞照 Qwen 官方 prompt 规范
# （github.com/QwenLM/Qwen-Image · src/examples/tools/prompt_utils_2512.py）
# 与 ai-boost/awesome-image-video-prompts 的编辑模板：先声明哪些不变，再说改什么。
_KEEP = "发型发色、瞳色、脸型、标志配饰"


def ref_level(text: str, cfg: dict = None) -> str:
    """判断这张图该「多听参考图」。strong 最像立绘，user 最听用户的话。"""
    t = text or ""
    if _STRICT_HINT.search(t):
        return "strong"
    if _USER_HINT.search(t):
        return "user"
    w = 0.5
    try:
        w = float(((cfg or {}).get("ref") or {}).get("weight", 0.5))
    except Exception:
        w = 0.5
    return "strong" if w < 0.34 else ("user" if w > 0.66 else "balance")


def _id_facts(desc: str) -> str:
    """从参考图描述里抠出身份特征（发、瞳、耳、脸、饰），把服装类排除掉。"""
    if not desc:
        return ""
    parts = [q.strip() for q in re.split(r"[。；;]", desc) if q.strip()]
    keep = [q for q in parts
            if re.search(r"发|瞳|眼|脸|耳|尾|饰|角|肤", q) and not re.search(r"衣|裙|靴|鞋|袜|服", q)]
    return "；".join(keep)[:180]


def _item_facts(item: str, ref: bytes) -> str:
    """把"服装/场景/道具"的参考图读成一句客观描述，好拼进文生图提示词。"""
    try:
        from . import vision

        q = f"用不超过40字客观描述图中「{item}」的颜色、材质、款式或环境特征，只输出描述。"
        out = vision._ask(ref, q)
        if isinstance(out, (tuple, list)):
            out = out[0] if out else ""
        return str(out or "").strip()[:80]
    except Exception as exc:
        log.info("要素描述失败(%s): %s", item, exc)
        return ""


def _zp_iterate(ask: str, ref: bytes, desc: str, cfg: dict, level: str = "balance") -> bytes:
    """智谱没有图生图，那就用视觉模型当裁判做闭环：生成 → 对比参考图挑错 → 改提示词重生成。

    智谱的模型改不了像素，但它（和我们的视觉档案）能看出"哪不像"，
    把这个差异写成新提示词再画一次，比一次成型的相似度高。
    只跑两轮，第二轮不见好就用第一轮，避免烧钱。
    """
    from . import vision

    prompt = _ref_prompt(ask, desc, level)
    best, best_score, best_prompt = None, -1.0, prompt
    for i in range(2):
        try:
            data, prov = generate(prompt, cfg, fast=True)
        except Exception as exc:
            log.warning("智谱闭环第 %d 轮出图失败: %s", i + 1, exc)
            break
        if _looks_blank(data):
            log.warning("智谱闭环第 %d 轮是空白图", i + 1)
            continue
        score = 0.0
        try:
            txt = vision._ask_two(
                ref, data,
                "左图是角色官方立绘，右图是生成结果。只输出一个 0~10 的数字，表示右图人物与左图是同一角色、外观一致的程度。",
            )
            score = float(re.search(r"\d+(\.\d+)?", txt).group(0))
        except Exception as exc:
            log.info("打分失败: %s", exc)
        log.info("智谱闭环第 %d 轮得分 %.1f", i + 1, score)
        if score > best_score:
            best, best_score, best_prompt = data, score, prompt
        if score >= 8.0:
            break
        try:
            diff = vision._ask_two(
                ref, data,
                "左图是参考立绘，右图是生成结果。逐项对比发色发型、瞳色眼型、脸型、服装配色与款式、标志配饰，"
                "只列出右图与左图不一致的地方，每行一条、不超过 20 字，最后一行写「其余一致」。",
            ).strip()
        except Exception:
            diff = ""
        if not diff:
            break
        prompt = best_prompt + "。必须修正这些不像的地方：" + diff.replace("\n", "；")[:220]
    if best is None:
        raise RuntimeError("智谱闭环两张都没画出来")
    log.info("智谱闭环最终得分 %.1f", best_score)
    return best


_CARD_CACHE = {}
_OUTFIT_HINT = re.compile(
    r"换装|换衣服|换一身|换套|换上|换成.{0,8}(?:衣|裙|服|装|鞋)|穿(?!着)|泳装|比基尼|内衣|婚纱|西装|黑皮衣|白开衫|"
    r"校服|外套|裙子|礼服|运动服|睡衣|洛丽塔|古装|汉服|和服|女仆|JK|jk|高跟鞋|运动鞋|黑裙|白裙|红裙|靴"
)
_OUTFIT_KEEP = re.compile(r"不要换装|不换装|别换装|保留.{0,6}(?:服装|衣服|原样)|保持.{0,6}(?:服装|衣服|原样)|按官方|照官方|服装照原|原样保留")


def _wants_outfit_change(text: str) -> bool:
    t = str(text or "")
    if not t:
        return False
    if _OUTFIT_KEEP.search(t):
        return False
    return bool(_OUTFIT_HINT.search(t))


def _ref_card_data(ref: bytes) -> dict:
    """把官方立绘读成结构化角色卡：身份特征 + 官方服装（服装可按需不带）。"""
    key = _ref_hash(ref)
    if key in _CARD_CACHE:
        return _CARD_CACHE[key]
    try:
        from . import vision

        q = ("看这张角色立绘，只输出一行 JSON，不要解释。字段："
             '{"hair":"发型发色","eyes":"瞳色眼型","ears":"兽耳或角，没有写无",'
             '"headwear":"头冠/帽子/发饰","accessories":"耳饰/颈饰/纹样等标志配饰",'
             '"outfit":"官方立绘的服装款式、主配色和标志性裙装/鞋，准确描述原样",'
             '"tail":"尾巴，没有写无","other":"其他不可变特征"}。'
             "只写角色长相、配饰和官方服装，不要写背景、姿势、画风。")
        out = vision._ask(ref, q)
        if isinstance(out, (tuple, list)):
            out = out[0] if out else ""
        txt = str(out or "").strip()
        import json as _json
        import re as _re
        m = _re.search(r"\{.*\}", txt, _re.S)
        if not m:
            return {}
        obj = _json.loads(m.group(0))
        parts = []
        for k in ("hair", "eyes", "ears", "headwear", "accessories", "tail", "other"):
            v = str(obj.get(k) or "").strip()
            if v and v not in ("无", "没有", "none", "None"):
                parts.append(v)
        core = "；".join(parts)[:220]
        outfit = str(obj.get("outfit") or "").strip()
        if outfit in ("无", "没有", "none", "None"):
            outfit = ""
        data = {"core": core, "outfit": outfit[:160]}
        if core or outfit:
            _CARD_CACHE[key] = data
        return data
    except Exception as exc:
        log.info("角色卡提取失败: %s", exc)
        return {}


def _ref_card_desc(ref: bytes) -> str:
    """把结构化角色卡压成一句外观描述，供 _ref_prompt 兜底；结果复用 _CARD_CACHE。"""
    d = _ref_card_data(ref)
    if not d:
        return ""
    return "；".join(x for x in (d.get("core") or "", d.get("outfit") or "") if x)[:400]


def _ref_card(ref: bytes, include_outfit: bool = True) -> str:
    """角色卡；用户没要求换装时把官方服装也带上，否则只留长相/配饰。

    以前角色卡一律排除服装，用户只写“画奥黛塔跳舞”时模型会自己造一条裙子，
    官方蓝白芭蕾舞裙没了，看着就不像本人。
    """
    d = _ref_card_data(ref)
    core = str(d.get("core") or "")
    outfit = str(d.get("outfit") or "")
    if include_outfit and outfit:
        return (core + "；" + outfit).strip("；")[:340]
    return core


def _ref_prompt(prompt: str, desc: str, level: str = "balance") -> str:
    """文生图用的合并提示词。

    实测教训：只写"身份沿用参考图"这种抽象话，用户一句"黑皮衣霓虹街"会把发色瞳色一起带走。
    所以把参考图里的身份特征抠成具体词（粉发、紫瞳、狐耳）写在最前面，模型才守得住。
    """
    ref = f"参考图外观：{desc}。" if desc else ""
    facts = _id_facts(desc)
    id_line = f"（{facts}）" if facts else ""
    if level == "strong":
        return (f"人物外观、服装、配色、姿势全部照参考图，只按用户要求改极少数地方。"
                f"用户要求：{prompt}。{ref}")
    if level == "user":
        return (f"画参考图里的同一个角色，只保留辨识特征{id_line}；"
                f"服装、鞋、姿势、场景全部按用户要求重画，参考图的衣服不要照抄。用户要求：{prompt}。{ref}")
    return (f"画参考图里的同一个角色，身份特征严格照参考图{id_line}，不得改动。"
            f"只改用户写到的服装、鞋、姿势、场景：{prompt}。"
            "注意：衣服、鞋、背景可以换，但发型发色、瞳色、脸型、兽耳、标志配饰必须与参考图一致。" + ref)


_ASK_PREFIX = re.compile(r"^(帮我|请|麻烦|来|给我|再)?\s*(画|生成|出|做|来)(一张|一幅|一个|张|个)?\s*")


def _edit_core(prompt: str) -> str:
    """把「画八重神子，黑色皮衣，霓虹街道」剥成「八重神子，黑色皮衣，霓虹街道」。"""
    return _ASK_PREFIX.sub("", (prompt or "").strip()).strip("，,。 ")


def _trim_border(data: bytes) -> bytes:
    """切掉生成图四周的黑边/白边。参考图是方图时，编辑模型会补出黑边画布。"""
    try:
        import io as _io

        from PIL import Image, ImageStat

        im = Image.open(_io.BytesIO(data)).convert("RGB")
        w, h = im.size
        g = im.convert("L")

        def blank_row(y):
            row = g.crop((0, y, w, y + 1))
            return float(ImageStat.Stat(row).mean[0]) < 12 or float(ImageStat.Stat(row).mean[0]) > 243

        def blank_col(x):
            col = g.crop((x, 0, x + 1, h))
            return float(ImageStat.Stat(col).mean[0]) < 12 or float(ImageStat.Stat(col).mean[0]) > 243

        top = 0
        while top < h // 3 and blank_row(top):
            top += 1
        bot = h - 1
        while bot > h * 2 // 3 and blank_row(bot):
            bot -= 1
        left = 0
        while left < w // 3 and blank_col(left):
            left += 1
        right = w - 1
        while right > w * 2 // 3 and blank_col(right):
            right -= 1
        if (top, left, bot, right) == (0, 0, h - 1, w - 1):
            return data
        box = im.crop((left, top, right + 1, bot + 1))
        out = _io.BytesIO()
        box.save(out, "PNG")
        log.info("已切黑边 %dx%d → %dx%d", w, h, *box.size)
        return out.getvalue()
    except Exception:
        return data


def _edit_instruction(prompt: str, level: str = "balance", desc: str = "") -> str:
    """把用户口语改写成图生图指令，句式照抄 Qwen-Image-Edit 官方示例。

    实测两条教训：
    1. 「把人物改成：角色名，黑皮衣，黑高跟，霓虹街道」一把梭会返回空白图；
       「把背景换成霓虹街道夜景，人物保持不变」才干净。所以只写一到两处改动。
    2. 不告诉它"现状"，它会写反方向（把黑皮衣换成白开衫）。所以把参考图现状一起喂进去。
    另外必带"不要出现文字、水印、logo"：萌娘百科的立绘自带站名水印，模型会照抄。
    """
    core = _edit_core(prompt)
    keep = "脸型、发型发色、瞳色、标志配饰"
    if level == "strong":
        return f"保持图中人物的外观、服装和姿势不变，只改这一处：{core}。不要出现文字、水印、logo。"
    if level == "user":
        return (f"把图中人物的服装和鞋换成：{core}，人物换成站姿。保持{keep}不变，"
                "不要出现文字、水印、logo。")
    try:
        llm = config.llm()
        api = str(llm.get("api_key") or "")
        base = str(llm.get("base_url") or "").rstrip("/")
        if api and base:
            sys_p = ("把用户的一句话改写成图像编辑指令（中文祈使句，30~70 字）。"
                     "已知参考图现在长什么样、用户要的是新画面，写清「从现状换成目标」。规则："
                     "①用「把……换成……」句式，最多两处改动（服装、鞋、背景里挑最主要的）；"
                     "②如果用户要换背景，写「背景换成……，自然光线、有前后层次」；"
                     "最后加「人物保持不变、姿势和镜头可以换，构图别和参考图一模一样」"
                     "和「不要出现文字、水印、logo」；"
                     "③不要出现角色名字，不要解释，只输出指令。")
            user_p = f"参考图现状：{(desc or '角色官方立绘')[:200]}\n用户想要：{core}"
            r = requests.post(
                base + "/chat/completions",
                headers={"Authorization": "Bearer " + api, "Content-Type": "application/json"},
                json={
                    "model": llm.get("model") or "deepseek-chat",
                    "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}],
                    "max_tokens": 160,
                    "temperature": 0.2,
                },
                timeout=20,
            )
            if r.status_code == 200:
                out = (r.json()["choices"][0]["message"].get("content") or "").strip().strip('"“”')
                if 8 < len(out) < 200:
                    log.info("编辑指令已改写: %s", out[:70])
                    return out
    except Exception as exc:
        log.info("编辑指令改写失败，用朴素句: %s", exc)
    return (f"把图中的{core}换成用户要求的样子，人物保持不变；"
            "姿势和镜头可以换，不要出现文字、水印、logo。")


def _ref_edit_prompt(prompt: str, level: str = "balance", desc: str = "") -> str:
    return _edit_instruction(prompt, level, desc)


_REF_WANT = re.compile(
    r"高相似|精修|更像|像一点|要像|按立绘|照立绘|立绘感|官方感|原设|立绘|参考图|参考立绘|按这张|照这张|同款|角色卡"
)
_EVENT_SCENE = re.compile(
    r"被困|围困|垓下|四面楚歌|乌江|自刎|霸王别姬|战役|战场|打仗|战争|厮杀|交战|突围|兵败|带兵|出征|攻城|守城|夜袭|军营|千军万马"
)


def _is_event_scene(raw: str) -> bool:
    """历史事件/战场场景不要当角色去搜官方立绘。

    实测「项羽被困垓下」被拆成角色「项羽」→ 搜网图 → 视觉识别 3 次（两次超时）→
    角色卡强制“全身英雄构图”，91 秒画出来还是骑马摆拍，完全没体现“被困”。
    这类有明确事件/战场语义的描述直接文生图；用户显式要立绘/参考图/高相似时仍走参考图。
    """
    t = str(raw or "")
    if not t or _REF_WANT.search(t):
        return False
    return bool(_EVENT_SCENE.search(t))


def _collect_refs(raw: str, ref_bytes: bytes, cfg: dict, pick=None, describe=None, ref_mode: str = ""):
    """收集本次出图要用的参考图：用户图 > 联网立绘 > 没有。

    返回 (refs, desc, note)。三层各自独立 try，任何一层失败只影响自己：
    以前这段嵌在 `elif subj or items:` 里，terms() 一失败整段参考图逻辑被跳过，
    用户明明发了图也走文生图，看着就像"总拿上一张图当参考"。
    pick/describe 可注入，方便离线单测（不联网、不调视觉模型）。
    """
    if not (cfg.get("ref") or {}).get("enabled", True):
        return [], "", ""
    refs = []
    if ref_bytes:
        refs = [{"bytes": ref_bytes, "src": "user"}]
        log.info("用用户发来的图当参考（%d 字节）", len(ref_bytes))
    else:
        try:
            from . import refs as _lib
            for _nm in _lib.names_in(raw):
                refs.append({"bytes": _lib.get(_nm), "src": "lib:" + _nm})
                log.info("参考图库命中 %s", _nm)
        except Exception as _exc:
            log.info("参考图库没命中: %s", _exc)
        try:
            if pick is None:
                from . import refimg as _ri

                if ref_mode == "none" or (ref_mode != "web" and _is_event_scene(raw)):
                    if ref_mode == "none":
                        log.info("Agent 判定不需要角色参考图，直接按描述画: %s", raw[:50])
                    else:
                        log.info("历史/事件场景不搜角色参考图，直接按描述画: %s", raw[:50])
                else:
                    subj, items = _ri.terms(raw)
                    # 纯风景/场景别挂人物参考图：之前画黄山云海，拿萌娘图当底图，
                    # 结果给画面里加了个人、还把衣服换成浅灰长衫。
                    _char = re.search(
                        r"人物|女孩|男孩|少女|少年|角色|立绘|头像|人像|肖像|cos|穿搭|服装|衣服|同款|参考|像这|这只|我的照片|我|穿|泳装|比基尼|巫女",
                        raw,
                        re.I,
                    )
                    _scene = re.search(
                        r"风景|山水|云海|森林|草原|城市|建筑|房间|场景|壁纸|背景|静物|花|树|山|海|水",
                        raw,
                    )
                    if subj and (ref_mode == "web" or _char or is_high_sim(raw) or not _scene):
                        # 多取两张：萌娘主图有时是半身/裁掉耳朵，单张会漏狐耳、尾巴、头冠。
                        # 角色卡阶段再把多张图的特征并起来，比赌一张图稳。
                        refs = _ri.pick_full(subj, 2)
            else:
                refs = pick(raw) or []
        except Exception as exc:
            log.warning("参考图搜索失败（不影响继续画）: %s", exc)
    if not refs:
        return [], "", ""
    desc = ""
    rk = str(refs[0].get("url") or "")
    if rk and rk in _REF_DESC_BY_URL:
        desc = _REF_DESC_BY_URL[rk]
        log.info("参考图描述复用缓存：%s", rk[:64])
    else:
        try:
            if describe is not None:
                desc = describe(refs[0]["bytes"]) or ""
            else:
                # Agent 明确需要角色参考图时，直接做结构化角色卡，并复用给后面的 _ref_card，
                # 避免同一张参考图先自由描述、再 JSON 角色卡各调一次视觉模型（实测多花 12~17 秒）。
                if ref_mode == "web":
                    try:
                        desc = _ref_card_desc(refs[0]["bytes"])
                    except Exception:
                        desc = ""
                if not desc:
                    desc = _ref_describe(refs[0]["bytes"]) or ""
        except Exception as exc:
            log.warning("参考图读不出描述: %s", exc)
        if desc and rk:
            _REF_DESC_BY_URL[rk] = desc
    note = f"参考图：{refs[0].get('src') or 'web'}"
    return refs, desc, note


def _is_edit_intent(raw: str, ref_bytes: bytes = None) -> bool:
    """是不是"改这张图"，而不是"画一张这个角色"。

    以前只要有参考图就拿去图生图，结果"画八重神子穿泳装"变成给参考图换衣服。
    只有用户发了图，或明确说"把这张/换成/改成/换装/换背景"才走编辑。
    """
    if ref_bytes:
        return True
    t = str(raw or "")
    return bool(
        re.search(
            r"把(?:这张|这|那张|原)?图|这张图|这张照片|照片里|换成|改成|换装|换衣服|换背景|背景换|给她换|给他换|修图|改图|重画这张|基于这张",
            t,
        )
    )


_HIGH_SIM = re.compile(r"高相似|精修|更像|像一点|要像|按立绘|照立绘|立绘感|官方感|原设")


def is_high_sim(text: str) -> bool:
    """用户明确要「高相似/按立绘」时才走双图参考，默认仍走角色卡。"""
    return bool(_HIGH_SIM.search(str(text or "")))


def _apply_orientation(prompt: str, cfg: dict) -> dict:
    """「竖幅/横幅」落到各家的 size 参数上，别只写在提示词里。"""
    import copy as _copy
    import re as _re

    t = str(prompt or "")
    portrait = _re.search(r"竖(?:幅|版|图|屏|构图)|9\s*[:：]\s*16|3\s*[:：]\s*4|手机壁纸|全身(?:照|像|立绘)?|站姿全身", t)
    landscape = _re.search(r"横(?:幅|版|图|屏|构图)|16\s*[:：]\s*9|宽屏|电脑壁纸", t)
    if not (portrait or landscape):
        return cfg
    cfg = _copy.deepcopy(cfg)
    if portrait:
        sizes = {"modelscope": "928x1664", "ark": "1024x1536", "zhipu": "768x1344"}
    else:
        sizes = {"modelscope": "1664x928", "ark": "1536x1024", "zhipu": "1344x768"}
    for k, v in sizes.items():
        sub = cfg.setdefault(k, {})
        if isinstance(sub, dict):
            sub["size"] = v
    return cfg


def draw(message_id: str, prompt: str, chat_id: str = "", fast: bool = False, force: bool = False, ref_bytes: bytes = None, only: str = "", route: str = "", ref_mode: str = "") -> str:
    """画一张并发回飞书。返回给用户的一句反馈：成功时是耗时+通道，失败时是原因。

    force=True（点了「换通道重画」）：不读会话里的默认通道，否则用户点了 CogView-4
    会被 store 里的「魔搭优先」又改回去，看起来像按钮坏了。
    route=free/paid 来自「要不要用免费」的确认卡；only 用于显式点名通道。
    """
    cfg = _image_cfg()
    try:
        cfg = _apply_orientation(prompt, cfg)
    except Exception:
        pass
    if cfg.get("enabled") is False:
        return "文生图现在关着（config.json 的 image.enabled）。"
    gap = float(cfg.get("min_interval") or 0)
    provider = ""
    # 确认卡的选择优先；没确认过才看会话默认通道和句子里点名的通道
    if route == "free":
        fast = False
        only = "free"
    elif route == "paid":
        fast = True
        only = "paid"
    elif not only:
        try:
            pref = (store.get(chat_id).get("draw") or "") if (chat_id and not force) else ""
        except Exception:
            pref = ""
        if pref == "zhipu4":
            fast = True
            only = "zhipu4"
        elif pref == "modelscope":
            fast = False
            only = "modelscope"
        if not only and re.search(r"用\s*(智谱|清言|cogview)|智谱画|清言画", prompt, re.I):
            only = "zhipu4"
            fast = True
    t0 = time.time()
    raw = prompt                       # 用户原话：找参考图、拆要素都用它，别用扩写后的长文
    # 会话级画风预设（/画风 厚涂）：只改笔触质感和配色，不许动人物的脸/发型/瞳色
    sty = ""
    try:
        from . import styles as _styles

        _picked = (store.get(chat_id).get("style") or "") if chat_id else ""
        sty = _styles.prompt_of(_picked) if _picked else ""
    except Exception as exc:
        log.info("画风读取失败，按无画风画: %s", exc)
    # 图生图路线只用「原话 + 参考图描述」，扩写那一遍是纯浪费（一次 LLM 调用 + 十几秒）；
    # 只有真走到文生图兜底时才需要扩写，所以这里按路线跳过。
    if not ((cfg.get("ref") or {}).get("slow", True) and (cfg.get("ref") or {}).get("enabled", True)):
        try:
            prompt = _enhance(prompt, cfg)
        except Exception as exc:
            log.info("补设定失败，直接画: %s", exc)
    spec = None                        # 出图参数结构化：主体/画风/参考图/约束，别再字符串乱加
    try:
        from . import spec as _spec

        spec = _spec.build(raw, style=sty)
        ask = spec.text2img()          # 原文 + 画风 + 禁止项，顺序固定
    except Exception as exc:
        log.warning("结构化提示词没建成，退回拼接: %s", exc)
        ask = prompt + (("，画风：" + sty) if sty else "")
    level = ref_level(raw, cfg)
    with _SEM:
        _INFLIGHT[0] += 1
        try:
            rest = gap - (time.time() - _LAST_TS[0])
            if rest > 0:
                time.sleep(min(rest, gap))
            t0 = time.time()
            data, provider = None, ""
            # 参考图只在这里收（用户图 > 联网立绘 > 没有），生成分支不再各自判断
            refs, desc, ref_note = _collect_refs(raw, ref_bytes, cfg, ref_mode=ref_mode)
            if refs and not desc:
                log.warning("参考图已有但描述为空（视觉失败且无缓存），先不瞎画: %s", raw[:60])
                return "参考图这次没识别成功，怕画出来不像，先不瞎画；稍等一会儿再让我画一次，或把角色立绘发我。"
            _want_edit = _is_edit_intent(raw, ref_bytes)
            _high_sim = is_high_sim(raw)
            if refs and desc:
                prompt = _ref_prompt(ask, desc, level)
                log.info("参考图(%s)已转文字 %d 字", refs[0].get("src"), len(desc))
                if not _want_edit:
                    log.info("新图模式：参考图只取身份描述，不拿底图换衣服")
            if refs:
                # 想"像"只有一条路：拿参考图当底图去编辑。文字描述再准也重建不出同一张脸。
                if _want_edit and desc and only in ("", "paid") and (cfg.get("ref") or {}).get("slow", True):
                    try:
                        _instr = _ref_edit_prompt(raw, level, desc)
                        try:
                            if spec is not None:
                                spec.ref_desc = desc
                                _instr = spec.edit(_instr)
                        except Exception as exc:
                            log.warning("编辑指令结构化失败，用原句: %s", exc)
                        data, provider = _gen_edit(_instr, refs[0]["bytes"], cfg)
                        imgquota.charge({"siliconflow": "siliconflow", "arkedit": "arkedit"}.get(provider, "modelscope"))
                        ref_note += "（图生图·" + ("免费" if provider == "msedit" else "付费") + "）"
                    except Exception as exc:
                        log.warning("图生图没走通，回落文生图: %s", exc)

                # 新图模式：用户说「高相似/按立绘」时先走双图参考（场景+角色立绘），
                # 这是实测最像的路线；代价是衣服会跟参考图走。失败或没点名时回落角色卡。
                elif (not _want_edit) and desc and only in ("", "modelscope", "free", "paid", "zhipu4") and (cfg.get("ref") or {}).get("slow", True):
                    if _high_sim and only in ("", "modelscope", "free"):
                        try:
                            from . import refimg as _ri

                            _subj, _items = _ri.terms(raw)
                            _bits = [x for x in _items if x not in ("全身照", "半身照", "竖幅", "横幅", "高相似", "精修")]
                            scene_prompt = "一位成年女性" + (("，" + "，".join(_bits)) if _bits else "") + "，站姿，全身可见，动漫插画"
                            scene, _sp = generate(scene_prompt, cfg, fast=True, only="modelscope")
                            if _looks_blank(scene):
                                raise RuntimeError("场景底图是空白图")
                            _instr = (
                                "图1是场景、姿势和构图，图2是角色官方立绘。"
                                "把图1中的人物替换为图2的角色，严格保持图1的姿势、镜头、构图和场景；"
                                "角色的脸型、发型发色、瞳色、兽耳/兽尾、头冠、耳饰和服装都以图2为准。"
                            )
                            data = _gen_ms_edit(_instr, [scene, refs[0]["bytes"]], cfg)
                            provider = "msedit"
                            imgquota.charge("modelscope")
                            ref_note += "（高相似·双图参考，衣服以立绘为准）"
                            log.info("高相似出图：场景=%s 参考=%s", _sp, refs[0].get("src"))
                        except Exception as exc:
                            log.warning("高相似没走通，回落角色卡: %s", exc)
                            data = None
                    if data is None:
                        try:
                            _cards = []
                            _keep_outfit = not _wants_outfit_change(raw)
                            for _r in refs[:3]:
                                _c = _ref_card(_r["bytes"], include_outfit=_keep_outfit)
                                if _c and _c not in _cards:
                                    _cards.append(_c)
                            card = "；".join(_cards) or (desc if _keep_outfit else _id_facts(desc))
                            if not _keep_outfit:
                                _facts = _id_facts(desc)
                                if _facts and _facts not in card:
                                    card = (card + "；" + _facts).strip("；")
                            core = _edit_core(raw)
                            style_line = ("，画风：" + sty) if sty else "，动漫插画"
                            outfit_line = (
                                "服装、鞋也按官方立绘原样保留，不要自行改造型。"
                                if _keep_outfit
                                else "服装、鞋、姿势、场景以用户要求为准，不要照抄参考图的服装。"
                            )
                            card_prompt = (
                                "角色身份（必须全部保留，不得省略）：" + card + "。"
                                "角色所有标志性特征（兽耳、兽尾、头冠、耳饰、瞳色、发型、服装配色）一个都不能少。"
                                "用户要求：" + core + "。"
                                + outfit_line
                                + "构图：全身，从头顶到双脚完整入画，远景全景，不要半身特写，不要裁掉腿和脚。" + style_line
                            )
                            data, provider = generate(card_prompt, cfg, fast=True, only=only)
                            ref_note += "（角色卡·文生图）"
                            log.info("角色卡出图：%s", card[:80])
                        except Exception as exc:
                            log.warning("角色卡出图没走通，回落通用文生图: %s", exc)

            if _want_edit and data is None and only in ("", "zhipu4") and desc and refs:
                try:
                    data = _zp_iterate(raw, refs[0]["bytes"], desc, cfg, level)
                    provider = "zhipu4"
                    log.info("智谱闭环出图（2 轮内择优）")
                except Exception as exc:
                    log.warning("智谱闭环没走通，退回单张: %s", exc)
            if data is None:
                try:
                    data, provider = generate(prompt, cfg, fast=True, only=only)
                except Exception as exc:
                    msg = str(exc)
                    if "contentFilter" in msg or "1301" in msg:
                        # 参考图描述叠加后可能触发审核：退化成「身份事实 + 用户原话」再试一次
                        log.warning("被内容安全拦截，退化提示词重试")
                        safe = _ref_prompt(ask, _id_facts(desc), level) if desc else ask
                        try:
                            data, provider = generate(safe, cfg, fast=True, only=only)
                        except Exception as exc2:
                            log.warning("退化重试也失败: %s", exc2)
                            return f"图没画出来（{round(time.time() - t0, 1)}s）：触发了平台内容审核，换个说法再试。"
                    else:
                        log.warning("生图失败 prompt=%r: %s", prompt[:60], exc)
                        return f"图没画出来（{round(time.time() - t0, 1)}s）：{exc}。换个短一点的描述再试。"
                finally:
                    _LAST_TS[0] = time.time()
        finally:
            _INFLIGHT[0] -= 1
    used = round(time.time() - t0, 1)
    tag = f"🎨 {_LABEL.get(provider, provider)} · 用时 {used}s"
    if ref_note:
        tag += " · " + ref_note
    return _deliver_image(message_id, data, chat_id, tag, prompt, provider)


def _deliver_image(message_id: str, data: bytes, chat_id: str, tag: str, prompt: str, provider: str = "") -> str:
    """上传到飞书并发出去，再补一张"换通道重画"的小卡。draw 只负责画，这里只管送达。"""
    from app import charts

    path = None
    try:
        fd, path = tempfile.mkstemp(suffix=_ext(data), prefix="feiyu_img_")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(data)
        key = charts._upload(path)
        if not key:
            return f"{tag}（图片上传飞书失败，请看日志）"
        if charts._reply_image(message_id, key):
            log.info("文生图已发送 %s bytes=%d", tag, len(data))
            # 免费档出图后跟一张「一键换快档重画」的小卡；快档就别再问了
            if provider in ("modelscope", "pollinations", "zhipu") and chat_id:
                try:
                    from . import card as _card, convs as _convs

                    _convs.send_card(chat_id, _card.build_redraw_card(prompt, message_id))
                except Exception as exc:
                    log.info("重画卡没发出去（不影响出图）: %s", exc)
            return tag
        return f"{tag}（图片发送失败，请看日志）"
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def try_handle(data, text_override=None, ref_mode: str = "") -> bool:
    """消息分流：是画图请求就处理掉并返回 True，其余返回 False 交回原流程。

    text_override: 分流 Agent 归一化后的描述（只在原句没命中时用于重试）。
    ref_mode: 分流 Agent 的语义判断（"web" 强制找角色参考图 / "none" 不找参考图 / "" 走原规则）。
    """
    try:
        if (_image_cfg().get("enabled") is False):
            return False
        msg = data.event.message
        if getattr(msg, "message_type", "") not in ("text", "post"):
            return False
        import bot

        text = bot.clean_text(msg.content, msg.chat_type, msg.message_type)
        if text_override is not None and str(text_override).strip():
            text = str(text_override).strip()
        mid = getattr(msg, "message_id", "") or ""
        cid = getattr(msg, "chat_id", "") or ""
        # 上一张「画…」还在等免费/付费确认：这条如果是回答，就直接开画。
        # 不是回答就作废，避免十分钟后一句「免费」突然画出一张旧图。
        # 但如果用户又发了一条新的「画…」，以新请求为准，不能拿「免费」去画旧 prompt。
        if _pending_get(cid):
            _rt = _requested_route(text)
            _t2 = _strip_route_prefix(text) if _rt else text
            _is_new_draw = bool(parse(_t2)) or want_image(_t2)
            if not _is_new_draw:
                _choice = _confirm_choice(text)
                if _choice:
                    _ack = start_confirmed_draw(cid, _choice)
                    try:
                        bot.reply_text(mid, _ack)
                    except Exception:
                        pass
                    return True
            _pending_pop(cid)
        # 确认卡已经点了开始画，用户又补一句“用智谱清言模型吧”这类纯通道指令：
        # 不再起第二个任务（之前会重复画两张，第二张视觉失败还退化成瞎画）。
        if _pure_route_choice(text):
            _it = _recent_started(cid, 240)
            if _it:
                _used = {"free": "免费魔搭", "paid": "方舟/智谱", "zhipu": "智谱 CogView-4"}.get(str(_it.get("choice") or ""), "当前通道")
                try:
                    bot.reply_text(mid, f"这张已经在画了（{_used}），不用重复发～画好直接发你")
                except Exception:
                    pass
                log.info("忽略重复通道指令（已有出图任务）：%s", text[:40])
                return True
        # 菜单点了「高相似出图」/「默认出图」：下一条消息直接写描述也能画，带不带“画一张”都行。
        _menu_mode = ""
        try:
            _oid = getattr(getattr(getattr(data.event, "sender", None), "sender_id", None), "open_id", "") or ""
            from . import menu as _menu

            _menu_mode = _menu.pop_pending(_oid) or ""
        except Exception as exc:
            log.info("菜单待用模式读取失败: %s", exc)
        if _menu_mode:
            _body = text
            if _menu_mode == "high":
                if _body.startswith("高相似"):
                    _body = _body[len("高相似"):].lstrip(" 　:：,，")
            if _body and _confirm_choice(_body) == "cancel":
                try:
                    bot.reply_text(mid, "好，这次先不画。")
                except Exception:
                    pass
                return True
            _can_prompt = (
                bool(_body)
                and not _body.startswith("/")
                and "?" not in _body
                and "？" not in _body
                and len(_body) <= 100
                and not _ASK.match(_body)
                and not _QUESTION.search(_body)
                and not _NON_IMAGE.search(_body)
                and not _NEGATED_DRAW.match(_body)
                and not _MENU_CHAT_ONLY.match(_body)
                and not _followup_prompt(cid, _body)
            )
            if _can_prompt and not parse(_body) and not want_image(_body):
                _body = "画一张 " + _body
                log.info("菜单出图待用：自动补画图指令 -> %s", _body[:60])
            if _menu_mode == "high" and not is_high_sim(_body):
                _body = "高相似 " + _body
            text = _body
        # 用户直接点名免费/方舟/智谱：不弹确认，按他说的走
        route = _requested_route(text)
        # 「高相似 画一张…」这种前缀会挡住 parse（parse 要求句首是画/生成），
        # 先把模式词摘出来，parse 完再补回去，draw 才能识别。
        _mode = ""
        for _kw in ("高相似", "精修", "按立绘", "照立绘", "立绘感", "官方感"):
            if text.startswith(_kw):
                _mode = "高相似"
                text = text[len(_kw):].lstrip(" 　:：,，")
                break
        # 「用免费画一只猫」先把通道词摘掉，parse 才认得出「画一只猫」
        if route:
            text = _strip_route_prefix(text)
        fast = is_fast(text)
        if fast:
            text = strip_fast(text)     # 「快点画只猫」→「画只猫」，催单词别混进画面
        prompt = parse(text)
        if not prompt:
            prompt = _followup_prompt(cid, text)
            if prompt:
                log.info("画图追问续上下文：%s -> %s", (text or "")[:40], prompt[:60])
        if not prompt:
            # 有画图口气但缺描述：当场给引导，别让语言模型上来解释「我不能画图」
            if want_image(text):
                try:
                    bot.reply_text(mid, "画什么？补一句描述就行，比如：画一只橘猫趴在窗台，暖光")
                except Exception:
                    pass
                return True
            return False
        if route:
            prompt = _strip_route_words(prompt)
        if _mode:
            prompt = prompt + " 高相似"
        try:
            state.remember_creation(cid, "image", prompt=prompt, fast=bool(fast), mode=_mode)
        except Exception:
            pass
        bot.lark.logger.info("识别到画图请求(fast=%s, mode=%s, route=%s): %s", fast, _mode, route, prompt[:60])
        # 图 + 一句话（"按这张画…"）：图就是参考图，不能忽略用户发的东西
        ref_bytes = None
        try:
            if getattr(msg, "message_type", "") == "post":
                from app import vision as _v

                keys, _ = _v._post_parts(msg.content)
                if keys:
                    ref_bytes = _v._download(mid, keys[0])
                    log.info("画图带上用户图作参考（%s 字节）", len(ref_bytes or b""))
        except Exception as exc:
            log.info("取用户参考图失败: %s", exc)

        # 改图/换装不弹免费确认，仍按原来的图生图链路走，避免把参考图丢掉
        edit_intent = bool(ref_bytes and _is_edit_intent(text, ref_bytes))
        if not route and not edit_intent:
            _pending_put(cid, prompt, mid, ref_bytes, high=bool(_mode), ref_mode=ref_mode)
            sent = False
            try:
                from . import card as _card, convs as _convs

                sent = _convs.send_card(cid, _card.build_draw_choice_card(prompt, mid, high=bool(_mode)))
            except Exception as exc:
                log.warning("免费/付费确认卡没发出去: %s", exc)
            if not sent:
                try:
                    bot.reply_text(
                        mid,
                        "🎨 这张要免费画吗？\n"
                        "回「免费」= 魔搭（0 元，约 60~80 秒）；"
                        "回「不用免费」= 方舟（约 10~20 秒，失败自动落智谱 CogView-4）。",
                    )
                except Exception:
                    pass
            try:
                from . import convlog as _convlog

                _convlog.note_turn(cid, text, f"已发画图确认卡，画面：{prompt}（等用户选择免费/付费）")
            except Exception:
                pass
            return True

        # 关键：别同步等。魔搭一张要 60~100 秒，回调线程堵着不说话，用户看到的
        # 就是"机器人卡死了"。先给一句回执，出图再发。
        busy = _INFLIGHT[0] >= _MAX_CONCURRENT
        draw_route = ""
        draw_only = ""
        if route == "free":
            fast = False
            draw_route = "free"
            hint = "🎨 上一张还在画，这张排队，画好直接发你" if busy else "🐢 走免费魔搭，约 60~80 秒，画好直接发你"
        elif route == "paid":
            fast = True
            draw_route = "paid"
            if ref_mode == "web":
                hint = "🎨 上一张还在画，这张排队" if busy else "⚡ 走方舟 Seedream，先找角色参考图再画，约 30~60 秒；画不出来自动落智谱 CogView-4"
            else:
                hint = "🎨 上一张还在画，这张排队" if busy else "⚡ 走方舟 Seedream，约 10~20 秒；画不出来自动落智谱 CogView-4"
        elif route == "zhipu":
            fast = True
            draw_only = "zhipu4"
            hint = "🎨 上一张还在画，这张排队" if busy else "⚡ 走智谱 CogView-4，约 10 秒"
        elif fast:
            hint = "🎨 上一张还在画，这张排队" if busy else "⚡ 走方舟 Seedream，约 10~20 秒"
        else:
            hint = "🎨 上一张还在画，这张排队，画好直接发你" if busy \
                else "🎨 开始画了，方舟约 10~20 秒；慢的话自动切免费通道"
        try:
            bot.reply_text(mid, hint)
        except Exception:
            pass
        _mark_started(cid, mid, choice=(route or ("paid" if fast else "")), prompt=prompt)
        try:
            from . import convlog as _convlog

            _convlog.note_turn(cid, text, f"开始画图：{prompt}")
        except Exception:
            pass

        def _bg():
            try:
                note = draw(mid, prompt, cid, fast=fast, ref_bytes=ref_bytes, route=draw_route, only=draw_only, ref_mode=ref_mode)
                if note:
                    bot.reply_text(mid, note)
                try:
                    from . import convlog as _convlog

                    _convlog.note_assistant(cid, note or "画图完成")
                except Exception:
                    pass
            except Exception as exc:
                log.warning("画图后台异常: %s", exc)
                try:
                    bot.reply_text(mid, f"画图出错了：{exc}")
                except Exception:
                    pass
                try:
                    from . import convlog as _convlog

                    _convlog.note_assistant(cid, f"画图出错：{exc}")
                except Exception:
                    pass
            finally:
                _clear_started(cid, mid)

        threading.Thread(target=_bg, daemon=True).start()
        return True
    except Exception as exc:
        log.warning("画图分流异常（交回原流程）: %s", exc)
        return False
