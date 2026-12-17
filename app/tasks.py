# -*- coding: utf-8 -*-
"""任务闸门：先认「要做一份文件」，别把办公任务当聊天回答。

以前 main.py 只认「导出Word」「做成PPT」这类短句，稍微长一点就落到语言模型，
用户看到的是模型在讲解 PPT 怎么做，而不是文件。这里把「做一份关于 X 的 PPT /
Word / 表格」接住：先让模型生成结构化内容，再直接走 office/tables 出文件；
如果是「把上一条做成 PPT」则只导出，不再生成新内容。
"""
from __future__ import annotations

import logging
import re
import threading
import time

from . import convlog as _convlog

log = logging.getLogger("feiyu.tasks")


def _note_turn(chat_id: str, user_text: str, assistant_text: str = "") -> None:
    """把任务请求和结果写进统一对话轨迹；失败不影响任务。"""
    try:
        from . import convlog as _convlog

        _convlog.note_turn(chat_id, user_text, assistant_text)
    except Exception:
        pass

_PENDING_TOPIC = {}
_TOPIC_TTL = 600
_CANCEL = re.compile(r"^(?:取消|不用了|不做了|算了|先不做|先不弄|算了不用)$")
_CHITCHAT = re.compile(r"^(?:谢谢|好的|好|收到|嗯|嗯嗯|可以|行|ok|OK|不用|算了|你好|在吗|嗨|hi|Hi)$")

_ASK = re.compile(r"(怎么|如何|为什么|为啥|吗|呢|可不可以|能不能|教程|区别|什么是|介绍下|讲讲|说说)")
# 只有「PPT 怎么做 / 表格有什么区别 / 什么是 PPT」这种在问文件本身，
# 才让给聊天模型；「做一份关于如何提高免疫力的 PPT」里的“如何”是主题，不能误伤。
_META_ASK = re.compile(
    r"(?:ppt|pptx|幻灯片|演示文稿|word|docx|文档|公文|excel|xlsx|csv|表格)"
    r"\s*(?:到底|应该|要)?\s*"
    r"(?:怎么做|怎么弄|怎么用|如何做|如何弄|如何用|怎样做|怎样用|是什么|有什么区别|教程|能不能做|可不可以做)"
    r"|^(?:怎么做|如何做|怎么弄|如何弄|怎么用|如何用|怎样做|怎样用|什么是|介绍一下|讲讲|说说)\s*.{0,20}?"
    r"(?:ppt|pptx|幻灯片|演示文稿|word|docx|文档|公文|excel|xlsx|csv|表格)",
    re.I,
)
_PPT = re.compile(r"(ppt|pptx|幻灯片|演示文稿)", re.I)
_WORD = re.compile(r"(word|docx|文档|公文)", re.I)
_TABLE = re.compile(
    r"(excel|xlsx|csv|表格|"
    r"(?:考勤|课程|值班|排班|预算|统计|明细|报价|收支|记账|员工|数据|对比|清单|计划|销售|库存|"
    r"人员|工资|薪资|成绩|日程|进度|费用|报销|台账|通讯录|名单|报表|工时|排期|签到|价格|时间)表)",
    re.I,
)
_CREATE_VERB = re.compile(r"(做|制作|生成|写|整理|搞|来|弄|列出|列(?=(?:一)?[个张份]\S{0,10}表|表格))")
_EXPORT = re.compile(
    r"(?:把|将)\s*(?:刚才|上面|上一条|前面|之前|这段|这个回答|这个内容|这份|这个)"
    r".{0,30}?(?:做成|整理成|转成|导出|存成|变成|生成|做个?|弄成?)"
    r"|(?:根据|按照?|照着|用|拿)\s*(?:刚才|刚刚|上面|上一条|前面|之前|刚刚聊的|刚才聊的|上面说的|前面说的)"
    r".{0,24}?(?:做成|整理成|转成|导出|存成|变成|生成|做|弄)"
    r"|^(?:刚才|刚刚|上面|上一条|前面).{0,20}?(?:做成|整理成|转成|导出|存成|变成|生成|做)"
    r"|^(?:导出|导成|转成|存成|整理成|做成|变成)\s*.{0,20}?(?:ppt|word|excel|表格|文档)",
    re.I,
)
_MEASURE = re.compile(r"^(?:一份|一个|一张|一份|一篇|个|份|篇|张)?\s*")
_ARTIFACT_END = re.compile(
    r"\s*(?:的)?\s*(?:PPT|pptx|幻灯片|演示文稿|Word|docx|文档|公文|Excel|xlsx|csv|表格)\s*$",
    re.I,
)
_ARTIFACT_HEAD = re.compile(
    r"^\s*(?:PPT|pptx|幻灯片|演示文稿|Word|docx|文档|公文|Excel|xlsx|csv|表格)\s*[：:，,、]?\s*",
    re.I,
)
_RESOURCE = re.compile(
    r"^(?:(?:那|嗯|麻烦你?|请你?|你可以|能不能|能否|可不可以|能|可以|你|再)\s*)*"
    r"(?:帮我|给我|帮忙|麻烦)?\s*(?:我)?\s*"
    r"(?P<verb>搜索|查找|寻找|想在线看|想观看|想看看|想看|观看|想找|下载|在线看|在哪看|哪里看|找|搜|查|来)\s*"
    r"(?P<measure>一下|一部|一个|一本|一张|一份|个|部|本|张|份)?\s*"
    r"(?P<q>.{1,50})$",
    re.I,
)
# 尾部的客气请求：“，你可以帮我搜索资源吗？”“，有资源吗？”先剥掉，别把整句当片名。
_RESOURCE_TAIL = re.compile(
    r"(?:[，,；;]\s*|\s+(?=你|您|可以|能|帮|给|麻烦|请))"
    r"(?:你|您|那)?\s*(?:可以|能不能|能否|可不可以|能|麻烦你?|请你?)?\s*"
    r"(?:(?:帮我|帮忙|给我)\s*)?"
    r"(?:搜索|搜一?下|搜搜|查找|找一?下|找找|找|查|下载|打开)\s*"
    r"(?:一下)?\s*[^，,。！!？?]{0,16}?"
    r"(?:资源站?(?:的)?(?:检索|搜索)?(?:功能)?|资源(?:检索|搜索)?|资源|片源)"
    r"[^，,。！!？?]{0,6}[？?。!！]*$"
    r"|[，,；;]\s*(?:有|有没有)\s*(?:资源|片源|下载|在线观看)?\s*(?:吗|呢)?[？?。!！]*$"
    r"|[，,；;]\s*(?:在?哪[里儿]?看|能看吗|能看|可以看吗)\s*[？?。!！]*$",
    re.I,
)
_MEDIA_HINT = re.compile(r"(电影|影视|电视剧|剧集|剧|动漫|动画|软件|游戏|电子书|书|资源|片|综艺|纪录片)", re.I)
# 「沙丘在哪看」「沙丘有吗」「沙丘电影在线观看」这种片名在前的问法
_SUFFIX_MEDIA = re.compile(
    r"^(?P<q>.{2,40}?)\s*(?:在?哪[里儿]?可以看|在?哪[里儿]?能看|在?哪[里儿]?看|在线观看|在线看|怎么看|免费观看|"
    r"有资源吗|有资源|有没有资源|有片源吗|有片源|资源有吗|片源有吗|"
    r"有吗|有没有|有木有|下载地址|下载链接|迅雷下载|bt下载|下载|资源)\s*(?:[啊呀呢吧])?\s*[?？!！。]?$",
    re.I,
)
_PERSONAL = re.compile(
    r"(我的|笔记|文件|资料|照片|聊天|记录(?!片)|作业|论文|简历|表格|文档|图片|视频|音频|录音|地址|电话|密码|账号)",
    re.I,
)
_OUTLINE_HEAD = re.compile(r"(?:大纲|目录|结构|框架|章节)[：:]\s*(.+)", re.S | re.I)
_OUTLINE_MARK = re.compile(r"^\s*(?:\d+[.、)]|[一二三四五六七八九十]+、|[-*•])\s*")


