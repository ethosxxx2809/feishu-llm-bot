# -*- coding: utf-8 -*-
"""控制台卡片：把"换模型、开联网"做成能点的按钮。

按钮 value 约定：
    {"a": "model",  "v": "<档案id>"}   切换模型
    {"a": "search", "v": "on"|"off"}   开关联网
    {"a": "status"}                    仅刷新
"""

import logging
import threading
import time

from . import commands, store

log = logging.getLogger("feiyu.card")

_MODEL_SHORT = {
    "deepseek": "DeepSeek",
    "ginka": "GPT系",
    "kimi": "Kimi",
    "deepseek-jb-pro": "破甲·Pro",
    "deepseek-jb-flash": "破甲·Flash",
}

_START = time.time()  # 进程启动时刻，粗略用来算"在线多久"

# 卡片上位置紧张，模式名用短码，别用 commands 里的长解释
_MODE_SHORT = {"res": "资源", "think": "思考", "collab": "协同", "fast": "速度", "normal": "普通"}

# 飞书卡片回调可能重投，或用户连点按钮：按 event_id 去重，关键动作再做短时防连点。
_SEEN_CALLBACKS = {}
_CALLBACK_LOCK = threading.Lock()
_ACTION_GUARD = {}
_ACTION_LOCK = threading.Lock()


def _is_duplicate_callback(event_id: str) -> bool:
    if not event_id:
        return False
    with _CALLBACK_LOCK:
        if event_id in _SEEN_CALLBACKS:
            return True
        _SEEN_CALLBACKS[event_id] = time.time()
        if len(_SEEN_CALLBACKS) > 400:
            now = time.time()
            for old, ts in list(_SEEN_CALLBACKS.items()):
                if now - ts > 300 or len(_SEEN_CALLBACKS) > 300:
                    _SEEN_CALLBACKS.pop(old, None)
    return False


def _recent_action(key, ttl: float) -> bool:
    """同一动作在 ttl 秒内重复触发就拦住（只防连点，不拦稍后有意重试）。"""
    now = time.time()
    with _ACTION_LOCK:
        if len(_ACTION_GUARD) > 300:
            for old, ts in list(_ACTION_GUARD.items()):
                if now - ts > 120:
                    _ACTION_GUARD.pop(old, None)
        ts = _ACTION_GUARD.get(key)
        if ts is not None and now - ts < ttl:
            return True
        _ACTION_GUARD[key] = now
        return False


def _version() -> str:
    try:
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        return "-"


def _alive() -> str:
    sec = int(max(0, time.time() - _START))
    if sec < 3600:
        return f"{sec // 60} 分钟"
    if sec < 86400:
        return f"{sec // 3600} 小时 {sec % 3600 // 60} 分"
    return f"{sec // 86400} 天"


def _status_bar(chat_id: str) -> dict:
    """最上面一行：活着、什么版本、跑到第几分钟。用户第一眼要的是这个。"""
    from . import config

    st = store.get(chat_id)
    mode = st.get("mode") or "normal"
    net = "开" if st.get("search") else "关"
    label = commands._label(commands.current_model_id(chat_id))
    try:
        from . import router as _r

        _ms = (getattr(_r, "_LAT", {}) or {}).get(commands.current_model_id(chat_id))
        if _ms:
            label += "（实测 %.1fs）" % _ms
    except Exception:
        pass
    return {
        "tag": "div",
        "fields": [
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**状态**\n🟢 在线 {_alive()}"}},
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**版本**\nv{_version()}"}},
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**聊天模型**\n{label}"}},
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**联网**\n{net}｜{commands._MODE_LABEL.get(mode, mode)}"}},
        ],
    }


