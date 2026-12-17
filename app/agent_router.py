# -*- coding: utf-8 -*-
"""轻量前置分流 Agent：判断用户是在聊天，还是让机器人做任务。

设计原则（和主链路配合）：
- 只做“分流判断”，不替用户回答问题、不直接执行任何副作用操作。
- 明确指令、斜杠命令、菜单待用状态、免费/付费确认等确定性路径仍走原代码快路径，0 延迟。
- 其余拿不准的自然语言交给本模块：返回 chat / task + task_type + 归一化 query。
- 模型超时、异常、低置信度一律返回 None，由原规则兜底；任何情况下不阻断正常回复。
- 只使用现有 config.json 里的文本通道（默认 deepseek），不新增付费项目、不碰 Agent Plan。
"""
from __future__ import annotations

import json
import logging
import re
import time

import requests

from . import config, state

log = logging.getLogger("feiyu.agent")

_TIMEOUT = (1.0, 1.8)
_MAX_TOKENS = 200
_MIN_CHAT_CONF = 0.55
_MIN_TASK_CONF = 0.65

_SYSTEM = (
    "你是肥鱼机器人的前置分流 Agent，只做意图判断和信息抽取，不回答问题。\n"
    "判断用户这句话是想「chat」（正常聊天/问知识/问建议/问功能/问概念/情绪表达），"
    "还是「task」（明确让机器人执行一个具体任务）。\n"
    "task 时 task_type 只能是：\n"
    "- resource: 找电影/剧/动漫/软件/电子书/游戏等观看或下载资源\n"
    "- image: 生成图片/画图/改图/换背景/风格\n"
    "- video: 生成视频/做视频/把图做成视频\n"
    "- office: 做或修改 PPT / Word / Excel / 表格 / 文档，导出文件\n"
    "- other: 其他明确操作任务（如联网查实时信息、记东西、设置）\n"
    "规则：\n"
    "1. 只是提到“PPT/表格/资源/画图”等词，但没有让机器人去做，而是问怎么做、问区别、问原理、要建议 → chat。"
    "带“别/不要/不用/不需要/不是让你”的否定句，以及“能不能帮我画/找/做…”的礼貌请求，按真实意图判断："
    "否定后接“只是问问/原理/区别” → chat；礼貌请求且对象具体 → task，"
    "并把 query 归一化成直接指令（例如“能不能帮我画只猫”→ image/query=“画一只猫”）。\n"
    "2. 明确让机器人“帮我做/找/画/生成/改/整理/加一页/再加一列”且对象具体 → task。\n"
    "3. 结合给出的最近任务上下文判断“再加一页/再加一列/改成…”这类省略句；确实在改最近作品才是 task，否则 chat。\n"
    "4. 拿不准、信息不足或只是闲聊 → chat，并把 confidence 调低，宁可判 chat 不要乱执行任务。\n"
    "5. query 写归一化后的执行请求：resource 只保留作品/软件名+必要限定（如最新），不要带客套和附加问题；"
    "image/video 保留画面描述、修改要求和用户明确指定的通道（免费/方舟/智谱/高相似），office 在能判断输出类型时补上 PPT/Word/Excel/表格，不确定就别硬编。\n"
    "6. task_type=image 时，还要判断画面语义并额外输出 subject_type 和 need_web_ref：\n"
    "- subject_type 只能是 fictional_character（动漫/游戏/影视虚构角色）、real_person（真实历史人物/名人）、"
    "historical_event（历史事件/典故/战役/被围困等）、scene（风景/场景/氛围）、animal（泛化动物）、object（物品）、other。\n"
    "- need_web_ref：只有必须参考官方立绘/外观才画得像的虚构角色（如八重神子、奥黛塔、初音未来、具体动漫/游戏角色）才 true；"
    "历史事件、战场故事、风景场景、真实人物、泛化动物/物品（如“项羽被困垓下”“雪地堑壕”“一只猫”）都 false。"
    "用户明确说“高相似/按立绘/参考图/同款/角色卡”时 true。\n"
    "- 不要把历史事件的主角抽成角色名：例如“你知道项羽被困垓下的故事吗？生成一张这个图片”应 task/image，"
    "query 保留“画项羽被困垓下”的画面事件，subject_type=historical_event，need_web_ref=false。\n"
    "- 用户原话里的“用免费/走方舟/用智谱/高相似”等通道或模式词要原样保留在 query 开头，不要改写成“用免费通道画…”这种额外措辞。\n"
    "- 非 image 任务时 subject_type 留空、need_web_ref=false。\n"
    "7. 如果用户在同一句话里还明确问了另一个知识/判断问题（不是“能不能/可以帮我画…吗”这种请求句式，也不是“你会画…吗”这种能力确认），"
    "把 answer_first 设为 true，并把那个问题单独写进 answer_query（只保留问题本身，去掉画图/做文件等干活要求；只抽取问题，不要回答）。"
    "例如：“你知道项羽被困垓下的故事吗？生成一张这个图片”→ answer_first=true，answer_query=“项羽被困垓下的故事是什么？”；"
    "“项羽和刘邦谁厉害？画一下他们决斗”→ true，answer_query=“项羽和刘邦谁厉害？”；"
    "“先讲讲鸿门宴的故事，再画一张这个场景”→ true，answer_query=“讲讲鸿门宴的故事”；"
    "“画项羽和刘邦决斗”“帮我画一幅霸王别姬”“你会画奥黛塔吗？画一张”→ false，answer_query 留空。"
    "没有这种独立问题就 false、answer_query 留空。\n"
    "只输出一行 JSON，不要解释、不要 markdown：\n"
    '{"intent":"chat|task","task_type":"resource|image|video|office|other|","query":"","confidence":0.0,"subject_type":"","need_web_ref":false,"answer_first":false,"answer_query":""}'
)