def _kind(text: str) -> str:
    t = str(text or "")
    if _PPT.search(t):
        return "ppt"
    if _WORD.search(t):
        return "word"
    if _TABLE.search(t):
        return "table"
    return ""


def _label(kind: str) -> str:
    return {"ppt": "PPT", "word": "Word", "table": "表格"}.get(kind, "文件")


def _outline(text: str):
    """从「大纲：1. 背景 2. 功能 3. 下一步」里抽出章节名。"""
    m = _OUTLINE_HEAD.search(str(text or ""))
    if not m:
        return []
    seg = m.group(1).strip()
    # 同一行里的「1. 背景 2. 功能」先拆开
    seg = re.sub(r"\s+(?=(?:\d+[.、)]|[一二三四五六七八九十]+、|[-*•]))", "\n", seg)
    parts = []
    for raw in re.split(r"[\n；;]+", seg):
        item = _OUTLINE_MARK.sub("", raw).strip(" ：:，,。；;")
        if item and len(item) <= 40 and item not in parts:
            parts.append(item)
    return parts[:8]


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_COL_REQ = re.compile(r"(?:列名|字段|栏位|表头|列|包括|包含|要有|需要)\s*(?:是|为|有)?\s*[:：]\s*(.+)")
_SECTION_REQ = re.compile(r"(?:分|分成|分为|共|写)\s*([0-9一二三四五六七八九十两]{1,2})\s*(?:个)?\s*(?:章|章节|部分|节)")
_PAGE_REQ = re.compile(r"([0-9一二三四五六七八九十两]{1,2})\s*(?:页|张)\s*(?:左右|上下|以内|内)?")
_THEME_AFTER = re.compile(r"^(?:主题|题目|内容|标题)\s*(?:是|为|[:：])\s*([^，,。；;\n]+)(.*)$")
_PUNCT_STRIP = " ：:，,。；;!！?？\n\t"


def _cn_int(s: str) -> int:
    s = str(s or "").strip()
    if s.isdigit():
        return int(s)
    if s in _CN_DIGITS:
        return _CN_DIGITS[s]
    if s.startswith("十") and len(s) == 2:
        return 10 + _CN_DIGITS.get(s[1], 0)
    if s.endswith("十") and len(s) == 2:
        return _CN_DIGITS.get(s[0], 0) * 10
    if len(s) == 3 and s[1] == "十":
        return _CN_DIGITS.get(s[0], 0) * 10 + _CN_DIGITS.get(s[2], 0)
    return 0


def _clean_topic_fragment(s: str) -> str:
    t = str(s or "").strip(_PUNCT_STRIP)
    t = re.sub(r"^(?:关于|有关|主题是|主题为|内容是|内容为|介绍一下|介绍)\s*", "", t)
    t = re.sub(r"的\s*$", "", t)
    t = re.sub(r"[吗呢吧啊呀]\s*$", "", t)
    return t.strip(_PUNCT_STRIP)


def _doc_request(text: str, kind: str = ""):
    """从办公请求里拆出 (主题, 附加要求)，保留页数/章节/列名等真正有用的约束。"""
    t = str(text or "").strip()
    kind = kind or _kind(t)
    core = _OUTLINE_HEAD.sub("", t).strip()
    pat = {"ppt": _PPT, "word": _WORD, "table": _TABLE}.get(kind)
    m = pat.search(core) if pat else None
    if not m:
        # 兜底：没有找到文件词就沿用老逻辑
        old = _ARTIFACT_END.sub("", core).strip(_PUNCT_STRIP)
        old = re.sub(r"^(?:请问|问一下|麻烦你|麻烦|帮我|给我|帮忙|请)\s*", "", old)
        old = _CREATE_VERB.sub("", old, count=1)
        old = _MEASURE.sub("", old).strip()
        return _clean_topic_fragment(old), ""

    before, after, token = core[:m.start()], core[m.end():], m.group(0)
    b = before.strip(_PUNCT_STRIP)
    for _ in range(3):
        nb = re.sub(r"^(?:请问|问一下|麻烦你|麻烦|你帮我|能不能|可不可以|行不行|好不好|帮我|帮忙|给我|替我|请|我想|想要|我要|能否|可以|你)\s*", "", b).strip()
        if nb == b:
            break
        b = nb
    b = re.sub(r"^(?:做|制作|生成|写|整理|搞|来|弄|列)\s*(?:一下|一份|一个|一张|一篇|份|个|张|篇)?\s*", "", b).strip()
    b = re.sub(r"^(?:一份|一个|一张|一篇|份|个|张|篇)\s*", "", b).strip()
    b = _clean_topic_fragment(b)

    r = after.strip()
    if kind == "table" and token and token.lower() not in ("excel", "xlsx", "csv", "表格"):
        # 「员工考勤表」「销售数据表」里的后缀本身就是主题的一部分，别丢
        if token not in b:
            b = _clean_topic_fragment(b + token)
    r = re.sub(r"^(?:[，,、:：;；。.\s]|然后|并且|另外|再)+", "", r).strip()
    tm = _THEME_AFTER.match(r)
    if tm:
        if not b:
            b = _clean_topic_fragment(tm.group(1))
        r = tm.group(2).strip(_PUNCT_STRIP)
    # 没有「主题是」，但把主题直接写在逗号后面：「做个PPT，肥鱼机器人，10页」
    if not b and r and kind in ("ppt", "word"):
        parts = re.split(r"[，,；;]\s*", r, maxsplit=1)
        first = parts[0].strip(_PUNCT_STRIP)
        if first and len(first) <= 30 and not re.search(r"(?:页|章|部分|字|要点|风格|重点|围绕|大纲|列|要求|不要|适合|\d)", first):
            b = _clean_topic_fragment(first)
            r = parts[1].strip(_PUNCT_STRIP) if len(parts) > 1 else ""
    # 只有列没有主题的表格请求：「做个表格，列：姓名、部门、电话」
    if kind == "table" and not b and r:
        b = "信息表"
    r = re.sub(r"^(?:ppt|pptx|word|docx|excel|xlsx|csv|表格|文档)\s*", "", r, flags=re.I).strip(_PUNCT_STRIP)
    r = re.sub(r"的\s*$", "", r).strip(_PUNCT_STRIP)
    return b, r


def _topic(text: str) -> str:
    """从「做一份关于 X 的 PPT」里抠出 X；抠不出返回空字符串。"""
    topic, _req = _doc_request(text)
    return topic


def _export_only(text: str) -> bool:
    return bool(_EXPORT.search(str(text or "")))