def _skill_table(chat_id: str) -> dict:
    """能力表：按"你要干什么"列，不按"哪个模型"列。

    这张表是控制台的主体。用户点开控制台想问的就是"能干什么、怎么说、谁在干"，
    一排模型按钮回答不了这个问题，所以以前看着像摆设。
    """
    from . import config

    cfg = config.load()
    img = cfg.get("image") or {}
    vid = cfg.get("video") or {}
    vit = (vid.get("video") or {})
    img_on = img.get("enabled") is not False
    vid_on = vid.get("enabled", True) is not False
    img_model = ((img.get("zhipu") or {}).get("model") or "cogview-3-flash")
    vid_model = vit.get("model") or vid.get("model") or "cogvideox-flash"
    net_on = store.get(chat_id)["search"]

    order = {"kimi": 0, "ginka": 1}
    vis = sorted([p for p in config.profiles() if p.get("vision")], key=lambda p: order.get(p.get("id"), 9))
    vis_names = "→".join(_MODEL_SHORT.get(p.get("id"), p.get("label")) for p in vis[:2]) or "未配置"

    rows = [
        ["💬 聊天", commands._label(commands.current_model_id(chat_id)), "直接说，不用命令"],
        ["🖼 看图", vis_names, "发图；也可以图 + 一句话"],
        ["🎨 画图", f"智谱 {img_model}" if img_on else "已关", "「画一只在雪地里的猫」"],
        ["🎬 视频", f"智谱 {vid_model}" if vid_on else "已关", "「生成视频：海边日落」；图 +「让它动起来」"],
        ["🔎 联网", "开" if net_on else "关", "问「今天/最新/多少钱」自动搜"],
        ["▶ 在线看", "各平台搜索页", "「/看 熊出没」直接给爱奇艺/腾讯/B站 链接"],
        ["🧲 磁力", "BT 索引", "「/种 沙丘」给磁力链；不想下就用上面那个"],
        ["📊 表格", "内置", "发 xlsx 直接总结；「导出表格」拿回 Excel"],
        ["📄 文档", "内置", "「做成 Word」「做成 PPT」"],
        ["🧠 记忆", "内置", "「记住：……」永久记；「你记得什么」可查"],
    ]
    return {
        "tag": "table",
        "page_size": 10,
        "row_height": "low",
        "header_style": {"bold": True, "background_style": "grey"},
        "columns": [
            {"name": "c0", "display_name": "你要干什么", "data_type": "text", "width": "110px"},
            {"name": "c1", "display_name": "谁负责", "data_type": "text", "width": "150px"},
            {"name": "c2", "display_name": "怎么说（照着发就行）", "data_type": "text", "width": "auto"},
        ],
        "rows": [{"c0": r[0], "c1": r[1], "c2": r[2]} for r in rows],
    }


def _model_buttons(chat_id: str) -> list:
    cur = commands.current_model_id(chat_id)
    try:
        from . import router as _r

        lat = dict(getattr(_r, "_LAT", {}) or {})
    except Exception:
        lat = {}
    actions = []
    for p in commands._profiles():
        is_cur = p["id"] == cur
        name = _MODEL_SHORT.get(p["id"], p["label"])
        if p.get("tier") == "free":
            name = "🆓" + name
        _ms = lat.get(p["id"])
        if _ms:
            # 把实测往返标在按钮上：用户一眼知道点哪个快、哪个要等
            name += " %.1fs" % _ms
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": ("● " if is_cur else "") + name},
                "type": "primary" if is_cur else "default",
                "value": {"a": "model", "v": p["id"]},
            }
        )
    return actions


