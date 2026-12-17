#!/usr/bin/env python3
import re
import re as _re
# -*- coding: utf-8 -*-
"""肥鱼机器人启动入口（扩展层 v1.2）。

原则：bot.py 一个字节都不改。这里只在运行期接三个扩展点：

1. bot.handle_builtin_command —— 先给 app.commands 处理 /model、/search、/status，
   没命中再交回原函数（继续管 /clear、/help）。
2. bot.handle_message —— 外层记下当前会话 chat_id，供路由器选档案。
3. bot.reply_text —— 只加一行日志，让"回没回"在 bot.log 里看得见（原逻辑不动）。

可选：config.json 的 features.models 为 true 时，把 bot.llm_client 换成路由器
（多档案 + 主备 key），默认关闭，行为与 v1.1.0 完全一致。

跑法：python3 -u main.py
回滚：守护配置 command 改回 bot.py；本文件删掉也不影响原程序。
"""

import logging
import os
import re as _re
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# 扩展层日志：只给 feiyu.* 挂一个 stderr handler，不碰根 logger
# （用 basicConfig 会让 lark 自己的日志再输出一遍，出现重复行）
_ext_log = logging.getLogger("feiyu")
_ext_log.setLevel(logging.INFO)
if not _ext_log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    _ext_log.addHandler(_h)
_ext_log.propagate = False

import bot  # noqa: E402  原始业务代码，252 行，保持不动
from app import card, charts, convs, ctl, commands, housekeeper, imagegen, progress, router, state, store, tables, topic, video, vision  # noqa: E402

# ---- 1. 口令层 ----
_original_command = bot.handle_builtin_command


def _send_json_card(chat_id: str, payload: dict) -> bool:
    """发一张任意 interactive 卡片到指定会话（实现挪到 app.convs，app 模块不用 import main）。"""
    ok = convs.send_card(chat_id, payload)
    if not ok:
        _ext_log.warning("卡片发送失败 chat=%s", chat_id)
    return ok


def _send_panel(chat_id: str) -> bool:
    """主动发一张控制台卡片。"""
    return _send_json_card(chat_id, card.build_panel(chat_id))


_STOP_WORDS = {"停", "停下", "停一下", "先停", "暂停", "停止", "停止回答", "别说了", "别答了", "别回答", "安静", "stop"}


def _is_stop_word(text: str) -> bool:
    return (text or "").strip().lower().lstrip("/") in _STOP_WORDS

# 资源站检索：FMHY 目录。只认明确前缀，别把"找一下我的笔记"这种日常话抢走
_FIND_RE = _re.compile(
    r"^(?:/find|/fmhy|/找|找资源|搜资源|找站|搜站|去哪看|在哪看|在哪下|哪里下|资源\s)"
    r"\s*[:：]?\s*(.+)$",
    _re.I,
)
# 中文导航：/nav、资源导航
_NAV_RE = _re.compile(r"^(?:/nav|/导航|导航站|资源导航|中文导航|资源站导航)$", _re.I)
# 资源结果翻页：/翻、/回
_PAGE_RE = _re.compile(r"^/(翻|下一页|下页|next|回|上一页|上页|prev)$", _re.I)
# 每个会话最后一次资源查询（翻页用）：chat_id -> {"q","page","pages"}
# 用 app.state 里的共享字典：tasks 里的自然语言资源查询也会写它，必须和 /翻 读到同一份
_PAGE_STATE = state.PAGE_STATE
# 找软件：/下 Photoshop、/下 剪映
_DOWN_RE = _re.compile(r"^(?:/down|/下|/下载|下软件|下载软件|软件下载|找软件)\s*[:：]?\s*(.+)$", _re.I)
# 在线看：/看 熊出没、在线看 沙丘
_WATCH_RE = _re.compile(r"^(?:/watch|/看|/在线|看片|在线看|哪里看)\s*[:：]?\s*(.+)$", _re.I)
# 磁力直搜：/种 沙丘、磁力 熊出没
_MAG_RE = _re.compile(
    r"^(?:/magnet|/bt|/种|/磁力|磁力|种子|下载链接)\s*[:：]?\s*(.+)$",
    _re.I,
)
# 没带 / 的口语：「找 4K 电影 奥本海默 下载站」也要进资源检索，别交给模型讲版权
_FIND_MEDIA = re.compile(
    r"^((?:帮我|给我|帮忙)?\s*(?:找|搜|查)\s*.{0,30}?"
    r"(?:电影|影视|电视剧|剧|动漫|动画|软件|游戏|电子书|书)"
    r".{0,20}?(?:下载站|下载|在线看|哪里看|资源))$",
    re.I,
)

# "帮我找 4K 电影"这种带类型词的也收
_FIND_TYPED = _re.compile(
    r"^(?:帮我|给我|帮忙)?\s*(?:找|搜|查)[一下]*\s*(.{1,24}?)"
    r"(电影|影视|动漫|剧|电子书|书|软件|游戏|种子|磁力|资源)$",
    _re.I,
)