_OBVIOUS_CHAT = re.compile(
    r"^(?:你好|您好|在吗|嗨|hi|hello|ok|OK|行|可以|没问题|谢谢(?:你)?|好的|好|好嘞|嗯+|哦+|哈哈+|早安|早上好|晚安|晚上好|"
    r"收到|明白|知道了|我有点累|累死了|无聊|辛苦了|牛逼|厉害)[\s。！!？?~～…]*$",
    re.I,
)
_CHAT_START = re.compile(
    r"^(?:请问|为什么|为啥|怎么|如何|什么是|啥是|介绍一下|讲讲|说说|解释一下|你觉得|你认为|"
    r"我该不该|要不要|能不能推荐|推荐一下)"
)
# “请问你知道项羽被困垓下吗？生成一张这个图片”“为什么项羽会输？顺便画一张战场图”
# 句首虽然是问句，但后半句明确带了干活指令；不能因为 _CHAT_START 就提前跳过 Agent。
_TASK_TAIL_CLAUSE = re.compile(
    r"(?:帮我|帮忙|给我|请|麻烦|再|顺便|然后|接着|并且|同时|另外|最后|之后)?\s*"
    r"(?:(?:画|绘制|生成|做|制作|整理|导出|转成|找|搜)\s*"
    r"(?:一下|个|张|幅|份|一个|一张|一幅|一份|一段)?[^？?。.!！；;\n]{0,40}?"
    r"(?:图|图片|照片|插画|海报|视频|ppt|word|excel|表格|文档|资源|电影|剧|动漫|软件)"
    r"|(?:画|绘制|生成|做)\s*(?:一张|一幅|一份|一个))",
    re.I,
)


def _has_task_tail(text: str) -> bool:
    """句首是知识问句时，检查后续分句/顺便句里有没有明确的执行请求。"""
    parts = re.split(r"[？?。.!！；;\n]+", text, maxsplit=1)
    tail = parts[1] if len(parts) > 1 else ""
    m = re.search(
        r"(?:[，,]\s*|^)(?:再|顺便|然后|接着|并且|同时|另外|最后|之后|帮我|给我|请帮我|麻烦)"
        r"[^。！？?!\n]*$",
        text,
    )
    if m:
        tail = (tail + " " + m.group(0)).strip()
    return bool(tail and _TASK_TAIL_CLAUSE.search(tail))