def _route_table(chat_id: str) -> str:
    """按能力摆事实：这件事到底归谁干。比一排模型按钮有用得多。"""
    from . import config

    cur = commands.current_model_id(chat_id)
    cur_label = commands._label(cur)

    # 看图：只有标了 vision 的能上；顺序和 router 的候选顺序一致（Kimi 优先，GPT 兜底）
    order = {"kimi": 0, "ginka": 1}
    vis = sorted(
        [p for p in config.profiles() if p.get("vision")],
        key=lambda p: order.get(p.get("id"), 9),
    )
    vis_names = " → ".join(str(p.get("label") or p.get("id")) for p in vis[:2]) or "未配置"

    cfg = config.load()
    img = (cfg.get("image") or {})
    vid = (cfg.get("video") or {})
    zp = (img.get("zhipu") or {})

    img_on = img.get("enabled") is not False
    vid_on = vid.get("enabled", True) is not False
    img_model = zp.get("model") or "cogview-3-flash"
    vid_model = vid.get("model") or "cogvideox-flash"
    feats = config.features()
    net = "开" if store.get(chat_id)["search"] else "关"

    rows = [
        ("💬 聊天问答", f"**{cur_label}**（你在下面选的）", "你换谁就是谁；破甲版是风格档，只换语气不换能力"),
        ("🖼 看图认字", f"**{vis_names}**", "自动挑能看图的档，不用手动切"),
        ("🎨 画图", f"**智谱 {img_model}**" if img_on else "已关闭", "免费额度，出图带「用时 Xs」"),
        ("🎬 视频", f"**智谱 {vid_model}**" if vid_on else "已关闭", "文生 / 图生都走它，一次 6 秒左右"),
        ("🌐 联网", f"**{net}**", "按问题类型决定要不要搜"),
    ]
    lines = ["**这件事谁在干**", ""]
    for name, who, note in rows:
        lines.append(f"- {name} → {who}")
        lines.append(f"　　{note}")
    return "\n".join(lines)


_DEMO = {
    "t2i": ("🖼 文生图", "画一只橘猫趴在窗台上，午后阳光"),
    "t2v": ("🎬 文生视频", "生成视频：傍晚的海边，浪慢慢拍岸"),
    "i2v": ("🎞 图生视频", "（先发一张图）让它动起来"),
    "see": ("📷 看图", "（发图）这张图里有什么？"),
    "sheet": ("📊 表格", "导出表格：把刚才的对比做成 Excel"),
    "doc": ("📄 文档", "做成 Word"),
    "net": ("🔎 联网", "长沙明天天气怎么样"),
    "find": ("🔍 找资源", "/找 4K 电影"),
    "mag": ("🧲 磁力", "/种 沙丘"),
    "watch": ("▶ 在线看", "/看 熊出没"),
    "nav": ("🧭 导航", "/nav"),
    "mem": ("🧠 记忆", "记住：我不喜欢包月，按量计费"),
}


def build_feature_card(chat_id: str) -> dict:
    """功能页：把能干的活列成一排按钮，点一下就给出示例指令。

    点了不直接执行——生成图/视频要等几十秒还烧额度，误触代价太大。
    只把"照着发就行"的那句话发到聊天里，改完再发给我。
    """
    groups = [("生成", ["t2i", "t2v", "i2v", "see"]), ("处理", ["sheet", "doc", "net", "mem"]), ("资源", ["watch", "find", "mag", "nav"])]
    elements = []
    for title, keys in groups:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**{title}**"}})
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": _DEMO[k][0]},
                        "type": "default",
                        "value": {"a": "demo", "v": k},
                    }
                    for k in keys
                ],
            }
        )

    lines = [f"**{v[0].split(' ', 1)[1]}**：{v[1]}" for v in _DEMO.values()]
    elements += [
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
        {
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": "点上面任意按钮，我把那句话发到聊天里，你改完再发给我；不会直接生成。"}
            ],
        },
        {
            "tag": "action",
            "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": "← 回控制台"},
                 "type": "default", "value": {"a": "panel"}},
            ],
        },
    ]
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "orange", "title": {"tag": "plain_text", "content": "🧩 功能"}},
        "elements": elements,
    }


def _send_demo(chat_id: str, key: str) -> bool:
    from . import convs

    item = _DEMO.get(key)
    if not item:
        return False
    return convs.send_text(chat_id, f"示例指令（改一下再发我）：\n{item[1]}")