def _patched_command(chat_id: str, text: str):
    try:
        if _is_stop_word(text):
            hit = ctl.stop_now(chat_id)
            if hit:
                progress.stop_chat(chat_id, "⏹ 已停止。")
            return "⏹ 已停止。" if hit else "现在没有正在回答的内容。"
    except Exception as exc:
        bot.lark.logger.warning("停止口令处理失败: %s", exc)
    try:
        text = _fix_typo(text)
        mapped = _plain_to_command(text)
        if mapped:
            text = mapped
        raw = (text or "").strip().lower().lstrip("/")
        # 资源结果翻页：/翻 下一页、/回 上一页
        _mp = _PAGE_RE.match((text or "").strip())
        if _mp:
            from app import fmhy

            _st = _PAGE_STATE.get(chat_id) or {}
            if not _st.get("q"):
                return "还没有结果可翻。先发「/找 电影」「/找 动漫」这类，再用 /翻 往后翻。"
            _step = -1 if _mp.group(1).lower() in ("回", "上页", "上一页", "prev") else 1
            _want = _st.get("page", 1) + _step
            _txt, _pages = fmhy.answer_page(_st["q"], 5, _want)
            _cur = min(max(1, _want), max(1, _pages))
            _PAGE_STATE[chat_id] = {"q": _st["q"], "page": _cur, "pages": _pages}
            return _txt
        # 办公导出：Word / PPT
        _kind = _office_kind(text)
        if _kind:
            from app import office

            return office.export(chat_id, _kind)
        # 导出表格：把上一条回答里的 Markdown 表格变成 xlsx 发过来
        if raw in ("export", "导出表格") or _is_export(text):
            from app import tables

            return tables.export_last(chat_id)
        # —— 悬浮菜单入口：飞书机器人菜单只能把按钮名当消息发过来，这里认中文——
        if raw in ("panel", "面板", "控制台", "console"):
            return "控制台已发送。" if _send_panel(chat_id) else "面板发送失败，请看日志。"
        if raw in ("换模型", "模型", "model", "能力", "路由", "能力路由", "模型分工", "谁能干什么", "你能干什么"):
            ok = _send_json_card(chat_id, card.build_model_card(chat_id))
            return "能力路由卡已发送。" if ok else "模型卡片发送失败，请看日志。"
        if raw in ("联网", "联网搜索", "搜索开关"):
            ok = _send_json_card(chat_id, card.build_search_card(chat_id))
            return "联网开关已发送，点一下就行。" if ok else "联网卡片发送失败，请看日志。"
        # 菜单「画图」：直接给一张能换通道的卡
        if raw in ("画图", "绘图", "生图", "画画", "画一张", "draw"):
            ok = _send_json_card(chat_id, card.build_draw_card(chat_id))
            return "画图通道在这，点一下就能换。" if ok else "画图卡片发送失败，请看日志。"
        # 菜单「视频」：讲清两种用法（图生视频最稳）
        if raw in ("视频", "生视频", "做视频", "视频生成", "video"):
            ok = _send_json_card(chat_id, card.build_video_card())
            return "视频用法在这。" if ok else "视频卡片发送失败，请看日志。"
        # 菜单「状态」：一条消息同时给云机状态和各家余额，不开卡
        if raw in ("状态", "云机", "机器", "机器状态", "运行状态", "status"):
            from app import stat

            # 状态里先把「当前模式」放最上面：用户发「当前状态」常常是想确认
            # 自己刚才切没切成功，不能只回云机内存和余额。
            try:
                _mode_line = next(
                    (line for line in commands._cmd_status(chat_id).splitlines() if line.startswith("模式：")),
                    "",
                )
                _mid_cur = commands.current_model_id(chat_id)
                _m_short = card._MODEL_SHORT.get(_mid_cur, commands._label(_mid_cur))
                _net_txt = "开" if store.get(chat_id).get("search") else "关"
                _state_bits = f"模型：{_m_short}｜联网：{_net_txt}"
                if _mode_line:
                    _mode_line = _mode_line + "｜" + _state_bits
                else:
                    _mode_line = _state_bits
            except Exception:
                _mode_line = ""
            _body = stat.brief(chat_id)
            return (_mode_line + "\n" + _body) if _mode_line else _body
        # 智谱余额对账：后台看一眼真实余额，发「校准 8.64」就把记账拉回正轨
        _cal = re.match(r"^(?:校准|对账|智谱对账)[\s:：]*([0-9]+(?:\.[0-9]+)?)\s*$", raw)
        if _cal:
            from app import imgquota

            _s = imgquota.calibrate_zp(float(_cal.group(1)))
            return f"对好了：智谱剩 {_s['zp_left']:.2f} 元（今天快档 {_s['zp4_imgs']} 张）。"
        # 只想看钱：直接问"余量/余额/还剩多少"
        if raw in ("余量", "余额", "充值", "wallet", "balance", "还剩多少"):
            from app import wallet

            return wallet.one_line(chat_id)
        # 中文导航：中文圈的资源目录站
        if _NAV_RE.match((text or "").strip()):
            from app import nav

            return nav.answer()
        # 找软件：给国内软件站的文章页
        if raw in ("down", "下", "下载", "下软件", "下载软件", "软件下载", "找软件"):
            return "发「/下 软件名」，比如：/下 Photoshop、/下 剪映、/下 WinRAR。"
        _md = _DOWN_RE.match((text or "").strip())
        if _md:
            from app import soft

            _q = _md.group(1).strip(" ：:，,。")
            if _q:
                return soft.answer(_q)
        # 在线看：给免费影视站的搜索/播放页，不用下载
        _mw = _WATCH_RE.match((text or "").strip())
        if _mw:
            from app import watch

            _q = _mw.group(1).strip(" ：:，,。")
            if _q:
                from app import fmhy as _fm

                if _fm.looks_software(_q) and not _fm.is_type_query(_q):
                    return f"「{_q}」看起来是软件，不是片子。下软件发：/下 {_q}"
                try:
                    from app import tasks as _tasks

                    _tasks.remember_resource_query(chat_id, _q)
                except Exception:
                    pass
                return watch.answer(_q)
        # 磁力直搜：/种 沙丘
        _mm = _MAG_RE.match((text or "").strip())
        if _mm:
            from app import magnet

            _q = _mm.group(1).strip(" ：:，,。")
            if _q:
                return magnet.answer(_q, 5)
        # 资源站检索：/找 沙丘、找资源 动漫、去哪看 4K 电影
        _m = _FIND_RE.match((text or "").strip())
        if not _m:
            _m = _FIND_MEDIA.match((text or "").strip())
        if not _m and (store.get(chat_id).get("mode") or "normal") == "res":
            _m = _FIND_TYPED.match((text or "").strip())
        if _m:
            from app import fmhy

            # "帮我找 4K 电影"→ 类型词也要留着，不然只剩"几个好看的"
            q = " ".join(g for g in _m.groups() if g).strip(" ：:，,。")
            if q:
                # 「/找 电影 2」直接跳第 2 页
                _pg = 1
                _mh = _re.match(r"^(.*\S)\s+(\d{1,2})$", q)
                if _mh and int(_mh.group(2)) <= 30:
                    q, _pg = _mh.group(1), int(_mh.group(2))
                _txt, _pages = fmhy.answer_page(q, 5, _pg)
                _cur = min(max(1, _pg), max(1, _pages))
                _PAGE_STATE[chat_id] = {"q": q, "page": _cur, "pages": _pages}
                return _txt
        reply = commands.handle(chat_id, text)
    except Exception as exc:  # 扩展层出错绝不影响主流程
        bot.lark.logger.error("扩展指令处理异常，回退原逻辑: %s", exc)
        reply = None
    if reply is not None:
        return reply
    return _original_command(chat_id, text)


bot.handle_builtin_command = _patched_command

# ---- 2. 会话上下文绑定 ----
_original_handle = bot.handle_message

# 飞书事件有重推机制：模型一慢（几十秒），同一条消息会被再推 1-3 次。
# 不去重的话，同一个问题会被回答多次，对话历史里也会塞进重复的问答，后面对话就"前言不搭后语"。
_seen: dict = {}
_seen_lock = threading.Lock()

# 「记住：xxx」这种明确指令直接落记忆库
_MEM_CMD = _re.compile(r"^(记住|记一下|帮我记住|你要记住)[：:，,\s]+(.{2,300})$")