# 否定句、纯咨询/问原理的句子：即使字面上触发旧规则（如“画图”），也先交给 Agent 判意图，
# 避免“别给我画图，我想问问 AI 绘画原理”被旧 imagegen.want_image 误接成“画什么？”。
_NEEDS_AGENT = re.compile(
    r"^(?:那|嗯|哦|啊)?[，,、\s]*(?:我)?(?:不是|不想要|不需要|不想|不用|不要|别|没让你|谁让你|"
    r"只是问|只是想问|只是想了解|想问|问问|想知道|问一下|请问)"
    r"|(?:原理(?!图)|区别|是什么意思|什么意思|怎么收费|收不收费|怎么用|怎么弄|教程)"
)


def _ctx_text(chat_id: str) -> str:
    """给分流模型的最近上下文摘要；只带类型和短文本，不泄露配置或密钥。"""
    bits = []
    try:
        item = state.creation_get(chat_id or "")
        if item:
            t = item.get("type") or "file"
            if t == "image":
                bits.append("最近创作：图片，描述=" + str(item.get("prompt") or "")[:90])
            elif t == "video":
                bits.append("最近创作：视频，描述=" + str(item.get("prompt") or "")[:90])
            elif t == "office":
                kind = item.get("kind") or "file"
                topic = str(item.get("topic") or item.get("req") or "")[:70]
                bits.append(f"最近创作：办公文件({kind})，主题={topic}")
            else:
                bits.append("最近创作：" + str(t)[:90])
        rs = state.RESOURCE_STATE.get(chat_id or "") if chat_id else None
        if rs and rs.get("q") and time.time() - float(rs.get("ts") or 0) <= state.CREATION_TTL:
            bits.append("最近资源：" + str(rs.get("q") or "")[:60])
        # 被压缩的较早对话摘要：帮分流理解“刚才那个/它呢”指向旧话题的情况
        try:
            _sum = state.summary_get(chat_id or "") if chat_id else ""
            if _sum:
                bits.append("较早对话摘要：" + _sum[:180])
        except Exception:
            pass
        # 最近对话轨迹（包含聊天、资源、画图、办公任务写回的摘要），帮分流理解“刚才那个/它呢”
        try:
            import bot as _bot

            with _bot.HISTORY_LOCK:
                _hist = list(_bot.HISTORY.get(chat_id or "") or [])[-4:]
            for _m in _hist:
                _role = "用户" if _m.get("role") == "user" else "助手"
                _c = " ".join(str(_m.get("content") or "").split())[:90]
                if _c:
                    bits.append(f"最近对话-{_role}：{_c}")
        except Exception:
            pass
    except Exception:
        pass
    return "；".join(bits)


def should_route(chat_id: str, text: str, open_id: str = "") -> bool:
    """是否需要交给分流 Agent。确定性快路径和明显闲聊直接返回 False，不增加延迟。"""
    t = str(text or "").strip()
    if not t or len(t) > 200 or t.startswith("/"):
        return False
    if _OBVIOUS_CHAT.fullmatch(t):
        return False
    _chat_head = bool(_CHAT_START.match(t))
    _compound_tail = _chat_head and _has_task_tail(t)
    if _chat_head and not _compound_tail:
        return False
    try:
        from . import imagegen, menu, tasks, video

        if chat_id and (tasks._pending_get(chat_id) or imagegen._pending_get(chat_id)):
            return False
        if chat_id and getattr(video, "_PENDING", {}).get(chat_id):
            return False
        if open_id:
            try:
                if menu.peek_pending(open_id):
                    return False
            except Exception:
                pass
        if _compound_tail:
            return True
        if _NEEDS_AGENT.search(t):
            return True
        # 自然语言画图请求也交给 Agent 判断「角色 / 历史事件 / 场景 / 是否需要参考图」；
        # 斜杠指令、菜单待用、免费/付费确认已在上面跳过，仍是 0 延迟快路径。
        if imagegen.parse(t):
            return True
        if imagegen.want_image(t):
            return False
        # 裸片名/裸作品名（如「沙丘」「Photoshop」）沿用资源模糊搜索快路径：
        # Agent 容易按“信息不足→chat”把这类词吞掉，回归实测「沙丘」曾被判 chat 0.55。
        if tasks._looks_like_bare_title(t):
            return False
        # 现有规则已经明确认出来的任务：继续走原来的快路径，不额外等模型。
        if video.parse(t):
            return False
        if tasks._META_ASK.search(t):
            return False
        k = tasks._kind(t)
        if k and (tasks._CREATE_VERB.search(t) or tasks._EXPORT.search(t)):
            return False
        if tasks._EXPORT.search(t):
            return False
        if tasks._RESOURCE.match(t) or tasks._SUFFIX_MEDIA.match(t):
            return False
        if tasks._looks_like_resource_ask(t):
            return False
        if k and chat_id and tasks._looks_like_doc_followup(t, k):
            return False
        # 已有最近创作上下文时的确定性追改（改图/改视频/加一页/再加一列）也走快路径，
        # 不额外等分流模型；Agent 只处理这些规则接不住的自然说法。
        try:
            _cst = state.creation_get(chat_id) if chat_id else None
            if _cst:
                _ct = _cst.get("type")
                if _ct == "office" and tasks._looks_like_doc_followup(t, _cst.get("kind") or ""):
                    return False
                if _ct == "image" and imagegen._followup_prompt(chat_id, t):
                    return False
                if _ct == "video" and video._followup_prompt(chat_id, t):
                    return False
        except Exception:
            pass
    except Exception as exc:
        log.warning("分流前置检查失败，交回原规则: %s", exc)
        return False
    return True