def build_model_card(chat_id: str) -> dict:
    """模型选择页：只在点了「换模型」之后出现，一屏全是可点的模型。

    控制台不该混着模型列表，那样一屏两件事都看不清；这里单独一层，选完自动回控制台。
    """
    cur = commands.current_model_id(chat_id)
    rows = []
    for p in commands._profiles():
        pid = p.get("id")
        short = _MODEL_SHORT.get(pid, p.get("label"))
        note = (p.get("note") or "").strip()
        tagx = []
        if p.get("vision"):
            tagx.append("能看图")
        if p.get("bare"):
            tagx.append("无审查")
        extra = "·" + "/".join(tagx) if tagx else ""
        mark = "● " if pid == cur else ""
        rows.append(f"{mark}**{short}**{extra}　{note}")

    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": "🧠 换个模型"}},
        "elements": [
            {"tag": "action", "actions": _model_buttons(chat_id)},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(rows)}},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "点上面的按钮即切换，立刻生效；只影响本会话。看图/画图/视频各自固定通道，不跟着换。"}]},
            {
                "tag": "action",
                "actions": [
                    {"tag": "button", "text": {"tag": "plain_text", "content": "← 回控制台"},
                     "type": "default", "value": {"a": "panel"}},
                ],
            },
        ],
    }


def build_search_card(chat_id: str) -> dict:
    """只放联网开关的小卡，供悬浮菜单「联网」入口用。"""
    on = store.get(chat_id)["search"]
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": "green" if on else "grey",
            "title": {"tag": "plain_text", "content": "🌐 联网搜索"},
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"当前：**{'开启' if on else '关闭'}**"},
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": ("● " if on else "") + "开"},
                        "type": "primary" if on else "default",
                        "value": {"a": "search", "v": "on", "o": "search"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": ("● " if not on else "") + "关"},
                        "type": "default" if on else "primary",
                        "value": {"a": "search", "v": "off", "o": "search"},
                    },
                ],
            },
        ],
    }


def build_draw_choice_card(prompt: str, mid: str = "", high: bool = False) -> dict:
    """每次画图先问一句：用免费，还是走方舟/智谱？"""
    p = (prompt or "").strip()[:300]
    note = "高相似模式会走魔搭双图参考，免费档更稳。\n" if high else ""
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": "🎨 这张用免费画吗？"}},
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        "🐢 **免费**：魔搭 Qwen-Image，0 元，约 60~80 秒。\n"
                        "🔥 **不用免费**：方舟 Seedream，约 10~20 秒；方舟画不出来自动落智谱 CogView-4（6 分/张）。\n"
                        + note
                    ),
                },
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "🐢 用免费画"},
                        "type": "primary",
                        "value": {"a": "draw_choice", "v": "free", "p": p, "m": mid},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "🔥 不用，走方舟"},
                        "type": "default",
                        "value": {"a": "draw_choice", "v": "paid", "p": p, "m": mid},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "取消"},
                        "type": "default",
                        "value": {"a": "draw_choice", "v": "cancel", "p": p, "m": mid},
                    },
                ],
            },
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "也可以直接回文字：免费 / 不用免费 / 用智谱"}]},
        ],
    }


def build_draw_ack_card(prompt: str, ack: str, state: str = "running") -> dict:
    """确认卡点完后原地换成无按钮的状态卡，避免旧按钮继续可点、重复出图。"""
    p = (prompt or "").strip()[:120]
    meta = {
        "running": ("🎨 正在画", "blue", "画好后直接发到对话里，这张卡不用再点。"),
        "done": ("🎨 已经在画了", "blue", "画好后会直接发到对话里，别重复点。"),
        "cancel": ("🎨 这张先不画", "grey", "改主意了再发一次「画…」就行。"),
        "expired": ("⌛ 确认过期了", "grey", "重新发一次「画…」就行。"),
    }
    title, template, note = meta.get(state, meta["running"])
    elements = [{"tag": "div", "text": {"tag": "lark_md", "content": ack}}]
    if p and state == "running":
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**画面**：{p}"}})
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note}]})
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