def _pending_put(chat_id: str, kind: str, requirements: str = "") -> None:
    if chat_id:
        _PENDING_TOPIC[chat_id] = (kind, time.time(), requirements or "")


def _pending_get(chat_id: str):
    item = _PENDING_TOPIC.get(chat_id or "")
    if not item:
        return None
    kind, ts = item[0], item[1]
    if time.time() - ts > _TOPIC_TTL:
        _PENDING_TOPIC.pop(chat_id, None)
        return None
    return kind


def _pending_req(chat_id: str) -> str:
    item = _PENDING_TOPIC.get(chat_id or "")
    return str(item[2]) if item and len(item) > 2 else ""


def _pending_pop(chat_id: str) -> None:
    _PENDING_TOPIC.pop(chat_id or "", None)


def _strip_resource_request_tail(text: str) -> str:
    """剥掉「，你可以帮我搜索资源吗？」这类尾句；只剥带资源/搜索意图的尾巴。"""
    s = str(text or "").strip()
    for _ in range(2):
        ns = _RESOURCE_TAIL.sub("", s).strip()
        ns = ns.rstrip(" ，,；;")
        if ns == s:
            break
        s = ns
    return s


def _looks_like_resource_ask(text: str) -> bool:
    """带「吗/可以/能不能」的资源请求也要能绕开问答闸门。"""
    t = str(text or "").strip()
    if not t:
        return False
    core = _strip_resource_request_tail(t)
    if core != t and core:
        return True
    if "《" in t and "》" in t and re.search(r"(?:资源|片源|搜索|搜一下|找一下|下载|观看|想看|在哪看|哪里看)", t):
        return True
    if re.search(r"(?:资源站?|资源搜索|资源检索|搜索资源|找资源|搜资源|下资源|资源吗|有资源|片源)", t):
        if _RESOURCE.match(core) or _SUFFIX_MEDIA.match(core):
            return True
    return False


def clean_resource_query(q: str) -> str:
    """把「《沙丘》这个电影」清成「沙丘」，别把书名号和类型词带进搜索词。"""
    raw = str(q or "").strip()
    s = raw
    s = re.sub(r"[？?。!！]+\s*$", "", s).strip()
    s = re.sub(r"(?:吗|呢|吧|啊|呀|嘛)$", "", s).strip()
    # 只有「找《…》」这种动词后面紧跟书名号时才剥动词；
    # 「找看不见的客人」「搜索」这类片名本身不动。
    s = re.sub(
        r"^(?:我想看|想看|搜索|查找|寻找|找|搜|查|下载|在线看|在哪看|哪里看)\s*(?=[《「『“‘\"'])",
        "",
        s,
    )
    for ch in ("《", "》", "「", "」", "『", "』", "“", "”", '"', "'"):
        s = s.replace(ch, "")
    # 「找一部叫沙丘的电影 / 名字叫沙丘的剧」：只剥带类型后缀的「叫…」，避免误伤《叫魂》这类片名
    s = re.sub(
        r"^(?:(?:名字|片名)\s*)?(?:叫做?|名叫|名为)\s*([^的]{2,}?)\s*(?:的)?\s*(?:电影|电视剧|动漫|动画片|动画|片子|影片|剧)\s*$",
        r"\1",
        s,
    )
    # 注意：这里不要再剥“看/找/搜”这类动词。
    # 调用方已经把动词切掉了，再剥会把《看不见的客人》《搜索》这类片名开头削掉。
    s = re.sub(r"^(?:一下|一部|一个|一本|一张|一份|个|部|本|张|份)\s*", "", s)
    s = re.sub(r"^(?:电影|电视剧|动漫|动画片|动画|片子|影片|剧)\s*", "", s)
    s = re.sub(
        r"\s*(?:这个|这部|那部|那个)?\s*(?:电影|电视剧|动漫|动画片|动画|片子|影片|资源|在线观影|在线观看|在线看|免费观影|免费观看|在哪[里儿]?看|哪[里儿]?看|怎么看|有吗|有没有|有木有|下载地址|下载链接|迅雷下载|bt下载|下载|(?i:4K|1080P|720P|蓝光|高清|超清|未删减|国语|中字|中文字幕))\s*$",
        "",
        s,
    )
    # 「沙丘电影的资源」会先去「资源」再去「电影」，多剥两轮才干净
    for _ in range(3):
        before = s
        s = re.sub(r"(?:的|这个|这部|那部|那个)?\s*(?:电影|电视剧|动漫|动画片|动画|片子|影片|资源|在线观影|在线观看|在线看|免费观影|免费观看|在哪[里儿]?看|哪[里儿]?看|怎么看|有吗|有没有|有木有|下载地址|下载链接|迅雷下载|bt下载|下载|(?i:4K|1080P|720P|蓝光|高清|超清|未删减|国语|中字|中文字幕))\s*$", "", s)
        s = re.sub(r"的\s*$", "", s)
        s = s.strip(" ：:，,。；;?？!！")
        if s == before:
            break
    s = s.strip(" ：:，,。；;?？!！")
    return s or raw


_BARE_BLOCK = re.compile(
    r"(?:继续|然后|所以|但是|因为|现在|今天|明天|昨天|明白|知道|没事|算了|不用|随便|测试|试试|随机|开始|停止|暂停|结束|完成|好了|行了|没错|是的|不是|没有|真的|假的|稍等|等等|马上|"
    r"什么|怎么|如何|为什么|为啥|哪个|哪里|多少|谁|介绍|解释|区别|意思|定义|原理|原因|方法|步骤|教程|"
    r"代码|报错|错误|作业|论文|文件|表格|ppt|excel|word|笔记|资料|地址|电话|密码|账号|图片|照片|视频|音频|聊天|"
    r"剧情|导演|演员|主演|评分|评价|结局|解析|影评|上映|好看|票房|彩蛋|豆瓣|简介|背景|原著|几部|顺序|"
    r"推荐|安利|片单|榜单|排行榜|高分|必看|神作|冷门|附近|好吃|哪家|快递|物流|到哪|打车|导航|地图|路线|机票|火车|高铁|航班|车票|汇率|股价|金价|油价|比分|赛程|热搜|限行|尾号|气温|温度|会下雨|下雨吗|几点|几号|星期几|价格|多少钱|参数|配置|行情|天气(?:预报|怎么样|如何|多少度)|"
    r"物理|数学|化学|力学|方程|定理|公式|算法|编程|机器人|软件|系统|模型|理论|单词|作文|语法|"
    r"中医|西医|医学|方剂|中药|针灸|骨伤|皮肤|内科|外科|妇科|儿科|护理|药理|诊断|治疗|症状|辨证|穴位|经络|手术|病例|考试|复习|教材|知识点|考研|四六级|临床|"
    r"原神|星穹铁道|王者荣耀|植物大战僵尸|塔科夫|八重神子|胡桃|雷电将军|纳西妲|芙宁娜|"
    r"早安|早上好|晚安|哈哈|哦|噢|普通模式|正常模式|资源模式|思考模式|速度模式|关闭模式|协同模式|多模型模式|模式|状态)",
    re.I,
)
_BARE_TASK_HEAD = re.compile(r"^(?:画一|画个|画张|生成|做一|做个|写一|写个|翻译|导出|整理|计算|打开|关闭|设置|切换|记住|帮我|给我|请帮|请给|请问|问一下|麻烦你?|能不能|能否|可不可以|行不行|好不好|你帮我|帮忙|再加|加一|改成|换成|改为|做成|删掉|去掉|重做|重新做|重新生成|我的意思|我是说)")
# 「这个有吗」「那个在线看」这类指代句没有片名，不能拿去搜资源
_DEICTIC = re.compile(r"^(?:这个|那个|这|那|它|这部|那部|这东西|那东西|这玩意|这玩意儿|这些|那些)[吗呢嘛呀吧啊]?$")