# 中文口语口令：整句正好是"换模型"/"关联网"才当指令，
# 带问号、带别的内容（"换模型和换手机哪个贵"）一律交回模型正常聊。
_PLAIN_MAP = {
    "面板": "/panel", "控制台": "/panel", "设置": "/panel",
    "打开面板": "/panel", "打开控制台": "/panel", "打开设置": "/panel",
    "换模型": "/model", "切模型": "/model", "换个模型": "/model", "切换模型": "/model",
    "画风": "/style", "换画风": "/style", "画风设置": "/style", "选画风": "/style",
    "思考模式": "/mode think", "深度模式": "/mode think", "用思考模式": "/mode think",
    "多模型协同": "/mode collab", "协同模式": "/mode collab", "多模型": "/mode collab", "协作模式": "/mode collab",
    "速度模式": "/mode fast", "快速模式": "/mode fast",
    "关闭模式": "/mode off", "正常模式": "/mode off", "模式关闭": "/mode off",
    "能力路由": "/model", "模型分工": "/model", "用什么模型": "/model",
    "你能干什么": "/help", "你能做什么": "/help", "你会做什么": "/help", "能干什么": "/help",
    "帮我换模型": "/model", "模型列表": "/model", "有哪些模型": "/model", "都有什么模型": "/model",
    "联网": "/search", "开联网": "/search on", "打开联网": "/search on", "联网开": "/search on",
    "关联网": "/search off", "关闭联网": "/search off", "联网关": "/search off", "关闭搜索": "/search off", "关搜索": "/search off",
    "现在的状态": "/status", "什么状态": "/status", "当前状态": "/status", "状态": "/status", "运行状态": "/status", "机器人状态": "/status",
    "现在状态": "/status", "你的状态": "/status", "状态怎么样": "/status", "状态如何": "/status",
    "你现在的状态": "/status", "你现在的状态怎么样": "/status", "目前状态": "/status",
    "云机状态": "/status", "服务器状态": "/status", "机器状态": "/status",
    "查看状态": "/status", "看一下状态": "/status", "查看一下状态": "/status", "当前状态怎么样": "/status",
    "普通模式": "/mode off", "标准模式": "/mode off", "默认模式": "/mode off",
    "普通聊天": "/mode off", "正常聊天": "/mode off", "回到普通聊天": "/mode off",
    "当前模式": "/mode", "现在的模式": "/mode", "我现在的模式": "/mode",
    "什么模式": "/mode", "是什么模式": "/mode", "当前是什么模式": "/mode", "现在是什么模式": "/mode",
    "我现在是什么模式": "/mode", "模式是什么": "/mode", "我的模式是什么": "/mode",
    "我是什么模式": "/mode", "我用的是什么模式": "/mode", "现在用的什么模式": "/mode",
    "深度思考": "/mode think", "深层思考": "/mode think", "深度思考模式": "/mode think", "深层思考模式": "/mode think",
    "用量": "/usage", "花了多少token": "/usage", "用了多少token": "/usage", "花了多少令牌": "/usage",
    "资源导航": "/nav", "中文导航": "/nav", "导航站": "/nav",
    "下软件": "/down", "下载软件": "/down", "找软件": "/down",
    "翻页": "/翻", "下一页": "/翻", "下页": "/翻",
    "上一页": "/回", "上页": "/回", "回上一页": "/回",
    "资源模式": "/mode res", "切到资源": "/mode res", "资源搜索模式": "/mode res",
    "资源检索": "/mode res", "资源检索模式": "/mode res", "资源搜索": "/mode res",
    "退出资源": "/mode off", "退出资源模式": "/mode off", "不找了": "/mode off",
    "状态面板": "/panel", "余额": "/wallet", "怎么出视频": "/video",
    "帮助": "/help", "你会什么": "/help", "怎么用": "/help", "有什么指令": "/help",
    "指令": "/help", "指令列表": "/help",
    "记忆": "/memory", "你记得什么": "/memory", "你记住了什么": "/memory", "记忆列表": "/memory",
    "清空记忆": "/memory clear", "忘掉所有": "/memory clear", "把记忆清空": "/memory clear",
    "清空对话": "/clear", "重新开始": "/clear", "重置对话": "/clear",
    "清空上下文": "/clear", "清空历史": "/clear", "清空聊天记录": "/clear",
    "忘掉之前的对话": "/clear", "新对话": "/clear", "开新对话": "/clear",
    "重新聊": "/clear", "从头开始": "/clear",
}


_EXPORT_WORD = _re.compile(r"(导出|导成|下载|存成|转成)")


_OFFICE_VERB = _re.compile(r"(导出|转成|做成|做个|做成一份|生成|整理成|存成|做一份|来一份|整成|搞成)")


_TYPO = {
    "表哥": "表格", "表各": "表格", "报格": "表格",
    "导初": "导出", "左成": "做成", "算成": "做成",
    "文当": "文档", "演视": "演示", "幻灯篇": "幻灯片",
}


def _fix_typo(text: str) -> str:
    """短句里的常见错别字先纠一下，长句不动。"""
    t = str(text or "")
    if len(t) > 20 or "?" in t or "？" in t:
        return t
    for k, v in _TYPO.items():
        t = t.replace(k, v)
    return t


def _office_kind(text: str):
    """「导出Word」「把这段做成PPT」这类短句 → "word"/"ppt"，其余返回 None。"""
    t = (text or "").strip()
    if not t or len(t) > 20 or "?" in t or "？" in t:
        return None
    low = t.lower().lstrip("/")
    verb = bool(_OFFICE_VERB.search(t))
    if _re.search(r"(word|docx)", low) or _re.search(r"(文档|公文)", t):
        if verb or low in ("word", "docx"):
            return "word"
    if _re.search(r"(ppt|pptx|幻灯片|演示文稿)", low):
        if verb or low in ("ppt", "pptx"):
            return "ppt"
    return None


def _is_export(text: str) -> bool:
    """「导出表格」「把这个导成excel」这种短句才认；带问号、长句一律还给模型。"""
    t = (text or "").strip()
    if not t or len(t) > 20 or "?" in t or "？" in t:
        return False
    return bool(_EXPORT_WORD.search(t)) and bool(_re.search(r"(excel|xlsx|csv|表格)", t, _re.I))


_MODE_BASE = {
    "资源": "res", "资源搜索": "res", "资源检索": "res", "资源站": "res",
    "思考": "think", "深度思考": "think", "深层思考": "think", "深度": "think",
    "协同": "collab", "多模型": "collab", "多模型协同": "collab",
    "速度": "fast", "快速": "fast",
    "普通": "normal", "正常": "normal", "标准": "normal", "默认": "normal", "关闭": "normal",
}
_MODE_PREFIX = _re.compile(r"^(?:切换到|切换成|转换成|转换到|转为|转回|转成|换到|换成|换回|改用|换用|切到|切成|切回|改到|改成|进入|回到|返回|开启|打开|退出|关闭|关掉|切换|转换|用|换|切|改|回|变成)(?:到|为|成)?")
_MODE_EXIT_PREFIX = ("退出", "关闭", "关掉", "关了")
# 「资源站的检索功能你能帮我打开吗？」这类长口语也要认，别被 12 字长度上限挡住。
_RES_MODE_OPEN = _re.compile(
    r"(?:(?:资源站?(?:的)?(?:检索|搜索)|资源(?:检索|搜索|模式)).{0,18}?"
    r"(?:打开|开启|启用|进入|切到|切换到|切换|用一下|开一下|开开|开)"
    r"|(?:打开|开启|启用|进入|切到|切换到|切换|开一下|开开|开)"
    r".{0,18}?(?:资源站?(?:的)?(?:检索|搜索)|资源(?:检索|搜索|模式)))"
)
_RES_MODE_CLOSE = _re.compile(
    r"(?:(?:关闭|关掉|退出|停用|不用).{0,12}?(?:资源站?(?:的)?(?:检索|搜索)|资源(?:检索|搜索|模式))"
    r"|(?:资源站?(?:的)?(?:检索|搜索)|资源(?:检索|搜索|模式)).{0,12}?(?:关闭|关掉|退出|停用))"
)