def build_draw_card(chat_id: str) -> dict:
    """悬浮菜单「画图」的入口卡：先选默认通道，选完照常说话就能画。"""

    def _btn(v: str, name: str) -> dict:
        ison = cur == v
        return {
            "tag": "button",
            "text": {"tag": "plain_text", "content": ("● " if ison else "") + name},
            "type": "primary" if ison else "default",
            "value": {"a": "setdraw", "v": v},
        }

    cur = (store.get(chat_id).get("draw") or "auto")
    from . import imgquota

    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": "🎨 画图"}},
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "直接说「画一只在雪地里的猫」就行。**每次会先问你要不要用免费**；想跳过询问，就在话里说「用免费」「用方舟」或「用智谱」。下面是换通道重画时的偏好。",
                },
            },
            {
                "tag": "div",
                "fields": [
                    {"is_short": False, "text": {"tag": "lark_md", "content": "🐢 **魔搭 Qwen-Image**：免费，写实风，60~80 秒"}},
                    {"is_short": False, "text": {"tag": "lark_md", "content": "🔥 **方舟 Seedream**：约 10~20 秒，Agent Plan AFP；失败自动落智谱"}},
                    {"is_short": False, "text": {"tag": "lark_md", "content": "⚡ **CogView-4**：约 10 秒，6 分钱一张，偏插画"}},
                ],
            },
            {
                "tag": "action",
                "actions": [
                    _btn("modelscope", "🐢 魔搭（免费）"),
                    _btn("zhipu4", "⚡ CogView-4（6分）"),
                    _btn("auto", "🔄 自动"),
                ],
            },
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": imgquota.line()}},
        ],
    }


def build_video_card() -> dict:
    """悬浮菜单「视频」：把用法讲明白，别让人猜。"""
    try:
        from . import config

        vm = str(((config.load() or {}).get("video") or {}).get("model") or "cogvideox-3")
    except Exception:
        vm = "cogvideox-3"
    name = "⚡ CogVideoX-Flash（免费，约 80 秒，细节糊）" if "flash" in vm else "🎬 CogVideoX-3（约 150 秒，清晰）"
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "purple", "title": {"tag": "plain_text", "content": "🎬 视频"}},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md",
                                    "content": "**两种用法**\n1️⃣ 先发一张图，再说「做成视频」（图当首帧，最稳）\n2️⃣ 直接说画面：「做个视频：雨夜霓虹街头，镜头缓慢推进」"}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": f"**当前模型**\n{name}"}},
            {"tag": "note", "elements": [{"tag": "plain_text",
                                          "content": "视频在后台排队出片，出好了直接发到这条对话；期间照常聊别的。"}]},
        ],
    }


def build_redraw_card(prompt: str, mid: str = "") -> dict:
    """画完图跟一张小卡：不满意就一键换通道重画，不用记关键词。

    value 里带 prompt 和原消息 id，点了才知道画什么、回到哪条消息下面发图。
    """
    p = (prompt or "").strip()[:300]
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "orange", "title": {"tag": "plain_text", "content": "🎨 这张不满意？"}},
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "换画风或重来一张，直接点按钮。**CogView-4** 约 10 秒、6 分钱一张；**魔搭** 免费但要 60~80 秒。",
                },
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "⚡ 换 CogView-4 重画"},
                        "type": "primary",
                        "value": {"a": "redraw", "v": "zhipu4", "p": p, "m": mid},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "🐢 再免费画一张"},
                        "type": "default",
                        "value": {"a": "redraw", "v": "modelscope", "p": p, "m": mid},
                    },
                ],
            },
        ],
    }


def _mode_buttons(chat_id: str) -> list:
    cur = store.get(chat_id).get("mode") or "normal"
    items = [
        ("res", "🔍 资源"),
        ("think", "🧠 思考"),
        ("collab", "🧩 协同"),
        ("fast", "⚡ 速度"),
        ("normal", "普通"),
    ]
    out = []
    for mid, text in items:
        on = cur == mid
        out.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": ("● " if on else "") + text},
                "type": "primary" if on else "default",
                "value": {"a": "mode", "v": mid},
            }
        )
    return out