def _profile():
    """读取分流模型配置（默认 deepseek），兼容 profile 列表和 config.llm() 两种结构。"""
    try:
        cfg = config.load()
        over = cfg.get("agent_router") or {}
        want = str(over.get("profile") or "deepseek")
        profs = config.profiles()
        p = next((x for x in profs if x.get("id") == want), None)
        if not p:
            p = next((x for x in profs if x.get("id") == "deepseek"), None)
        if p:
            key = (p.get("api_keys") or [p.get("api_key")])
            key = next((k for k in key if k), "")
            if key and p.get("base_url") and p.get("model"):
                return {
                    "base_url": str(p.get("base_url")).rstrip("/"),
                    "key": key,
                    "model": p.get("model"),
                    "temperature": 0,
                }
    except Exception as exc:
        log.warning("读取分流模型档案失败: %s", exc)
    try:
        llm = config.llm()
        key = (llm.get("api_keys") or [llm.get("api_key")])
        key = next((k for k in key if k), "")
        if key and llm.get("base_url") and llm.get("model"):
            return {
                "base_url": str(llm.get("base_url")).rstrip("/"),
                "key": key,
                "model": llm.get("model"),
                "temperature": 0,
            }
    except Exception:
        pass
    return None


_TASK_TYPES = ("resource", "image", "video", "office", "other")
_SUBJECT_TYPES = ("fictional_character", "real_person", "historical_event", "scene", "animal", "object", "other", "")