# 自然口语的确定性前置指令（参考 Claude Code PreToolUse 钩子：该拦的明确动作不交给模型猜）：
# 「把模式改成普通」「把联网关掉」「用kimi」「换一个模型」「不想用资源模式了」。
_POLITE_HEAD = r"(?:(?:帮我|帮忙|给我|请|麻烦你?|我想|我要|能不能|能否|可以|可不可以|行不行|好不好)\s*)*"
_MODE_SET_VERB = _re.compile(
    r"^(?:把|将)?(?:模式|聊天模式|当前模式)\s*"
    r"(?:改成|改回|改成用|换成|换为|换回|切换成|切换到|切到|切成|切回|调成|调到|设为|设置成|设置|变为|变成)"
    r"\s*(.+?)\s*(?:模式)?\s*(?:聊天|聊|对话|回答|回复|说话)?\s*(?:吧|呗|啊|呀|哈)?[。！!~～]*$"
)
_MODE_TOGGLE_ON = _re.compile(
    rf"^{_POLITE_HEAD}(?:把|将)?\s*(资源搜索|资源检索|资源站?|资源|深度思考|思考|多模型协同|协同|速度|快速)模式\s*"
    r"(?:打开|开启|启用|开一下|开开|开)(?:一下|吧|呗)?[。！!~～]*$"
)
_MODE_TOGGLE_OFF = _re.compile(
    rf"^{_POLITE_HEAD}(?:把|将)?\s*(资源搜索|资源检索|资源站?|资源|深度思考|思考|多模型协同|协同|速度|快速)模式\s*"
    r"(?:关掉|关闭|关了|停用|停掉|关一下|关)(?:一下|吧|呗)?[。！!~～]*$"
)
_MODE_NO_WANT = _re.compile(
    r"^(?:我)?(?:不想|不要|不再|不打算|别|不用)(?:再)?(?:用|使用|开|开启)?\s*(.+?)\s*模式(?:了|啦|吧)?[。！!~～]*$"
)
_NET_OPEN_CMD = _re.compile(
    rf"^{_POLITE_HEAD}(?:(?:把|将)?(?:联网搜索|联网|搜索)(?:功能)?\s*(?:打开|开启|启用|开(?:了|一下|起来|着)?)"
    rf"|(?:打开|开启|启用|开通|开(?:一下)?)\s*(?:联网搜索|联网|搜索)(?:功能)?)"
    r"\s*(?:吧|呗|一下)?[吗呢吧啊呀了]?[。！!~～]*$"
)
_NET_CLOSE_CMD = _re.compile(
    rf"^{_POLITE_HEAD}(?:(?:把|将)?(?:联网搜索|联网|搜索)(?:功能)?\s*(?:关掉|关闭|关了|关一下|关(?:了)?|停掉|停用|停了)"
    rf"|(?:关掉|关闭|关了|关一下|关|停掉|停用)\s*(?:联网搜索|联网|搜索)(?:功能)?"
    rf"|(?:不用|不想|不要|别)(?:再)?(?:用|开|打开)?\s*(?:联网搜索|联网|搜索)(?:功能)?(?:了|啦)?)"
    r"\s*[吧呢啊呀]?[。！!~～]*$"
)
_MODEL_LIST_CMD = _re.compile(
    rf"^{_POLITE_HEAD}(?:换|换个|换一个|换下|再换一个|看看|看下|查看|选|选个)(?:一个|个)?\s*[^，。,.!?？\s]{{0,8}}\s*模型(?:列表|吧|呗|看看)?[。！!~～]*$"
)
_MODEL_USE_CMD = _re.compile(
    rf"^{_POLITE_HEAD}(?:(?:把|将)?模型\s*(?:换成|改到|改为|切到|切换成|切换|调到)\s*|(?:用|换成|换到|换个|换|切到|切成|切换成|切换到|切换|改用|改成|调成)\s*)"
    r"([A-Za-z0-9][A-Za-z0-9._-]{1,30}|深度求索|月之暗面|破甲(?:DS)?(?:[-\s]?(?:Pro|Flash))?|破甲)"
    r"\s*(?:模型|通道|模式)?\s*(?:吧|呗|聊天|聊|对话|回答)?[。！!~～]*$",
    _re.I,
)
# 状态类自然问句：机器人得知道自己当前的模式/联网/模型，别让模型猜。
_NET_STATUS_ASK = _re.compile(
    rf"^{_POLITE_HEAD}(?:请问\s*)?(?:(?:现在|目前|当前)\s*)?(?:联网搜索|联网|搜索)(?:功能)?\s*(?:现在|目前|当前)?\s*"
    r"(?:(?:开关)?\s*(?:状态|什么状态|啥状态|怎么样|如何)|开关|开着|开了|关着|关了|开没开|开了没|开了没有|关了没|关了吗|开着的?|关着的?|打开了吗|关闭了吗)"
    r"\s*(?:吗|么|呢|没有)?[。！!~～？?]*$"
)
_MODEL_STATUS_ASK = _re.compile(
    rf"^{_POLITE_HEAD}(?:请问\s*)?(?:(?:现在|目前|当前)\s*)?"
    r"(?:(?:我|你|机器人)?\s*(?:现在|目前|当前)?\s*(?:用的|使用的是?|在用)?\s*(?:是|的是)?\s*(?:什么|哪个|啥)\s*模型"
    r"|(?:当前|现在|目前)的?\s*模型\s*(?:是什么|是哪个|是啥|叫什么|叫啥名|叫什么名字))"
    r"\s*(?:啊|呀|呢|吗|来着)?[。！!~～？?]*$"
)
_NET_HELP_ASK = _re.compile(
    r"^(?:请问\s*)?(?:(?:联网搜索|联网|搜索)(?:功能)?\s*(?:怎么|如何|怎样)\s*(?:打开|开启|开|关闭|关|用)"
    r"|(?:怎么|如何|怎样)\s*(?:打开|开启|开|关闭|关)\s*(?:联网搜索|联网|搜索)(?:功能)?)[。！!~～？?]*$"
)


def _norm_model_target(token: str) -> str:
    """把「用kimi / 换成GPT系 / 用破甲flash」里的模型名归一到档案 id。"""
    s = (token or "").strip().lower().replace(" ", "-")
    if not s:
        return ""
    if "破甲" in s:
        return "deepseek-jb-flash" if "flash" in s else "deepseek-jb-pro"
    if s in ("深度求索", "deepseek", "deepseek-chat"):
        return "deepseek"
    if s.startswith("deepseek"):
        if "flash" in s:
            return "deepseek-jb-flash"
        if "pro" in s or "-jb" in s:
            return "deepseek-jb-pro"
        return "deepseek"
    if s in ("ginka", "gpt", "gpt系") or s.startswith("ginka") or s.startswith("gpt"):
        return "ginka"
    if s in ("kimi", "kimi-k3", "月之暗面") or s.startswith("kimi"):
        return "kimi"
    return ""


def _plain_hook_command(raw: str) -> str | None:
    """先于模糊资源/模型猜测的确定性自然语言指令；不像指令返回 None。"""
    t = (raw or "").strip()
    if not t or len(t) > 40 or _CMD_CONCEPT_ASK.search(t) or _MONEY_TOPIC.search(t):
        return None
    m = _MODE_SET_VERB.match(t)
    if m:
        body = _re.sub(r"(?:模式|聊天|对话|回答|回复|说话)$", "", m.group(1).strip()).strip()
        base = _MODE_BASE.get(body)
        if base:
            return "/mode " + base
    m = _MODE_TOGGLE_ON.match(t)
    if m:
        base = _MODE_BASE.get(m.group(1)) or ("res" if str(m.group(1)).startswith("资源") else "")
        if base:
            return "/mode " + base
    if _MODE_TOGGLE_OFF.match(t):
        return "/mode off"
    m = _MODE_NO_WANT.match(t)
    if m:
        body = _re.sub(r"(?:模式|聊天|对话)$", "", m.group(1).strip()).strip()
        if body in _MODE_BASE:
            return "/mode off"
    if _NET_CLOSE_CMD.match(t):
        return "/search off"
    if _NET_OPEN_CMD.match(t):
        return "/search on"
    if _MODEL_LIST_CMD.match(t):
        return "/model"
    m = _MODEL_USE_CMD.match(t)
    if m:
        target = _norm_model_target(m.group(1))
        if target:
            return "/model " + target
    return None


def _mode_plain_command(text: str) -> str | None:
    """「普通模式 / 切换到普通模式 / 退出资源模式」统一翻成 /mode。"""
    t = (text or "").strip()
    if t in ("模式", "切换模式", "转换模式", "换模式", "换个模式", "切模式", "模式切换", "模式设置"):
        return "/mode"
    t = _re.sub(r"(?:聊天|聊|对话|回答|回复|说话)$", "", t).strip()
    body = t
    has_suffix = body.endswith("模式")
    if has_suffix:
        body = body[:-2].strip()
    pre = ""
    m = _MODE_PREFIX.match(body)
    if m:
        pre = m.group(0)
        body = body[m.end():].strip()
    if not has_suffix and not m:
        return None
    body = _re.sub(r"^(?:一下|下)\s*", "", body).strip()
    base = _MODE_BASE.get(body.replace("模式", "").strip())
    if pre in _MODE_EXIT_PREFIX:
        # 「关闭电脑 / 退出登录」不是模式指令；只有「关闭」「关闭资源模式」这种
        # 空正文或正文是已知模式时才切普通，别把所有“关闭X”都吃掉。
        return "/mode off" if (not body or base) else None
    return "/mode " + base if base else None