def _looks_like_bare_title(text: str) -> bool:
    """裸片名/裸作品名：只在正常聊天入口用，菜单和资源模式不用它。"""
    raw = str(text or "").strip()
    if not raw or len(raw) < 2 or len(raw) > 40:
        return False
    if raw.startswith("/") or "://" in raw:
        return False
    if _kind(raw) or _ASK.search(raw) or _CHITCHAT.fullmatch(raw) or _DEICTIC.match(raw):
        return False
    if _PERSONAL.search(raw) or _BARE_BLOCK.search(raw) or _BARE_TASK_HEAD.search(raw):
        return False
    if any(ch in raw for ch in "?？!！。；;\n\r\t"):
        return False
    if raw.endswith(("吗", "呢", "吧", "啊", "呀", "哈")):
        return False
    if not re.search(r"[\u4e00-\u9fa5A-Za-z]", raw):
        return False
    return len(re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", raw)) >= 2


_RESOURCE_CTX_TTL = 1800
_CLARIFY_PREFIX = re.compile(
    r"^(?:(?:我的意思是|我的意思就是|我是说|我说的是|我是想说|我想说的是|准确地说|准确说|更正一下|应该是|不是[，,]\s*)\s*[，,：:]?\s*)+"
)
_FOLLOW_HEAD = re.compile(
    r"^(?:我想看|我想找|我要看|我要找|想看|想找|要看|要找|麻烦你?帮我?找|帮我找|给我找|帮我搜|找一下|搜一下|看看|看|找|搜|查)\s*",
    re.I,
)
_LATEST_ONLY = re.compile(
    r"^(?:那|嗯|哦|哎)?\s*(?:最新(?:的)?(?:一?[部季])?|最新(?:的)?那部|新出的(?:一?[部季])?|新一季|新一部)\s*"
    r"[吗呢吧啊呀?？!！。]*$",
    re.I,
)
_LATEST_WITH_BASE = re.compile(
    r"^(?P<base>.{1,40}?)\s*(?:的)?\s*(?:最新(?:的)?(?:一?[部季])?|最新(?:的)?那部|新出的(?:一?[部季])?|新一季|新一部)\s*"
    r"[吗呢吧啊呀?？!！。]*$",
    re.I,
)


def _res_ctx_get(chat_id: str):
    try:
        from . import state as _state

        item = _state.RESOURCE_STATE.get(chat_id or "")
        if not item:
            return None
        if time.time() - float(item.get("ts") or 0) > _RESOURCE_CTX_TTL:
            _state.RESOURCE_STATE.pop(chat_id or "", None)
            return None
        return item
    except Exception:
        return None


def remember_resource_query(chat_id: str, q: str) -> None:
    """记住本会话最近一次资源搜索，供「最新的一部」「我的意思是…」等追问续上下文。"""
    q = clean_resource_query(q)
    if not chat_id or not q:
        return
    try:
        from . import state as _state

        _state.RESOURCE_STATE[chat_id] = {"q": q, "ts": time.time()}
    except Exception:
        pass


def _follow_stem(raw: str):
    """剥掉「我的意思是 / 我想看 / 那」这类追问外壳，返回 (是否改口, 剩余文本)。"""
    s = str(raw or "").strip()
    is_clarify = False
    mc = _CLARIFY_PREFIX.match(s)
    if mc:
        is_clarify = True
        s = s[mc.end():].strip()
    s = re.sub(r"^(?:那|嗯|哦|哎)\s*", "", s).strip()
    s = _FOLLOW_HEAD.sub("", s, count=1).strip()
    s = re.sub(
        r"(?:有资源吗|有片源吗|有吗|有没有资源|有没有|有木有|在哪[里儿]?看|哪里看|在线观影|在线观看|在线看|免费观看|资源|片源)\s*[?？!！。]*$",
        "",
        s,
    ).strip()
    return is_clarify, s


def _looks_like_latest_only(raw: str) -> bool:
    _c, s = _follow_stem(raw)
    return bool(s and _LATEST_ONLY.match(s))


def _resolve_resource_followup(chat_id: str, raw: str, force: bool = False):
    """识别资源追问：返回 (片名, 是否要最新)。

    - 「我想看最新的一部」「最新一季」→ 沿用上一次片名，按年份/季数挑最新；
    - 「我的意思是《刺客伍六七》最新的一部」→ 明确片名 + 最新；
    - 「我的意思是《刺客伍六七》」→ 从上一次资源上下文接住改口。
    """
    is_clarify, s = _follow_stem(raw)
    if not s:
        return None
    ctx = _res_ctx_get(chat_id)
    if _LATEST_ONLY.match(s):
        if ctx and ctx.get("q"):
            return ctx["q"], True
        return None
    m = _LATEST_WITH_BASE.match(s)
    if m:
        raw_base = (m.group("base") or "").strip()
        if not _DEICTIC.match(raw_base) and not re.fullmatch(r"(?:就)?(?:这|那|这个|那个|这部|那部|它|这些|那些|这样|那样)(?:个|部)?", raw_base):
            base = clean_resource_query(raw_base)
            if base and (force or ctx):
                return base, True
    if is_clarify and ctx:
        mq = re.search(r"[《「『“\"]([^》」』”\"]{2,40})[》」』”\"]", s)
        if mq:
            base = clean_resource_query(mq.group(1))
            if base:
                return base, False
        if _looks_like_bare_title(s):
            return clean_resource_query(s), False
    return None


def try_resource_query(mid: str, chat_id: str, text: str, force: bool = False, fuzzy: bool = False) -> bool:
    """统一的资源入口。force=True 用于菜单/资源模式：裸片名也直接查，绝不落到模型。"""
    from . import ctl as _ctl

    if _ctl.stopped(chat_id):
        raise _ctl.Interrupted()
    raw = str(text or "").strip()
    clean_text_in = _strip_resource_request_tail(raw)
    follow = _resolve_resource_followup(chat_id, clean_text_in, force=force)
    if not follow and _looks_like_latest_only(clean_text_in):
        try:
            import bot as _bot

            _msg = "你想看哪部的最新一部？把片名发我就行，比如：刺客伍六七。"
            _bot.reply_text(mid, _msg)
            _note_turn(chat_id, raw, _msg)
            return True
        except Exception:
            pass
    latest = False
    is_followup = False
    if follow:
        q_follow, latest = follow
        verb, measure, q_raw = "看", "", q_follow
        is_bare = False
        is_suffix = False
        is_followup = True
        log.info("资源追问续上下文：%s -> %s（最新=%s）", raw[:40], q_follow, latest)
    else:
        m = _RESOURCE.match(clean_text_in)
        is_bare = False
        is_suffix = False
        if m:
            verb = (m.group("verb") or "").lower()
            measure = m.group("measure") or ""
            q_raw = (m.group("q") or "").strip(" ：:，,。")
        else:
            ms = _SUFFIX_MEDIA.match(clean_text_in)
            if (
                ms
                and not _PERSONAL.search(ms.group("q") or "")
                and not _BARE_BLOCK.search(ms.group("q") or "")
                and not _DEICTIC.match((ms.group("q") or "").strip())
            ):
                verb, measure, q_raw = "在线看", "", (ms.group("q") or "").strip()
                is_suffix = True
            elif force:
                verb, measure, q_raw = "看", "", clean_text_in
                is_bare = False
            elif fuzzy and _looks_like_bare_title(raw):
                # 正常聊天里的裸片名：「沙丘」「沙丘电影」「《沙丘》电影在线观看」
                # 先按作品名查资源站；没命中会在下面退回模型，不硬塞站点。
                verb, measure, q_raw = "看", "", clean_text_in
                is_bare = True
            else:
                return False
    if not q_raw:
        return False

    q = clean_resource_query(q_raw)
    if not q:
        return False
    if is_bare:
        log.info("裸片名模糊资源：%s -> %s", raw[:40], q)
    elif is_suffix:
        log.info("片名问法资源：%s -> %s", raw[:40], q)
    # 「找一下我的笔记」这类不是资源，别抢；菜单强制搜索和「找一部沙丘」除外。
    # 带书名号/引号的「查找《沙丘》」也算明确在找作品，交给资源站。
    has_media_measure = bool(measure) and measure.endswith(("部", "本"))
    has_wrapper = any(ch in q_raw for ch in ("《", "》", "「", "」", "『", "』", "“", "”", '"', "'"))
    # 裸「找沙丘 / 搜索沙丘」也允许进资源站，但只认像作品名的短词，别把
    # 「查一下明天天气 / 找附近好吃的火锅」这种日常查询送进片源站白等几秒；
    # 真搜不到时下面会退回聊天模型，不会硬塞一个资源站目录。
    generic_search = (
        verb in ("找", "搜", "查", "搜索", "查找", "寻找")
        and len(q) >= 2
        and not _PERSONAL.search(q)
        and _looks_like_bare_title(q)
    )
    if not force and not is_bare and not is_followup and not _MEDIA_HINT.search(q_raw) and not has_media_measure and not has_wrapper and not generic_search and verb not in (
        "想看", "想找", "在线看", "在哪看", "哪里看", "下载"
    ):
        return False
    try:
        from . import fmhy, soft, watch
        import bot as _bot

        def _say(txt):
            if _ctl.stopped(chat_id):
                raise _ctl.Interrupted()
            _bot.reply_text(mid, txt)
            _note_turn(chat_id, raw, txt)

        is_type = fmhy.is_type_query(q_raw) or fmhy.is_type_query(q)
        is_software = fmhy.looks_software(q) and not is_type
        if verb == "下载" or is_software:
            out = soft.answer(q)
            if out and "都没搜到" not in out:
                _say(out)
                return True
            if force or verb == "下载":
                _say(out or f"没搜到「{q}」的下载源，换个名字再试。")
                return True
        if is_type:
            out, pages = fmhy.answer_page(q_raw if fmhy.is_type_query(q_raw) else q, 5, 1)
            try:
                from . import state as _state

                _state.PAGE_STATE[chat_id] = {
                    "q": q_raw if fmhy.is_type_query(q_raw) else q,
                    "page": 1,
                    "pages": pages,
                }
            except Exception:
                pass
            try:
                from . import store

                _persistent = (store.get(chat_id).get("mode") or "normal") == "res"
            except Exception:
                _persistent = False
            _tail = "（更多站：/翻　退出资源模式：/mode off）" if _persistent else "（更多站：/翻）"
            _say(out + "\n\n" + _tail)
            return True
        if measure == "本":
            out, pages = fmhy.answer_page(q, 5, 1)
            _say(out + "\n\n（更多站：/翻）")
            return True
        out = watch.answer(q, strict=is_bare, latest=latest)
        if out:
            # 裸「找沙丘」如果资源站没命中，别拿“进这几家自己搜”硬回；
            # 退回聊天模型，避免把“找理由/找个人”也带进资源方向。
            _explicit_media = bool(_MEDIA_HINT.search(q_raw)) or has_media_measure or has_wrapper or is_suffix or is_followup
            if not force and "没搜到现成页面" in out and not _explicit_media:
                return False
            remember_resource_query(chat_id, q)
            _say(out)
            return True
        if force or is_followup or verb in ("在哪看", "哪里看", "在线看", "想看", "想找"):
            remember_resource_query(chat_id, q)
            _say(f"没搜到「{q}」的在线观看源，换个片名或加年份再试。")
            return True
    except Exception as exc:
        log.warning("资源任务查询失败: %s", exc)
        if force:
            try:
                import bot as _bot

                _msg = "资源站这次没连上，稍后再试；没有调用模型。"
                _bot.reply_text(mid, _msg)
                _note_turn(chat_id, raw, _msg)
                return True
            except Exception:
                pass
    return False


def _resource_task(mid: str, chat_id: str, text: str) -> bool:
    """兼容旧调用：自然语言资源请求走统一入口，支持裸片名模糊搜索。"""
    return try_resource_query(mid, chat_id, text, force=False, fuzzy=True)


def _image_pending(chat_id: str, open_id: str) -> bool:
    """用户刚点高相似或画图在等确认时，别让裸片名模糊搜索把下一句抢走。"""
    try:
        from . import imagegen as _img

        if _img._pending_get(chat_id):
            return True
    except Exception:
        pass
    try:
        from . import menu as _menu

        if _menu.peek_pending(open_id):
            return True
    except Exception:
        pass
    return False


_NOT_TOPIC_HEAD = re.compile(
    r"^(?:推荐|安利|给我推荐|帮我推荐|来一首|讲个|讲一下|写一首|翻译|解释|介绍一下|"
    r"帮我找|帮我搜|搜索|查找|找一下|打开|关闭|退出|切换到|记住)"
)
_TOPIC_Q_END = re.compile(r"(?:吗|呢|[？?])\s*$")


def _topic_is_other_task(text: str) -> bool:
    """「做个表格」等主题期间，用户其实在说另一件事（画图/视频/提问/确认画图）。"""
    t = str(text or "").strip()
    if not t:
        return True
    try:
        from . import imagegen as _img

        if _img.parse(t) or _img.want_image(t) or _img._confirm_choice(t):
            return True
    except Exception:
        pass
    try:
        from . import video as _vid

        if _vid.parse(t):
            return True
    except Exception:
        pass
    return bool(_NOT_TOPIC_HEAD.match(t) or _TOPIC_Q_END.search(t))


_DOC_FOLLOW = re.compile(
    r"(?:再(?:加|补|添)(?:一|几|个|上|点|些)?[^。！？?]{0,10}(?:页|章|节|列|行|段|点|些|内容|例子?|数据|条|标题)|"
    r"加一(?:页|章|节|列|行|段)|新增(?:一)?(?:页|章|节|列|行|段|内容|标题|目录|总结|部分|小节)|加上|加个(?:页|章|节|列|行|段|内容|标题|目录|总结|部分|小节)|删掉|删去|删除|去掉|"
    r"改一下|改下|修改|调整|改成|换成|改为|做成|重做|重新做|重新生成|再来一(?:版|份)|"
    r"把第.{1,5}(?:页|章|节|列|行|段).{0,18}(?:改|换|删|加|补)|标题.{0,10}(?:改|换)|"
    r"精简|缩短|扩写|详细一点|详细些|正式一点|口语一点|更(?:正式|详细|简单|精炼|简短)|多一些|少一些|合并|拆开)"
)
_DOC_STRUCT_CHANGE = re.compile(
    r"(?:再加|加一(?:页|章|节|列|行|段)|删掉|去掉|改第|标题.{0,8}(?:改|换)|"
    r"(?:改成|改为|做到|做成)\s*[0-9一二三四五六七八九十两]{1,2}\s*(?:页|章|节|列|行)|"
    r"换(?:个|一种)?(?:风格|语气)|精简|缩短|扩写|详细一点|详细些|正式一点|口语一点)"
)
_DOC_HOWTO = re.compile(r"^(?:怎么|如何|为什么|为啥|什么是|介绍一下|讲讲|说说)")
_DOC_REF = re.compile(r"(?:刚才|刚刚|上面|前面|上一条|这个|这份|那个|之前|它)")


_CONVERT_VERB = re.compile(
    r"(?:改成|改为|转成|转换成|变成|做成|导出为|导出成|导出|整理成|存成|换格式为|换格式成?|换格式|换成)"
)


def _conversion_target(text: str) -> str:
    """识别「把刚才的PPT改成Word」里的目标格式（后面出现 ppt/word/表格 才算）。"""
    t = str(text or "")
    m = _CONVERT_VERB.search(t)
    if not m:
        return ""
    tail = t[m.end():].strip(" ：:，,、")
    tail = re.sub(r"^(?:一份|一个|一张)\s*", "", tail)
    return _kind(tail[:30])


def _looks_like_doc_followup(text: str, kind: str = "") -> bool:
    """最近一份办公文件之后的自然改稿追问（「再加一页讲充电桩」「再加一列加班时长」）。"""
    t = str(text or "").strip()
    if not t or len(t) > 180 or _DOC_HOWTO.match(t) or _META_ASK.search(t):
        return False
    clarify = bool(_CLARIFY_PREFIX.match(t))
    if not clarify and not _DOC_FOLLOW.search(t):
        return False
    if _EXPORT.search(t) and not _DOC_STRUCT_CHANGE.search(t):
        return False
    # 明确说“重新做一份 XX 的 PPT”是开新任务，不是改上一份
    if kind and _CREATE_VERB.search(t) and not _DOC_REF.search(t) and not clarify and not _DOC_STRUCT_CHANGE.search(t):
        return False
    return True


def _office_ctx(chat_id: str):
    try:
        from . import state as _state

        return _state.creation_get(chat_id, kind="office")
    except Exception:
        return None


def try_handle(data, text_override=None) -> bool:
    """是办公任务就处理掉；不是返回 False，交给后面的聊天链路。

    text_override: 分流 Agent 归一化后的请求文本（只在原句没命中时用于重试）。
    """
    try:
        msg = data.event.message
        if getattr(msg, "message_type", "") not in ("text", "post"):
            return False
        import bot

        text = (bot.clean_text(msg.content, msg.chat_type, msg.message_type) or "").strip()
        if text_override is not None and str(text_override).strip():
            text = str(text_override).strip()
        if not text or text.startswith("/") or len(text) > 150:
            return False
        mid = getattr(msg, "message_id", "") or ""
        cid = getattr(msg, "chat_id", "") or ""
        # 上一轮问过「想写什么主题」，这一轮用户只回一个主题 -> 接着做
        pending = _pending_get(cid)
        if pending and not text.startswith("/"):
            pending_req = _pending_req(cid)
            if _CANCEL.fullmatch(text):
                _pending_pop(cid)
                _msg = "好，这次先不做。要做直接说主题就行。"
                bot.reply_text(mid, _msg)
                _note_turn(cid, text, _msg)
                return True
            if _CHITCHAT.fullmatch(text):
                _pending_pop(cid)
                _msg = "好，这次先不做。要做直接说主题就行。"
                bot.reply_text(mid, _msg)
                _note_turn(cid, text, _msg)
                return True
            if _kind(text) or _RESOURCE.match(text):
                # 用户改主意做别的任务，旧主题作废
                _pending_pop(cid)
            elif _topic_is_other_task(text):
                # 等待主题期间用户改主意去画图/做视频/提问，不能把这句话当主题
                _pending_pop(cid)
            elif len(text) <= 60 and not _META_ASK.search(text):
                _pending_pop(cid)
                _start_create(mid, cid, pending, text, None, pending_req)
                return True
        kind = _kind(text)
        # 最近做过一份 PPT/Word/表格：下一句口语改稿（“再加一页”“再加一列”）
        # 必须先接住，别被资源模糊搜索当片名搜，也别丢给聊天模型只写一段口头回答。
        st_office = _office_ctx(cid)
        # 跨格式导出：「把刚才的PPT改成Word / 把那页做成表格」
        target_kind = _conversion_target(text)
        if (
            st_office
            and target_kind
            and target_kind != (st_office.get("kind") or "")
            and re.search(r"(?:刚才|刚刚|上面|前面|上一条|这个|这份|那个|之前|它|PPT|Word|表格|文档)", text, re.I)
        ):
            _convert_office(mid, cid, st_office, target_kind)
            return True
        if st_office and _looks_like_doc_followup(text, kind):
            _start_revise(mid, cid, st_office, text)
            return True
        oid = getattr(getattr(getattr(data.event, "sender", None), "sender_id", None), "open_id", "") or ""
        # 最近是图/视频且用户正用“再来一张/换成…”改它时，别让资源模糊匹配抢走
        skip_resource_for_creation = False
        try:
            from . import state as _state

            st_any = _state.creation_get(cid)
            if st_any and st_any.get("type") in ("image", "video") and re.search(
                r"(?:再来一[张幅个段]|再画|重新画|重画|重新生成|改成|换成|改为|把.{1,20}(?:改成|换成|改为)|去掉|删掉|我的意思是)",
                text,
            ):
                skip_resource_for_creation = True
        except Exception:
            pass
        # 「沙丘有吗 / 沙丘在哪看」这种片名问法虽然带“吗”，也要进资源，不能因为
        # _ASK 一刀切就交给聊天模型解释“你是问电影还是地形”。
        if (
            not skip_resource_for_creation
            and not _image_pending(cid, oid)
            and (
                not _ASK.search(text)
                or _SUFFIX_MEDIA.match(text)
                or _looks_like_resource_ask(text)
            )
            and _resource_task(mid, cid, text)
        ):
            return True
        if not kind:
            return False
        # 问「PPT 怎么做」不是任务，别抢问答；但主题里带“如何/为什么”的仍接
        if _META_ASK.search(text):
            return False
        # 只有「做/生成/整理/导出… + 文件类型」才接；单纯说「PPT」不接
        if not (_CREATE_VERB.search(text) or _EXPORT.search(text)):
            return False

        if _export_only(text):
            markdown = (st_office or {}).get("markdown") or ""
            if kind == "table":
                from . import tables as _tables

                out = _tables.export_last(cid, markdown)
            else:
                out = office_export(cid, kind, markdown)
            bot.reply_text(mid, out)
            _note_turn(cid, text, out)
            if markdown and str(out).startswith(("已生成", "已导出")):
                try:
                    from . import state as _state

                    _state.remember_creation(
                        cid,
                        "office",
                        kind=kind,
                        topic=(st_office or {}).get("topic") or "",
                        outline=list((st_office or {}).get("outline") or []),
                        requirements=(st_office or {}).get("requirements") or "",
                        markdown=markdown,
                    )
                except Exception:
                    pass
            return True

        topic, requirements = _doc_request(text, kind)
        outline = _outline(text)
        if not topic and outline:
            topic = outline[0]
        if not topic:
            _pending_put(cid, kind, requirements)
            _msg = f"这份{_label(kind)}想写什么主题？比如：做一份关于「肥鱼机器人」的{_label(kind)}。"
            bot.reply_text(mid, _msg)
            _note_turn(cid, text, _msg)
            return True
        _start_create(mid, cid, kind, topic, outline, requirements)
        return True
    except Exception as exc:
        log.warning("办公任务分流失败，交回原逻辑: %s", exc)
        return False


def office_export(chat_id: str, kind: str, text: str = "") -> str:
    from . import office

    return office.export(chat_id, kind, text)


def _req_columns(req: str) -> list[str]:
    s = str(req or "").strip()
    if not s:
        return []
    m = _COL_REQ.search(s)
    seg = m.group(1) if m else ""
    if not seg:
        m2 = re.search(r"(?:要有|包括|包含|列上?)\s*[:：]?\s*([^。；;\n]+)", s)
        if m2 and re.search(r"[、,，/|]", m2.group(1)):
            seg = m2.group(1)
    if not seg and re.fullmatch(r"[^。；;\n]{2,60}", s) and re.search(r"[、,，/|]", s) and not re.search(r"(?:页|章|部分|要点|\d)", s):
        seg = s
    if not seg:
        return []
    seg = re.sub(r"(?:等|这些|这几列|这几项|字段)$", "", seg).strip(_PUNCT_STRIP)
    cols = [c.strip(_PUNCT_STRIP) for c in re.split(r"[、,，/|；;]+", seg) if c.strip(_PUNCT_STRIP)]
    return cols[:8]


def _req_sections(req: str) -> int:
    m = _SECTION_REQ.search(str(req or ""))
    return _cn_int(m.group(1)) if m else 0


def _req_pages(req: str) -> int:
    m = _PAGE_REQ.search(str(req or ""))
    return _cn_int(m.group(1)) if m else 0


def _prompt(kind: str, topic: str, outline=None, requirements: str = "") -> str:
    req = str(requirements or "").strip()
    req_line = f"用户附加要求（必须遵守）：{req}\n" if req else ""
    outline = [str(x).strip() for x in (outline or []) if str(x).strip()]
    struct = "\n".join(f"{i + 1}. {x}" for i, x in enumerate(outline)) if outline else ""
    if outline:
        strict = (
            f"主题：{topic}\n"
            f"必须严格按下面的章节顺序写，不得增删一级章节：\n{struct}\n"
        )
    else:
        strict = f"主题：{topic}\n"
    if kind == "table":
        cols = _req_columns(req)
        col_line = ("表头必须严格按以下列名和顺序：" + " | ".join(cols) + "；不要增删列。\n") if cols else ""
        subj_line = f"主题：{topic}\n" if topic and topic not in ("表格", "信息表") else ""
        return (
            "请生成一张可直接放进 Excel 的 Markdown 表格。\n"
            + subj_line
            + col_line
            + req_line
            + "第一行必须是表头，至少 3 列、最多 8 列（用户指定列数时以用户为准）；每行列数对齐；"
            "只输出一张 Markdown 表格，不要标题、不要解释、不要客套、不要代码块。\n"
            "如果用户给了列名但没有给数据：按列名生成表头，再加 2~3 行示例/待填写行；"
            "姓名用“张三/李四”等示例，电话或编号用“待填写”或脱敏占位；涉及真实统计数字不要编造，写“待补充”。"
        )
    if kind == "ppt":
        secs = _req_sections(req)
        pages = _req_pages(req)
        if not outline:
            if secs:
                strict += f"正文严格分 {secs} 个章节（##），不得增删。\n"
            elif pages:
                sec = max(1, min(10, pages - 3)) if pages >= 5 else 1
                strict += f"目标约 {pages} 页（程序会自动补封面、目录、结尾页），正文严格分 {sec} 个章节（##），不得增删，每章 3~5 条短要点。\n"
            else:
                strict += "正文自动分 4~6 个章节（##）。\n"
        return (
            strict
            + req_line
            + "输出可直接做 PPT 的 Markdown：第一行用 `# 标题`，每个章节用 `## 章节名`，"
            "每节下面 3~5 条 `-` 短要点，每条不超过 35 字。"
            "只输出标题和正文章节，不要写目录、结尾、谢谢、封底（程序会自动补）；"
            "不要代码块、不要表格、不要客套。不要编造具体数字，缺失就写“待补充”。"
        )
    secs = _req_sections(req)
    if not outline:
        strict += (
            f"正文严格分 {secs} 个一级章节（## 一、...），不得增删。\n"
            if secs
            else "正文自动分 3~6 个一级章节（## 一、...）。\n"
        )
    return (
        strict
        + req_line
        + "输出可直接做 Word 的 Markdown：第一行用 `# 标题`，章节用 `## 一、章节名`，"
        "需要时用 `###` 小节和 `-` 要点；不要代码块、不要客套。"
        "不要编造具体数字，缺失就写“待补充”。"
    )


def _strip_md_fence(text: str) -> str:
    t = str(text or "").strip()
    m = re.match(r"^```(?:markdown|md)?\s*\n(.*?)\n```\s*$", t, re.S | re.I)
    return m.group(1).strip() if m else t


def _doc_needs_repair(kind: str, ans: str) -> bool:
    text = _strip_md_fence(ans)
    if not text:
        return True
    try:
        if kind == "table":
            from . import tables

            return not tables.parse_md_tables(text)
        from . import office

        blocks = office.parse_blocks(text)
        heads = [val for k0, val in blocks if k0 == "heading"]
        body_heads = [val for val in heads if val[0] >= 2]
        if kind == "ppt":
            return len(body_heads) < 2
        return len(body_heads) < 1 or not any(k0 in ("para", "bullet", "number", "table") for k0, _ in blocks)
    except Exception:
        return False


def _repair_prompt(kind: str, requirements: str = "") -> str:
    req = f" 用户要求：{requirements}。" if requirements else ""
    if kind == "table":
        return (
            "你上一条没有输出合法的 Markdown 表格。请重新只输出一张 Markdown 表格："
            "第一行表头，第二行分隔行，每行用 | 分隔；不要解释、不要客套、不要代码块。" + req
        )
    if kind == "ppt":
        return (
            "你上一条的 PPT Markdown 结构不合格。请重新输出：第一行 `# 标题`，"
            "至少 3 个 `## 章节名`，每节 3~5 条 `-` 短要点；只输出 Markdown，不要解释。" + req
        )
    return (
        "你上一条的 Word Markdown 结构不合格。请重新输出：第一行 `# 标题`，"
        "至少 3 个 `## 一级章节`，每章有正文或 `-` 要点；只输出 Markdown，不要解释。" + req
    )


def _convert_office(mid: str, chat_id: str, st: dict, target: str) -> bool:
    """把上一份办公文件转成另一种格式（PPT↔Word，或从内容里导出 Excel）。"""
    import bot

    markdown = str(st.get("markdown") or "").strip()
    if not markdown:
        return False
    if target == "table":
        from . import tables as _tables

        if not _tables.parse_md_tables(markdown):
            _msg = "刚才的内容里没有表格，转不成 Excel；可以让我按刚才内容重新做一张表。"
            bot.reply_text(mid, _msg)
            _note_turn(chat_id, f"把刚才的{_label(st.get('kind') or '')}改成{_label(target)}", _msg)
            return True
        out = _tables.export_last(chat_id, markdown)
    else:
        out = office_export(chat_id, target, markdown)
    bot.reply_text(mid, out)
    _note_turn(chat_id, f"把刚才的{_label(st.get('kind') or '')}改成{_label(target)}", out)
    if str(out).startswith(("已生成", "已导出")):
        try:
            from . import state as _state

            _state.remember_creation(
                chat_id,
                "office",
                kind=target,
                topic=st.get("topic") or "",
                outline=list(st.get("outline") or []),
                requirements=st.get("requirements") or "",
                markdown=markdown,
            )
        except Exception:
            pass
    return True


def _revise_prompt(kind: str, st: dict, instruction: str) -> str:
    topic = str(st.get("topic") or "").strip()
    base = str(st.get("markdown") or "").strip()[:12000]
    ins = str(instruction or "").strip()
    if kind == "table":
        return (
            "你之前帮用户做过一张表格"
            + (f"（主题：{topic}）" if topic else "")
            + f"。用户现在要求：{ins}\n"
            "请在原表格基础上按要求修改，输出完整的新 Markdown 表格。\n"
            "第一行必须是表头，第二行是 |---| 分隔行；每行列数对齐；只输出一张 Markdown 表格，"
            "不要标题、不要解释、不要代码块。没给具体数据的格子写“待补充”或脱敏占位，不要编造真实数字。\n"
            f"原表格：\n{base}"
        )
    if kind == "ppt":
        return (
            "你之前帮用户做过一份 PPT 的 Markdown 内容"
            + (f"（主题：{topic}）" if topic else "")
            + f"。用户现在要求：{ins}\n"
            "请在原文基础上修改并输出完整的新 Markdown：第一行 `# 标题`，章节用 `## 章节名`，"
            "每节 3~5 条 `-` 短要点（每条不超过 35 字）。"
            "只输出标题和正文章节，不要目录、结尾、谢谢、封底（程序会自动补）；不要代码块、不要解释。"
            "若用户要求页数，正文章节数按「页数 - 3」控制（封面、目录、结尾由程序自动补）。\n"
            f"原文：\n{base}"
        )
    return (
        "你之前帮用户做过一份 Word 的 Markdown 内容"
        + (f"（主题：{topic}）" if topic else "")
        + f"。用户现在要求：{ins}\n"
        "请在原文基础上修改并输出完整的新 Markdown：第一行 `# 标题`，一级章节用 `## 一、章节名`，"
        "需要时用 `###` 小节和 `-` 要点；不要代码块、不要客套、不要编造具体数字。\n"
        f"原文：\n{base}"
    )


def _start_revise(mid: str, chat_id: str, st: dict, instruction: str) -> None:
    """按上一份办公文件的内容做口语化改稿（加页/加列/换风格…），重新出文件。"""
    import bot
    from . import convs

    kind = st.get("kind") or "word"
    label = _label(kind)
    topic = str(st.get("topic") or "")
    ins = str(instruction or "").strip()
    user_req = f"把刚才的{label}改稿：{ins}"
    bot.reply_text(mid, f"⏳ 收到，正在按「{ins[:28]}」改{label}，改好直接发文件给你。")

    def _work():
        try:
            try:
                from . import router as _router

                _router.bind_chat(chat_id)
            except Exception:
                pass
            prompt = _revise_prompt(kind, st, ins)
            ans = _convlog.ask_internal(chat_id, prompt)
            if not ans or ans.startswith("⚠️"):
                convs.send_text(chat_id, ans or "改稿失败了，稍后再试。")
                _note_turn(chat_id, user_req, ans or "改稿失败了，稍后再试。")
                return
            ans = _strip_md_fence(ans)
            if _doc_needs_repair(kind, ans):
                retry = _convlog.ask_internal(chat_id, prompt + "\n注意：你上一次输出结构不合格，这次必须严格按格式输出，只输出完整正文。")
                retry = _strip_md_fence(retry or "")
                if retry and not retry.startswith("⚠️") and not _doc_needs_repair(kind, retry):
                    ans = retry
            try:
                from . import state as _state

                req = (str(st.get("requirements") or "") + "；" + ins).strip("；")[-300:]
                _state.remember_creation(
                    chat_id,
                    "office",
                    kind=kind,
                    topic=topic,
                    outline=list(st.get("outline") or []),
                    requirements=req,
                    markdown=ans,
                )
            except Exception:
                pass
            if kind == "table":
                from . import tables

                out = tables.export_last(chat_id, ans)
            else:
                out = office_export(chat_id, kind, ans)
            convs.send_text(chat_id, out)
            _note_turn(chat_id, user_req, out)
        except Exception as exc:
            log.warning("办公改稿失败: %s", exc)
            try:
                convs.send_text(chat_id, f"文件没改出来：{exc}")
            except Exception:
                pass
            _note_turn(chat_id, user_req, f"文件没改出来：{exc}")

    threading.Thread(target=_work, daemon=True).start()


def _start_create(mid: str, chat_id: str, kind: str, topic: str, outline=None, requirements: str = "") -> None:
    import bot
    from . import convs

    _pending_pop(chat_id)
    label = _label(kind)
    user_req = f"做一份{label}，主题：{topic}" + (f"，要求：{requirements}" if requirements else "")
    bot.reply_text(mid, f"⏳ 收到，正在生成{label}，做好直接发文件给你。")

    def _work():
        try:
            try:
                from . import router as _router

                _router.bind_chat(chat_id)
            except Exception:
                pass
            ans = _convlog.ask_internal(chat_id, _prompt(kind, topic, outline, requirements))
            if not ans or ans.startswith("⚠️"):
                convs.send_text(chat_id, ans or "生成失败了，稍后再试。")
                _note_turn(chat_id, user_req, ans or "生成失败了，稍后再试。")
                return
            ans = _strip_md_fence(ans)
            if _doc_needs_repair(kind, ans):
                retry = _convlog.ask_internal(chat_id, _repair_prompt(kind, requirements))
                retry = _strip_md_fence(retry or "")
                if retry and not retry.startswith("⚠️") and not _doc_needs_repair(kind, retry):
                    ans = retry
            try:
                from . import state as _state

                _state.remember_creation(
                    chat_id,
                    "office",
                    kind=kind,
                    topic=topic,
                    outline=list(outline or []),
                    requirements=requirements or "",
                    markdown=ans,
                )
            except Exception:
                pass
            if kind == "table":
                from . import tables

                out = tables.export_last(chat_id, ans)
            else:
                out = office_export(chat_id, kind, ans)
            convs.send_text(chat_id, out)
            _note_turn(chat_id, user_req, out)
        except Exception as exc:
            log.warning("办公任务生成失败: %s", exc)
            try:
                convs.send_text(chat_id, f"文件没做出来：{exc}")
            except Exception:
                pass
            _note_turn(chat_id, user_req, f"文件没做出来：{exc}")

    threading.Thread(target=_work, daemon=True).start()