def build_panel(chat_id: str) -> dict:
    """控制台只干三件事：看状态、开联网、选风格。

    模型不放在这里——点「换模型」进单独一页（build_model_card）。一屏一件事，
    以前把模型列表也塞进来，两件都看不清，所以一直像摆设。
    """
    st = store.get(chat_id)
    net = bool(st.get("search"))
    mode = st.get("mode") or "normal"
    mid = commands.current_model_id(chat_id)
    prof = next((p for p in commands._profiles() if p.get("id") == mid), {})
    short = _MODEL_SHORT.get(mid, commands._label(mid))

    elements = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"v{_version()} · {'🟢 在线' if _alive() else '🔴 异常'} · 联网 {'开' if net else '关'}"
                f" · {_MODE_SHORT.get(mode, mode)} · {short}",
            },
        },
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content": "**联网搜索**"}},
        {
            "tag": "action",
            "actions": [
                {"tag": "button",
                 "text": {"tag": "plain_text", "content": ("● " if net else "") + "开"},
                 "type": "primary" if net else "default",
                 "value": {"a": "search", "v": "on"}},
                {"tag": "button",
                 "text": {"tag": "plain_text", "content": ("● " if not net else "") + "关"},
                 "type": "primary" if not net else "default",
                 "value": {"a": "search", "v": "off"}},
            ],
        },
        {"tag": "div", "text": {"tag": "lark_md", "content": "**回答风格**"}},
        {"tag": "action", "actions": _mode_buttons(chat_id)},
        {"tag": "hr"},
        {
            "tag": "action",
            "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": "🎨 画图"},
                 "type": "default", "value": {"a": "draw"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "🎬 视频"},
                 "type": "default", "value": {"a": "video"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "🧠 换模型"},
                 "type": "default", "value": {"a": "models"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "💰 余量"},
                 "type": "default", "value": {"a": "wallet", "v": "quick"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "🧹 清空"},
                 "type": "default", "value": {"a": "clear"}},
            ],
        },
    ]

    return {
        # update_multi 必须为 true，飞书才允许卡片按钮回传交互（否则点击无回调）
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "turquoise", "title": {"tag": "plain_text", "content": "🐟 控制台"}},
        "elements": elements,
    }


def _reply(chat_id: str, toast: str, ok: bool = True, card: dict = None):
    """回传 toast；只有传了 card 才替换原卡片，不传则原卡片保持不动。

    以前默认 card or build_panel(chat_id)，导致画图确认卡、图片卡、视频卡
    上点任何按钮都被莫名刷成控制台，用户正看着的卡就消失了。
    """
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        CallBackCard,
        CallBackToast,
        P2CardActionTriggerResponse,
    )

    resp = P2CardActionTriggerResponse()
    resp.toast = CallBackToast({"type": "success" if ok else "error", "content": toast})
    if card is not None:
        resp.card = CallBackCard({"type": "raw", "data": card})
    return resp