_MONEY_ASK = _re.compile(
    r"(?:余额|余量|充值|wallet|balance|"
    r"(?:还)?剩(?:多少|几)(?:块|元|钱)|还有(?:多少|几)(?:块|元|钱))",
    _re.I,
)
_USAGE_ASK = _re.compile(
    r"(?:token|令牌|模型用量|接口用量|API\s*用量|调用用量|"
    r"(?:使用|用|花)了(?:多少|几).{0,6}(?:token|令牌)|token\s*(?:用了|用了多少|花了)|"
    r"^(?:请|帮我|麻烦)?(?:查|看)(?:一下|看)?(?:今天|本会话|我的)?(?:token|令牌|用量)[？?。\s]*$)",
    _re.I,
)
_CMD_CONCEPT_ASK = _re.compile(r"(?:怎么|如何|为什么|什么意思|是什么|区别|原理|教程|哪家|哪个)")
_MONEY_TOPIC = _re.compile(r"(?:余额宝|理财|基金|收益|利息|股票|存款|银行卡|贷款|信用卡)")


def _plain_to_command(text: str):
    """把口语指令翻成斜杠命令；不像指令就返回 None。"""
    raw = (text or "").strip()
    if not raw:
        return None
    # “看一下我还剩几块钱 / 我说是查一下余额用量”这类自然说法直接进钱包/用量，
    # 别等到分流 Agent 判了 other 后又掉进资源模糊搜索白等几秒。
    if len(raw) <= 60 and not _CMD_CONCEPT_ASK.search(raw) and not _MONEY_TOPIC.search(raw):
        if _MONEY_ASK.search(raw):
            return "/wallet"
        if _USAGE_ASK.search(raw):
            return "/usage"
    # 状态类问句优先级高于通用概念问答：问的是机器人自己的开关/模型，不是知识题。
    if len(raw) <= 40:
        if _NET_STATUS_ASK.match(raw) or _NET_HELP_ASK.match(raw):
            return "/search"
        if _MODEL_STATUS_ASK.match(raw):
            return "/status"
    _hook = _plain_hook_command(raw)
    if _hook:
        return _hook
    if _RES_MODE_OPEN.search(raw):
        return "/mode res"
    if _RES_MODE_CLOSE.search(raw):
        return "/mode off"
    # 先认原句（“现在的状态”“关掉资源模式”这类不能被剥客气话剥坏）
    t0 = raw.rstrip("。！!~～，,、？? ")
    t0 = _re.sub(r"[吧呢啊哈呀]$", "", t0).strip()
    if 0 < len(t0) <= 12:
        mapped = _PLAIN_MAP.get(t0) or _mode_plain_command(t0)
        if mapped:
            return mapped
    # 再剥「帮我 / 请 / 麻烦 / 我现在 / 能不能」这类客气话，别让“帮我切回普通模式”漏掉
    t = _re.sub(r"^(?:(?:帮我|帮忙|给我|请|麻烦你?|我想|想要|我要|我现在|现在|你现在|能不能|可以|想|那|那就|那先|就|先)\s*)+", "", raw).strip()
    t = t.rstrip("。！!~～，,、？? ")
    t = _re.sub(r"[吧呢啊哈呀]$", "", t).strip()
    if len(t) > 12:
        return None
    mapped = _PLAIN_MAP.get(t)
    if mapped:
        return mapped
    return _mode_plain_command(t)


def _clear_menu_pending(data, res: bool = False):
    """执行了别的指令/任务后，清掉菜单的一次性待用，免得隔一轮把“谢谢”当画面描述。"""
    try:
        oid = getattr(getattr(getattr(data.event, "sender", None), "sender_id", None), "open_id", "") or ""
        if not oid:
            return
        from app import menu as _menu

        _menu.pop_pending(oid)
        if res:
            _menu.pop_res_pending(oid)
    except Exception as exc:
        bot.lark.logger.info("清理菜单待用失败: %s", exc)


# 消息处理线程池：不同会话并发，同一会话串行（对话顺序不能乱）
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix="msg")
_chat_locks: dict = {}
_chat_locks_guard = threading.Lock()


def _is_duplicate(message_id: str) -> bool:
    if not message_id:
        return False
    with _seen_lock:
        if message_id in _seen:
            return True
        _seen[message_id] = len(_seen)
        if len(_seen) > 400:  # 只留最近 400 条，防止无限增长
            for old in sorted(_seen, key=_seen.get)[:200]:
                _seen.pop(old, None)
    return False


def _patched_handle(data):
    # 飞书 ws 的 handler 是在 asyncio 事件循环里同步调用的：在这儿等模型几秒到几十秒，
    # 会同时堵住心跳、后续消息和卡片按钮，飞书还会因为 ACK 慢而重推同一条消息。
    # 所以立刻返回（ACK 秒回），真正的处理丢线程池；同一会话加锁串行，保证对话顺序。
    try:
        chat_id = data.event.message.chat_id
    except Exception:
        chat_id = ""
    try:
        _POOL.submit(_handle_in_thread, data, chat_id)
    except Exception as exc:  # 线程池满了也不能把事件吞了
        bot.lark.logger.error("投递处理线程失败，改同步处理: %s", exc)
        _handle_in_thread(data, chat_id)


def _fast_handle_stop(data, chat_id: str) -> bool:
    """「停」不排在慢任务后面等锁：立刻打断旧回合并回复。

    参考 MCP 取消语义：协作取消，服务端可稍后才停；客户端立即确认，
    旧回合之后迟到的回复由 _patched_reply 的 ctl.stopped 检查吞掉。
    """
    try:
        msg = getattr(getattr(data, "event", None), "message", None)
        if getattr(msg, "message_type", "") not in ("text", "post"):
            return False
        text = bot.clean_text(msg.content, msg.chat_type, msg.message_type) or ""
        if not _is_stop_word(text):
            return False
    except Exception:
        return False
    mid = getattr(msg, "message_id", "") or ""
    if _is_duplicate(mid):
        bot.lark.logger.info("重复投递的停止口令，已忽略 message_id=%s", mid)
        return True
    hit = ctl.stop_now(chat_id)
    if hit:
        try:
            progress.stop_chat(chat_id, "⏹ 已停止。")
        except Exception:
            pass
    reply = "⏹ 已停止。" if hit else "现在没有正在回答的内容。"
    try:
        bot.reply_text(mid, reply)
    except Exception as exc:
        bot.lark.logger.warning("停止口令回复失败: %s", exc)
    try:
        _clear_menu_pending(data, res=True)
    except Exception:
        pass
    bot.lark.logger.info("停止口令快速处理 hit=%s", hit)
    return True


def _ensure_alive(chat_id: str) -> None:
    """被新消息/停打断后尽快退出 _handle_sync，别继续跑后续分流/网络。"""
    if chat_id and ctl.stopped(chat_id):
        raise ctl.Interrupted()


def _agent_preface_answer(chat_id: str, mid: str, question: str) -> bool:
    """复合请求先回答附带问题，再继续执行画图/视频/办公任务。

    参考 Agent handoff 的 input_filter：知识问题交给普通聊天链路，干净的 query 交给执行器，
    两边各拿各的上下文，避免把“生成一张图片”喂给聊天模型后它回“我画不了图”。
    """
    q = str(question or "").strip()
    if not chat_id or not mid or not q:
        return False
    try:
        ans = bot.ask_llm(chat_id, q)
    except ctl.Interrupted:
        raise
    except Exception as exc:
        bot.lark.logger.warning("附带问题先回答失败（继续任务）: %s", exc)
        return False
    if not ans or not str(ans).strip() or str(ans).lstrip().startswith("⚠️"):
        bot.lark.logger.warning("附带问题先回答没拿到有效答案（继续任务）: %s", str(ans or "")[:80])
        return False
    try:
        bot.reply_text(mid, ans)
    except ctl.Interrupted:
        raise
    except Exception as exc:
        bot.lark.logger.warning("附带问题回答发送失败（继续任务）: %s", exc)
        return False
    bot.lark.logger.info("复合请求：先回答附带问题 %s", q[:40])
    return True