def _as_bool(value):
    """容错解析模型输出的布尔字段；无法判断返回 None。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "是"):
            return True
        if low in ("false", "0", "no", "否"):
            return False
    return None


def _validate_spec(raw: str, text: str):
    """结构化输出校验（参考 Pydantic AI output validator / OpenAI Guardrails）：
    不可信模型输出必须过 schema 和字段一致性检查，不合法就不执行、交回旧链路。"""
    try:
        s = raw[raw.find("{"): raw.rfind("}") + 1]
        obj = json.loads(s)
    except Exception:
        return None, "不是合法 JSON"
    if not isinstance(obj, dict):
        return None, "不是 JSON 对象"
    intent = str(obj.get("intent") or "").strip().lower()
    if intent not in ("chat", "task"):
        return None, "intent 非法"
    task_type = str(obj.get("task_type") or "").strip().lower()
    if intent == "chat":
        task_type = ""
    elif task_type not in _TASK_TYPES:
        return None, "task_type 非法"
    query = str(obj.get("query") or "").strip()[:200]
    if intent == "task" and task_type in ("resource", "image", "video", "office") and not query:
        return None, "task 缺少 query"
    if intent == "task" and not query:
        query = str(text or "").strip()[:200]
    try:
        conf = float(obj.get("confidence") or 0)
        if conf != conf:  # NaN
            conf = 0.0
    except Exception:
        conf = 0.0
    conf = max(0.0, min(1.0, conf))
    subject_type = str(obj.get("subject_type") or "").strip().lower()
    if subject_type not in _SUBJECT_TYPES:
        subject_type = ""
    need_web_ref = _as_bool(obj.get("need_web_ref"))
    if not isinstance(need_web_ref, bool):
        need_web_ref = None
    answer_first = _as_bool(obj.get("answer_first"))
    answer_query = str(obj.get("answer_query") or "").strip()[:200]
    if intent != "task" or answer_first is not True or not answer_query:
        answer_first = False
        answer_query = ""
    out = {
        "intent": intent,
        "task_type": task_type,
        "query": query,
        "confidence": conf,
        "answer_first": bool(answer_first),
        "answer_query": answer_query,
    }
    if task_type == "image":
        out["subject_type"] = subject_type
        out["need_web_ref"] = need_web_ref
    return out, ""


def classify(chat_id: str, text: str) -> dict | None:
    """调用轻量模型判断分流；输出经 schema 校验，失败带错误重试一次；仍失败返回 None 走原规则兜底。"""
    t = str(text or "").strip()
    if not t:
        return None
    prof = _profile()
    if not prof:
        log.warning("分流 Agent 没有可用文本通道")
        return None
    ctx = _ctx_text(chat_id or "")
    user = (f"最近上下文：{ctx}\n" if ctx else "") + f"用户消息：{t}"
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user},
    ]
    total_ms = 0.0
    spec = None
    last_err = ""
    for attempt in range(2):
        payload = {
            "model": prof["model"],
            "messages": messages,
            "temperature": prof.get("temperature", 0),
            "max_tokens": _MAX_TOKENS,
        }
        t0 = time.time()
        try:
            resp = requests.post(
                prof["base_url"] + "/chat/completions",
                headers={
                    "Authorization": "Bearer " + prof["key"],
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=_TIMEOUT,
            )
            total_ms += (time.time() - t0) * 1000
            if resp.status_code != 200:
                log.warning("分流 Agent HTTP %s (%.0fms)", resp.status_code, total_ms)
                return None
            raw = resp.json()["choices"][0]["message"]["content"] or ""
        except Exception as exc:
            total_ms += (time.time() - t0) * 1000
            log.warning("分流 Agent 调用失败（%.0fms）: %s", total_ms, type(exc).__name__)
            return None
        spec, last_err = _validate_spec(raw, t)
        if spec:
            break
        log.info("分流 Agent 输出不合法（%s，第 %d 次）: %r", last_err, attempt + 1, raw[:80])
        if attempt == 0 and total_ms < 1800:
            messages = messages + [
                {"role": "assistant", "content": raw[:300]},
                {"role": "user", "content": f"上次输出不符合约定：{last_err}。请只输出一行合法 JSON，字段严格按约定的 schema。"},
            ]
            continue
        break
    if not spec:
        log.info("分流 Agent 放弃本次分流（%s），交回原链路", last_err or "无有效输出")
        return None
    out = dict(spec)
    out["ms"] = round(total_ms)
    log.info(
        "分流 Agent: %s%s conf=%.2f %.0fms%s%s text=%s",
        out["intent"],
        ("/" + out["task_type"]) if out["task_type"] else "",
        out["confidence"],
        total_ms,
        (
            " subject=%s ref=%s" % (out.get("subject_type") or "-", out.get("need_web_ref"))
            if out.get("task_type") == "image"
            else ""
        ),
        (
            " answer_first=1 q=%s" % out.get("answer_query", "")[:30]
            if out.get("answer_first")
            else ""
        ),
        t[:40],
    )
    return out

def route(chat_id: str, text: str, open_id: str = "") -> dict | None:
    """一体化入口：判断是否需要分流、需要则调用模型；低置信度视作无结论。"""
    if not should_route(chat_id, text, open_id):
        return None
    out = classify(chat_id, text)
    if not out:
        return None
    if out["intent"] == "chat" and out["confidence"] < _MIN_CHAT_CONF:
        log.info("分流 Agent 低置信度 chat，交回原链路: %.2f", out["confidence"])
        return None
    if out["intent"] == "task" and out["confidence"] < _MIN_TASK_CONF:
        log.info("分流 Agent 低置信度 task，交回原链路: %.2f", out["confidence"])
        return None
    return out