def handle(data):
    """卡片按钮回调。任何异常都返回提示，不让飞书那边一直转圈。"""
    t0 = time.time()
    try:
        log.info("收到卡片回调 %s", str(data)[:400])
        header = getattr(data, "header", None)
        eid = str(getattr(header, "event_id", "") or "")
        if _is_duplicate_callback(eid):
            log.info("卡片回调重复投递，已忽略 event_id=%s", eid[:20])
            return _reply("", "刚点过啦，不用重复点")
        event = getattr(data, "event", None)
        action = getattr(event, "action", None)
        value = getattr(action, "value", None) or {}
        if not isinstance(value, dict):
            value = {}
        ctx = getattr(event, "context", None)
        chat_id = getattr(ctx, "open_chat_id", "") or ""

        kind = value.get("a")
        arg = value.get("v")

        if not chat_id:
            return _reply("", "拿不到会话 ID，请重新发送面板", ok=False)

        if kind == "draw":
            return _reply(chat_id, "画图在这，点一下换通道", card=build_draw_card(chat_id))
        if kind == "video":
            return _reply(chat_id, "视频用法看上面这张卡", card=build_video_card())
        if kind == "mode":
            m = str(arg)
            store.set_mode(chat_id, m)
            if m == "res":
                return _reply(chat_id, "🔍 资源模式：直接发关键词（4K 电影 / 动漫 / 电子书）。不聊天、不调模型；退出点「普通」。", card=build_panel(chat_id))
            return _reply(chat_id, f"已切到 {commands._MODE_LABEL.get(m, m)}", card=build_panel(chat_id))
        if kind == "wallet":
            from . import convs, wallet

            if arg == "quick":
                # 余额要打几个外部接口（首次 3~5 秒），同步做会超过飞书 3 秒限制，
                # 用户那边就成了「点了没反应」：先回话，结果随后发过来
                import threading

                def _go_wallet():
                    try:
                        convs.send_text(chat_id, wallet.one_line(chat_id))
                    except Exception as exc:
                        log.warning("余额查询失败: %s", exc)

                threading.Thread(target=_go_wallet, daemon=True).start()
                return _reply(chat_id, "在查余额，几秒后发到聊天里")
            if arg == "refresh":
                import threading

                def _go_refresh():
                    try:
                        from . import convs as _convs

                        _convs.send_card(chat_id, wallet.fresh_card(chat_id))
                    except Exception as exc:
                        log.warning("余额刷新失败: %s", exc)

                threading.Thread(target=_go_refresh, daemon=True).start()
                return _reply(chat_id, "正在重新查，稍等几秒发新卡")
            # 旧卡片/没带 v 的回调也要在 3 秒内返回：余额卡后台查完再发
            import threading

            def _go_wallet_card():
                try:
                    convs.send_card(chat_id, wallet.card(chat_id))
                except Exception as exc:
                    log.warning("余额卡片发送失败: %s", exc)

            threading.Thread(target=_go_wallet_card, daemon=True).start()
            return _reply(chat_id, "在查余额，几秒后发到聊天里")
        if kind == "features":
            return _reply(chat_id, "功能都在这", card=build_feature_card(chat_id))
        if kind == "demo":
            # 发示例要走飞书发消息接口，别堵卡片回调（飞书要求 3 秒内响应）
            import threading

            def _go_demo():
                try:
                    ok = _send_demo(chat_id, str(arg))
                    if not ok:
                        log.warning("示例发送失败: %s", arg)
                except Exception as exc:
                    log.warning("示例发送异常: %s", exc)

            threading.Thread(target=_go_demo, daemon=True).start()
            return _reply(chat_id, "示例已发到聊天里，改完再发我")
        if kind == "models":
            return _reply(chat_id, "选一个模型；选完自动回控制台", card=build_model_card(chat_id))
        if kind == "panel":
            return _reply(chat_id, "回到控制台", card=build_panel(chat_id))
        if kind == "model":
            store.set_model(chat_id, str(arg))
            return _reply(chat_id, f"已切换到 {commands._label(str(arg))}", card=build_panel(chat_id))
        if kind == "search":
            on = str(arg) == "on"
            store.set_search(chat_id, on)
            # 从菜单小卡「联网」点的：原地更新小卡，别突然换成整张控制台；
            # 旧卡没有 o 字段时保持原来回控制台的行为，兼容已发出的消息。
            ret = build_search_card(chat_id) if str(value.get("o") or "") == "search" else build_panel(chat_id)
            return _reply(chat_id, "联网搜索已开启" if on else "联网搜索已关闭", card=ret)
        if kind == "draw_choice":
            from . import imagegen

            ack = imagegen.start_confirmed_draw(
                chat_id,
                str(arg or ""),
                prompt=str(value.get("p") or ""),
                mid=str(value.get("m") or ""),
            )
            if ack.startswith("这张的确认过期"):
                state = "expired"
            elif str(arg or "") == "cancel":
                state = "cancel"
            elif "已经在画了" in ack:
                state = "done"
            else:
                state = "running"
            # 飞书 FAQ 建议：确认类按钮点完换成不可再点的卡，避免连点重复出图/重复扣额度。
            return _reply(
                chat_id,
                ack,
                ok=state != "expired",
                card=build_draw_ack_card(str(value.get("p") or ""), ack, state),
            )
        if kind == "setdraw":
            v = str(arg or "auto")
            store.set_draw(chat_id, "" if v == "auto" else v)
            name = {"modelscope": "🐢 魔搭（免费）", "zhipu4": "⚡ CogView-4（6分钱）"}.get(v, "🔄 自动")
            return _reply(chat_id, f"画图默认通道：{name}", card=build_draw_card(chat_id))
        if kind == "redraw":
            prov = str(arg or "zhipu4")
            pr = str(value.get("p") or "").strip()
            mid = str(value.get("m") or "").strip()
            if not pr:
                return _reply(chat_id, "没拿到画什么，重新发一次「画…」", ok=False)
            if not mid:
                return _reply(chat_id, "原消息找不到了，重新发一次「画…」", ok=False)
            if _recent_action(("redraw", chat_id, mid, prov), 25.0):
                return _reply(chat_id, "这张正在重画，稍等结果，别重复点～")
            import threading

            def _go():
                try:
                    from . import convs, imagegen

                    note = imagegen.draw(mid, pr, chat_id, fast=(prov == "zhipu4"), force=True, only=prov)
                    if note:
                        convs.send_text(chat_id, note)
                except Exception as exc:
                    log.warning("重画异常: %s", exc)

            threading.Thread(target=_go, daemon=True).start()
            return _reply(chat_id, "⚡ 用 CogView-4 重画，10 秒左右" if prov == "zhipu4" else "🐢 改用免费魔搭重画，一分多钟")
        if kind == "newconv":
            if _recent_action(("newconv", chat_id), 8.0):
                return _reply(chat_id, "正在新建对话，别重复点～")
            import threading

            def _mk():
                try:
                    from . import commands as _c

                    _c.handle(chat_id, "/new")
                except Exception as exc:
                    log.warning("建对话失败: %s", exc)

            threading.Thread(target=_mk, daemon=True).start()
            return _reply(chat_id, "正在新建对话，稍等几秒看聊天列表")
        if kind == "listconv":
            # 拉会话列表要调飞书接口，可能慢于 3 秒回调上限 → 后台发结果
            import threading

            def _go_listconv():
                try:
                    from . import commands as _c, convs

                    convs.send_text(chat_id, _c.handle(chat_id, "/convs") or "暂时拉不到列表")
                except Exception as exc:
                    log.warning("会话列表发送失败: %s", exc)

            threading.Thread(target=_go_listconv, daemon=True).start()
            return _reply(chat_id, "正在拉聊天列表，几秒后发到聊天里")
        if kind == "clear":
            from . import commands as _c

            return _reply(chat_id, _c.handle(chat_id, "/clear") or "已清空", card=build_panel(chat_id))
        if kind == "status":
            from . import commands as _c

            # 状态有好几行，塞 toast 三秒就没了；而且查一次要几秒，
            # 同步做会撞飞书 3 秒回调上限 → 后台查完再发消息
            import threading

            def _go_status():
                try:
                    from . import convs

                    convs.send_text(chat_id, _c.handle(chat_id, "/status") or "拿不到状态")
                except Exception as exc:
                    log.warning("状态发送失败: %s", exc)

            threading.Thread(target=_go_status, daemon=True).start()
            return _reply(chat_id, "状态在查，几秒后发到聊天里")
        return _reply(chat_id, "已刷新")
    except Exception as exc:
        log.error("卡片回调异常: %s", exc)
        return _reply("", "操作失败，请用 /model、/mode 或 /search 口令", ok=False)
    finally:
        log.info("卡片回调处理耗时 %.0fms", (time.time() - t0) * 1000)