_MSG_CHAT: dict = {}
_MSG_CHAT_LOCK = threading.Lock()


def _bind_message_chat(message_id: str, chat_id: str) -> None:
    if not message_id or not chat_id:
        return
    with _MSG_CHAT_LOCK:
        _MSG_CHAT[message_id] = chat_id
        if len(_MSG_CHAT) > 600:
            for old_mid in list(_MSG_CHAT)[:300]:
                _MSG_CHAT.pop(old_mid, None)


def _chat_for_message(message_id: str) -> str:
    if not message_id:
        return ""
    with _MSG_CHAT_LOCK:
        return _MSG_CHAT.get(message_id, "")


def _unbind_message_chat(message_id: str) -> None:
    if not message_id:
        return
    with _MSG_CHAT_LOCK:
        _MSG_CHAT.pop(message_id, None)


def _handle_in_thread(data, chat_id: str) -> None:
    lock = None
    ev = None
    try:
        # 新消息一到就先打断上一条正在思考的回答，再去排队拿锁
        _in_mid = getattr(getattr(getattr(data, "event", None), "message", None), "message_id", "") or ""
        if chat_id:
            ev = ctl.begin(chat_id)
            _bind_message_chat(_in_mid, chat_id)
            if _fast_handle_stop(data, chat_id):
                return
        with _chat_locks_guard:
            lock = _chat_locks.get(chat_id)
            if lock is None:
                lock = threading.Lock()
                _chat_locks[chat_id] = lock
        with lock:
            if ev is not None and ev.is_set():
                bot.lark.logger.info("这条消息在排队时已被更新的消息取代，忽略")
                return
            _t0 = time.time()
            try:
                _handle_sync(data)
            finally:
                # 端到端耗时进日志（不算进度卡动画），排查"怎么变慢了"就靠它
                _dt = time.time() - _t0
                if _dt >= 1.0:
                    bot.lark.logger.info("本条总耗时 %.1fs chat=%s", _dt, chat_id)
    except ctl.Interrupted:
        # 旧进度卡已在 _handle_sync 的 finally -> progress.drop() 里撤回；
        # 这里不能再 stop_chat(chat_id)：锁已释放，新消息可能已经开始，
        # 会误把新消息刚建的进度卡改成“已停止”。
        bot.lark.logger.info("回答被打断，已收尾 chat=%s", chat_id)
    except Exception as exc:  # 任何异常都不能让线程池静默吞掉
        bot.lark.logger.error("消息处理线程异常 chat=%s: %s", chat_id, exc)
    finally:
        _unbind_message_chat(locals().get("_in_mid", ""))
        if chat_id and ev is not None:
            ctl.end(chat_id, ev)


def _trim_topic_for_chat(chat_id: str, data) -> None:
    """只在真正走聊天模型前做话题清理；任务/资源/画图消息不参与，免得把旧聊天剪没。"""
    try:
        msg = getattr(getattr(data, "event", None), "message", None)
        mt = getattr(msg, "message_type", "")
        if mt in ("text", "post"):
            txt = (bot.clean_text(msg.content, msg.chat_type, mt) or "").strip()
            if txt and not txt.startswith("/") and not _plain_to_command(txt):
                topic.maybe_trim(chat_id, txt)
    except Exception as exc:
        bot.lark.logger.warning("话题清理失败（不影响回答）: %s", exc)


def _handle_sync(data):
    chat_id = ""
    try:
        chat_id = data.event.message.chat_id
        router.bind_chat(chat_id)
        housekeeper.touch(chat_id)
        try:
            convs.remember_user(chat_id, data.event.sender.sender_id.open_id or "")
        except Exception:
            pass
    except Exception as exc:
        bot.lark.logger.warning("绑定会话上下文失败（不影响回复）: %s", exc)
    mid = getattr(getattr(data.event, "message", None), "message_id", "") or ""
    if _is_duplicate(mid):
        bot.lark.logger.info("重复投递，已忽略 message_id=%s", mid)
        return
    # 记下会话里最后一张图（只存引用不下载），供之后「把这张图做成视频」认领；
    # 如果前面刚说过「让它跳起舞来」但图还没到，图一到就直接出片（返回 True 就跳过图片理解）
    try:
        if video.remember(data):
            return
    except Exception as exc:
        bot.lark.logger.warning("视频图分流失败（照常回复）: %s", exc)
    # 指令必须先于资源/办公/画图闸门处理：否则在资源模式下发「普通模式」会被
    # 资源搜索吃掉，在普通模式下发「普通模式」会被裸片名模糊搜索吃掉。
    try:
        _mtype_cmd = getattr(data.event.message, "message_type", "")
        if _mtype_cmd in ("text", "post"):
            _txt_cmd = (bot.clean_text(data.event.message.content, data.event.message.chat_type, _mtype_cmd) or "").strip()
            if _txt_cmd:
                # 只提前处理真指令：斜杠命令，或「普通模式 / 当前状态 / 模式」这类
                # 被 _plain_to_command 认出来的口语指令。办公/资源/画图请求不在这里拦。
                _is_cmd = (
                    _txt_cmd.startswith("/")
                    or bool(_plain_to_command(_txt_cmd))
                    or _is_stop_word(_txt_cmd)
                )
                if _is_cmd:
                    _cmd_reply = _patched_command(chat_id, _txt_cmd)
                    if _cmd_reply is not None:
                        bot.reply_text(mid, _cmd_reply)
                        # 指令也算“下一条”，把菜单的一次性待用都清掉，别让后面的聊天被搜走/画走
                        _clear_menu_pending(data, res=True)
                        bot.lark.logger.info("指令优先分流：%s", _txt_cmd[:40])
                        return
    except Exception as exc:
        bot.lark.logger.warning("前置指令分流失败，继续原流程: %s", exc)
    # 明确说「记住：xxx」直接写长期记忆，不进模型（省时，也不会被模型改写）
    try:
        mtype = getattr(data.event.message, "message_type", "")
        if mtype in ("text", "post"):
            txt = bot.clean_text(data.event.message.content, data.event.message.chat_type, mtype)
            mm = _MEM_CMD.match((txt or "").strip())
            if mm:
                ok = store.memory_add(chat_id, mm.group(2))
                bot.reply_text(mid, "记住了。" if ok else "这条已经记过了。")
                _clear_menu_pending(data)
                bot.lark.logger.info("记忆写入%s：%s", "成功" if ok else "重复", mm.group(2)[:40])
                return
    except Exception as exc:
        bot.lark.logger.warning("记忆写入失败（交给模型处理）: %s", exc)
    # 悬浮菜单「搜索资源」：只对下一条文本生效，直接查资源站，不切资源模式、不调模型。
    # 这样不会把后面的正常聊天也锁在 res 模式里；资源待用状态与「高相似出图」分开存。
    try:
        mtype0 = getattr(data.event.message, "message_type", "")
        if mtype0 in ("text", "post"):
            oid = getattr(getattr(getattr(data.event, "sender", None), "sender_id", None), "open_id", "") or ""
            from app import menu as _menu

            if _menu.pop_res_pending(oid):
                _txt0 = (bot.clean_text(data.event.message.content, data.event.message.chat_type, mtype0) or "").strip()
                if _txt0 and not _txt0.startswith("/") and not _plain_to_command(_txt0):
                    from app import tasks as _tasks

                    if _tasks.try_resource_query(mid, chat_id, _txt0, force=True):
                        bot.lark.logger.info("菜单搜索资源：一次性检索 %s", _txt0[:40])
                        return
                bot.reply_text(mid, "这次没搜到。发片名或软件名再试，例如：沙丘、Photoshop。")
                return
    except Exception as exc:
        bot.lark.logger.warning("菜单资源模式读取失败: %s", exc)
    # 思考进度卡：1.2 秒没答就先亮个"正在思考 + 已等秒数"，答完原地变答案
    prog = None
    try:
        prog = progress.begin(chat_id, mid)
    except Exception as exc:
        bot.lark.logger.warning("进度卡启动失败（照常回答）: %s", exc)
    try:
        _ensure_alive(chat_id)
        # 表格文件（xlsx/csv）先分流：读出来回摘要，并把数据带进对话历史
        try:
            _t0 = time.time()
            if tables.try_handle(data):
                _clear_menu_pending(data)
                return
            _dt = (time.time() - _t0) * 1000
            if _dt > 50:
                bot.lark.logger.info("分流 tables 耗时 %.0fms（没命中）", _dt)
        except Exception as exc:
            if getattr(getattr(data.event, "message", None), "message_type", "") == "file":
                bot.lark.logger.error("表格处理异常，不再交回模型: %s", exc)
                bot.reply_text(
                    getattr(data.event.message, "message_id", ""),
                    "⚠️ 这个表格处理时出错了，麻烦重发一次；错误已经记在日志里。",
                )
                return
            bot.lark.logger.warning("表格分流失败，交回原逻辑: %s", exc)
        _ensure_alive(chat_id)
        # 资源搜索模式：文本直接查资源站，零模型调用、零 token。
        # 统一走 tasks.try_resource_query，避免这里和任务闸门各维护一套搜索规则。
        try:
            _mt = getattr(getattr(data.event, "message", None), "message_type", "")
            if _mt in ("text", "post") and (store.get(chat_id).get("mode") or "normal") == "res":
                _t = (bot.clean_text(data.event.message.content, data.event.message.chat_type, _mt) or "").strip()
                if _t and not _t.startswith("/") and not _plain_to_command(_t):
                    from app import tasks as _tasks

                    if _tasks.try_resource_query(mid, chat_id, _t, force=True):
                        _clear_menu_pending(data)
                        bot.lark.logger.info("资源模式检索：%s", _t[:40])
                        return
        except Exception as exc:
            bot.lark.logger.warning("资源模式分流失败，交回模型: %s", exc)
        # 轻量前置分流 Agent：只对拿不准的自然语言做 chat / task 判断；
        # 明确指令、斜杠命令、菜单状态、确认词等都在上面的快路径或 should_route 里跳过了。
        _agent_route = None
        _txt_ag = ""
        try:
            _mt_ag = getattr(getattr(data.event, "message", None), "message_type", "")
            if _mt_ag == "text":
                _txt_ag = (bot.clean_text(data.event.message.content, data.event.message.chat_type, _mt_ag) or "").strip()
                _oid_ag = getattr(getattr(getattr(data.event, "sender", None), "sender_id", None), "open_id", "") or ""
                if _txt_ag:
                    from app import agent_router as _agent_router

                    _agent_route = _agent_router.route(chat_id, _txt_ag, _oid_ag)
        except Exception as exc:
            bot.lark.logger.warning("前置分流 Agent 失败，交回原规则: %s", exc)
        _ensure_alive(chat_id)
        _agent_intent = (_agent_route or {}).get("intent", "")
        _agent_type = (_agent_route or {}).get("task_type", "")
        _agent_query = str((_agent_route or {}).get("query") or "").strip()
        _agent_need_ref = (_agent_route or {}).get("need_web_ref")
        _agent_ref_mode = "none" if _agent_need_ref is False else ("web" if _agent_need_ref is True else "")
        _agent_answer_first = bool((_agent_route or {}).get("answer_first"))
        _agent_answer_query = str((_agent_route or {}).get("answer_query") or "").strip()
        if _agent_intent == "chat":
            bot.lark.logger.info("前置分流 Agent = chat，直接进聊天")
            _trim_topic_for_chat(chat_id, data)
            return _original_handle(data)
        # 复合请求（如“你知道项羽被困垓下的故事吗？生成一张这个图片”）：
        # 先回答知识问题，再继续画图/视频/办公/资源检索；资源模式本身仍在更前面纯本地检索，不进这里。
        if (
            _agent_intent == "task"
            and _agent_type in ("image", "video", "office", "resource")
            and _agent_answer_first
            and _agent_answer_query
        ):
            _ensure_alive(chat_id)
            _agent_preface_answer(chat_id, mid, _agent_answer_query)
            _ensure_alive(chat_id)
        # Agent 判成 other（例如余额/用量/状态这类口语）时，优先用归一化 query 再试一次指令映射，
        # 命中就直接回，别让它继续掉进资源模糊搜索。
        if _agent_intent == "task" and _agent_type == "other" and _agent_query:
            try:
                _ocmd = _plain_to_command(_agent_query)
                if _ocmd:
                    _oreply = _patched_command(chat_id, _ocmd)
                    if _oreply is not None:
                        bot.reply_text(mid, _oreply)
                        bot.lark.logger.info("Agent other 转指令：%s", _ocmd)
                        return
            except Exception as exc:
                bot.lark.logger.warning("Agent other 指令处理失败，交回原逻辑: %s", exc)
        # 办公任务闸门：做 PPT/Word/表格 这类「要文件」的请求先接住，
        # 别让模型用聊天口吻讲解「怎么做 PPT」。
        _ensure_alive(chat_id)
        try:
            from app import tasks as _tasks

            _agent_image_task = _agent_intent == "task" and _agent_type in ("image", "video")
            if not _agent_image_task and _tasks.try_handle(data):
                _clear_menu_pending(data)
                bot.lark.logger.info("办公任务已分流")
                return
            if _agent_intent == "task" and _agent_type == "office" and _agent_query and _agent_query != _txt_ag:
                if _tasks.try_handle(data, text_override=_agent_query):
                    _clear_menu_pending(data)
                    bot.lark.logger.info("办公任务已分流（Agent归一化）")
                    return
        except Exception as exc:
            bot.lark.logger.warning("办公任务分流失败，交回原逻辑: %s", exc)
        # 资源请求：Agent 判成 resource 但原句没命中规则时，用归一化后的片名再查一次。
        try:
            if _agent_intent == "task" and _agent_type == "resource":
                from app import tasks as _tasks

                _q_res = _agent_query or _txt_ag
                if _tasks.try_resource_query(mid, chat_id, _q_res, force=True):
                    _clear_menu_pending(data)
                    bot.lark.logger.info("资源检索（Agent分流）：%s", _q_res[:40])
                    return
        except Exception as exc:
            bot.lark.logger.warning("Agent 资源分流失败，交回原逻辑: %s", exc)
        # 意图闸门：先判一次"要静图还是要片子"，再决定谁有资格接。
        # 以前两个模块各自猜，"生成一段视频"会被画图先吃掉（判据重叠的典型）。
        _act = "chat"
        try:
            from app import intent as _intent

            _mt0 = getattr(getattr(data.event, "message", None), "message_type", "")
            _txt0 = ""
            if _mt0 in ("text", "post"):
                _txt0 = (bot.clean_text(data.event.message.content, data.event.message.chat_type, _mt0) or "").strip()
            _act = _intent.classify(_txt0, has_image=(_mt0 == "image"))
            if _agent_intent == "task" and _agent_type in ("image", "video"):
                _act = _agent_type
                bot.lark.logger.info("意图闸门采用 Agent 分流：%s", _agent_type)
            elif _act != "chat":
                bot.lark.logger.info("意图闸门：%s", _intent.explain(_txt0, _mt0 == "image"))
        except Exception as exc:
            bot.lark.logger.warning("意图判定失败，按老规则分流: %s", exc)

        # 文生图先分流：「画一张…」直接出图，别让模型先写一段再画
        _ensure_alive(chat_id)
        try:
            _t0 = time.time()
            _img_hit = False
            if _act != "video":
                if _agent_intent == "task" and _agent_type == "image" and _agent_query:
                    # Agent 已做语义判断：用归一化后的画面描述 + need_web_ref 决定是否找角色参考图。
                    _iq = _agent_query if imagegen.parse(_agent_query) else "画一张" + _agent_query.lstrip("，,：: ")
                    _img_hit = imagegen.try_handle(data, text_override=_iq, ref_mode=_agent_ref_mode)
                    if not _img_hit and _agent_query != _txt_ag:
                        _img_hit = imagegen.try_handle(data)
                else:
                    _img_hit = imagegen.try_handle(data)
            if _img_hit:
                return
            _dt = (time.time() - _t0) * 1000
            if _dt > 50:
                bot.lark.logger.info("分流 imagegen 耗时 %.0fms（没命中）", _dt)
        except Exception as exc:
            bot.lark.logger.warning("文生图分流失败，交回原逻辑: %s", exc)
        # 图生视频：「把这张图做成视频」直接用上一张图出片，后台线程跑
        _ensure_alive(chat_id)
        try:
            _t0 = time.time()
            _vid_hit = False
            if _act != "image":
                _vid_hit = video.try_handle(data)
                if not _vid_hit and _agent_intent == "task" and _agent_type == "video" and _agent_query and _agent_query != _txt_ag:
                    _vq = _agent_query if video.parse(_agent_query) else "生成视频：" + _agent_query
                    _vid_hit = video.try_handle(data, text_override=_vq)
            if _vid_hit:
                return
            _dt = (time.time() - _t0) * 1000
            if _dt > 50:
                bot.lark.logger.info("分流 video 耗时 %.0fms（没命中）", _dt)
        except Exception as exc:
            bot.lark.logger.warning("图生视频分流失败，交回原逻辑: %s", exc)
        _ensure_alive(chat_id)
        try:
            _t0 = time.time()
            if vision.try_handle(data):
                return
            _dt = (time.time() - _t0) * 1000
            if _dt > 50:
                bot.lark.logger.info("分流 vision 耗时 %.0fms（没命中）", _dt)
        except Exception as exc:  # 图片分支出错就当没这回事，交回原逻辑
            mtype = getattr(getattr(data.event, "message", None), "message_type", "")
            if mtype in ("image", "post"):
                # 绝不能交回原逻辑：post 带图会被当成普通富文本喂给纯文本模型，
                # 模型看不到图，只能拿旧对话瞎编，用户看到的就是"前言不搭后语"
                bot.lark.logger.error("图片处理异常，不再回退到模型: %s", exc)
                bot.reply_text(
                    getattr(data.event.message, "message_id", ""),
                    "⚠️ 这张图处理时出错了，麻烦重发一次；错误已经记在日志里。",
                )
                return
            bot.lark.logger.warning("图片理解失败，交回原逻辑: %s", exc)
        # 未知斜杠指令兜底：到这一步还没被任何指令/功能接住的 /xxx，
        # 直接说没这个指令，别交给模型自由发挥编一份指令清单。
        try:
            _mt_un = getattr(getattr(data.event, "message", None), "message_type", "")
            if _mt_un in ("text", "post"):
                _un = (bot.clean_text(data.event.message.content, data.event.message.chat_type, _mt_un) or "").strip()
                if _un.startswith("/") and len(_un) > 1:
                    _name = _un[1:].split()[0][:24]
                    bot.reply_text(mid, f"没有 /{_name} 这个指令。发 /help 看能用的指令。")
                    bot.lark.logger.info("未知指令拦截：%s", _name)
                    return
        except Exception as exc:
            bot.lark.logger.warning("未知指令兜底失败: %s", exc)
        _ensure_alive(chat_id)
        _trim_topic_for_chat(chat_id, data)
        return _original_handle(data)
    finally:
        try:
            progress.drop(chat_id, prog)
        except Exception:
            pass


bot.handle_message = _patched_handle

# ---- 3. 回复可观测 ----
_original_reply = bot.reply_text


def _patched_reply(message_id: str, text: str) -> bool:
    specs = []
    try:
        text, specs = charts.extract(text)
    except Exception as exc:
        bot.lark.logger.warning("图表解析失败（按原文回复）: %s", exc)
    if specs and not (text or "").strip():
        text = "📊 图表在下面。"

    prog = progress.take(message_id)
    _reply_chat = getattr(prog, "chat_id", "") if prog is not None else _chat_for_message(message_id)
    # 被新消息/「停」打断的旧回合：吞掉迟到回复，别在“已停止”后又冒出旧结果。
    if _reply_chat and ctl.stopped(_reply_chat):
        raise ctl.Interrupted()
    ok = False
    if prog is not None:
        try:
            if prog.finish(text, prog.meta()):
                bot.lark.logger.info(
                    "回复成功（进度卡） message_id=%s chars=%d", message_id, len(text)
                )
                ok = True
            else:
                prog.cancel()
        except Exception as exc:
            prog.cancel()
            bot.lark.logger.warning("进度卡收尾失败（退回文本回复）: %s", exc)
    if not ok:
        ok = _original_reply(message_id, text)
        try:
            bot.lark.logger.info(
                "回复%s message_id=%s chars=%d", "成功" if ok else "失败", message_id, len(text)
            )
        except Exception:
            pass

    if specs:
        try:
            charts.send_all(message_id, specs)
        except Exception as exc:
            bot.lark.logger.warning("图表发送失败（不影响文字）: %s", exc)
    return ok


bot.reply_text = _patched_reply

# ---- 4. 可选：模型路由 ----
_feats = bot.CONFIG.get("features", {})
if _feats.get("models") or _feats.get("search"):
    bot.llm_client = router.router
    _ext_log.info(
        "已启用模型路由（档案：%s；联网：%s）",
        ",".join(router._profile_map().keys()) or "默认",
        "开" if _feats.get("search") else "关",
    )


# ---- 5. 卡片按钮回调 ----
# bot.py 里自己 chain 出 event_handler，无法直接改；这里包住 builder，
# 让它在 build() 时顺带注册卡片回调，bot.py 仍然一行不动。
import lark_oapi as lark  # noqa: E402

_original_builder = lark.EventDispatcherHandler.builder


def _patched_builder(*args, **kwargs):
    builder = _original_builder(*args, **kwargs)
    _original_build = builder.build

    def _build(*b_args, **b_kwargs):
        try:
            builder.register_p2_card_action_trigger(card.handle)
            _ext_log.info("卡片按钮回调已注册")
        except Exception as exc:
            _ext_log.warning("卡片回调注册失败（不影响口令）: %s", exc)
        try:
            from app import menu as _menu

            builder.register_p2_application_bot_menu_v6(_menu.handle)
            _ext_log.info("机器人菜单事件已注册")
        except Exception as exc:
            _ext_log.warning("机器人菜单事件注册失败: %s", exc)
        return _original_build(*b_args, **b_kwargs)

    builder.build = _build
    return builder


lark.EventDispatcherHandler.builder = _patched_builder

# 内存管家：闲置会话历史定期回收，长期记忆在 SQLite 里不受影响
try:
    housekeeper.start()
except Exception as exc:
    _ext_log.warning("内存管家启动失败（不影响回答）: %s", exc)


if __name__ == "__main__":
    bot.main()
