# -*- coding: utf-8 -*-
"""口令解析：/model、/search、/status 等。

设计约束：
- 只在 bot.handle_builtin_command 之前插一层；命中返回文本，不命中返回 None，
  交回原函数（继续管 /clear、/help）。
- 配置走热加载，改 config.json 后无需重启。
- 回复走飞书 text 消息，不渲染 Markdown，所以排版用纯文本和换行。
"""

from . import config, store


def _profiles():
    """模型档案：优先 config.json 的 llm_profiles，缺失时把 llm 当成唯一档案。"""
    out = []
    for p in config.profiles():
        out.append(
            {
                "id": p.get("id") or p.get("model") or "default",
                "label": p.get("label") or p.get("model") or "未命名",
                "model": p.get("model", ""),
                "tier": p.get("tier", "paid"),
            }
        )
    if not out:
        llm = config.llm()
        out.append(
            {
                "id": llm.get("provider") or "default",
                "label": "DeepSeek（默认）",
                "model": llm.get("model", ""),
                "tier": "paid",
            }
        )
    return out


def current_model_id(chat_id: str) -> str:
    profiles = _profiles()
    picked = store.get(chat_id).get("model")
    if picked and picked in {p["id"] for p in profiles}:
        return picked
    return profiles[0]["id"]


def _label(model_id: str) -> str:
    for p in _profiles():
        if p["id"] == model_id:
            return p["label"]
    return model_id


def _cmd_model(chat_id: str, args: str) -> str:
    profiles = _profiles()
    if not args:
        cur = current_model_id(chat_id)
        lines = ["可切换的模型："]
        for i, p in enumerate(profiles, 1):
            mark = "●" if p["id"] == cur else "○"
            tag = "🆓" if p.get("tier") == "free" else "💰"
            lines.append(f"  {mark} {i}. {tag} {p['label']}  ({p['model']})")
        lines.append("")
        lines.append("🆓 免费池：不扣费，有速率限制；💰 付费模型按量计费。")
        lines.append("切换方式：/model 序号  或  /model 名称")
        return "\n".join(lines)

    target = args.strip()
    chosen = None
    if target.isdigit():
        idx = int(target) - 1
        if 0 <= idx < len(profiles):
            chosen = profiles[idx]
    else:
        low = target.lower()
        for p in profiles:
            if low in (p["id"].lower(), p["label"].lower(), p["model"].lower()):
                chosen = p
                break

    if not chosen:
        return f"没有找到「{target}」。发 /model 看可用列表。"
    store.set_model(chat_id, chosen["id"])
    return f"已切换到 {chosen['label']}（{chosen['model']}）。下一条消息生效。"


def _cmd_search(chat_id: str, args: str) -> str:
    state = store.get(chat_id)["search"]
    arg = args.strip().lower()

    if not arg:
        return f"联网搜索当前：{'开启' if state else '关闭'}。\n发 /search on 打开，/search off 关闭。"

    if arg in ("on", "开", "开联网", "打开", "true", "1"):
        store.set_search(chat_id, True)
        if not config.features().get("search", False):
            return "开关已记为开启。不过搜索服务还没接入，暂时不会真的联网；接好后自动生效。"
        return "联网搜索已开启。"
    if arg in ("off", "关", "关联网", "关闭", "false", "0"):
        store.set_search(chat_id, False)
        return "联网搜索已关闭。"
    return "用法：/search on 或 /search off"


_MODE_LABEL = {
    "think": "🧠 思考（先推理后结论）",
    "collab": "🧩 多模型协同（3 个模型并行 + 汇总）",
    "fast": "⚡ 速度（最快档 + 直答）",
    "normal": "关闭（正常跑，用当前选的模型）",
}
_MODE_ALIAS = {
    "think": "think", "思考": "think", "深度": "think", "推理": "think", "deep": "think",
    "collab": "collab", "协同": "collab", "多模型": "collab", "协作": "collab", "multi": "collab",
    "fast": "fast", "速度": "fast", "快速": "fast", "speed": "fast", "快": "fast",
    "off": "normal", "关闭": "normal", "正常": "normal", "normal": "normal", "普通": "normal",
}


def _cmd_mode(chat_id: str, args: str) -> str:
    cur = store.get(chat_id).get("mode") or "normal"
    a = (args or "").strip().lower()
    if not a:
        return (
            f"当前模式：{_MODE_LABEL.get(cur, cur)}\n"
            "切换：/mode think（思考） /mode collab（多模型协同） /mode fast（速度） /mode off（关闭）\n"
            "直接说「思考模式」「速度模式」「关闭模式」也行。"
        )
    m = _MODE_ALIAS.get(a)
    if not m:
        return "没这个档位。可选：think（思考）/ collab（多模型协同）/ fast（速度）/ off（关闭）。"
    store.set_mode(chat_id, m)
    return f"已切到 {_MODE_LABEL[m]}。"


def _ctx_rounds(chat_id: str) -> int:
    try:
        import bot

        with bot.HISTORY_LOCK:
            return len(bot.HISTORY.get(chat_id) or []) // 2
    except Exception:
        return 0


def _cmd_status(chat_id: str) -> str:
    mid = current_model_id(chat_id)
    search_on = store.get(chat_id)["search"]
    mode = store.get(chat_id).get("mode") or "normal"
    connected = config.features().get("search", False)
    prof = next((p for p in _profiles() if p["id"] == mid), {})
    tag = "🆓 免费池 · " if prof.get("tier") == "free" else "💰 付费 · "
    warn = ""
    if str(mid).startswith("deepseek-jb"):
        warn = "\n⚠️ 这是破甲实验档：走第三方中转，慢且可能跑题，日常建议 /model 1"
    return (
        f"当前模型：{tag}{_label(mid)}（{mid}）\n"
        f"模式：{_MODE_LABEL.get(mode, mode)}\n"
        f"联网搜索：{'开启' if search_on else '关闭'}"
        f"{'' if connected else '（服务未接入）'}\n"
        f"上下文：当前 {_ctx_rounds(chat_id)} 轮（上限 40 轮，话题切换会自动清旧话题）\n"
        f"指令：/model  /mode  /search  /status  /usage  /memory  /clear  /help" + warn
    )


_HELP_TEXT = """我可以这样用：

【直接聊】
发文字就行，不用加指令。
发图片我也能看：教材截图、错题、报错页面都行，可以配一句话问。
复杂题（分析、对比、计算、辨证这类）答完会自动复查一遍，有错直接改，没错不动。

【也可以直接说中文】
换模型、开联网、关联网、看用量、你记得什么、清空记忆、帮助
（整句话正好是这些词才当指令；带问号或带别的内容，会正常聊天，不会误触发）

【让我记住】
记住：我不吃辣
（必须带冒号或空格；只有这种明确说法才会写进记忆库）

【指令】
/panel   打开控制台卡片，切模型和联网都点按钮
/model   看模型列表；也可以 /model 2 直接切
/mode    四个档位：think 思考（先推理后结论）/ collab 多模型协同（3 个模型并行+汇总）/ fast 速度 / off 关闭（正常跑，用当前模型）
/search  联网开关：/search on、/search off
/status  现在用的哪个模型、联网开没开
/usage   这个会话花了多少 token（今天 / 近7天 / 近30天）
/memory  我记住的事；/memory del 2 删第2条；/memory clear 全清
/new 名字  新建一个对话（一个飞书群就是一个独立对话，上下文互不干扰）
/rename 名字  改当前对话的名字（单聊不能改，群可以）
/convs   看我有几个对话
/export  把上一条回答里的表格导成 Excel（也可说「导出表格」）
/word    把上一条回答整理成 Word（「导出Word」「整理成文档」）
/ppt     把上一条回答做成 PPT（「做成PPT」）
/clear   清空对话历史（长期记忆不清，要清用 /memory clear）
/help    这张清单"""


def _cmd_clear(chat_id: str) -> str:
    import bot

    with bot.HISTORY_LOCK:
        bot.HISTORY.pop(chat_id, None)
    return "已清空本会话的对话历史。\n（长期记忆还在；要一起清就发 /memory clear）"


def _cmd_memory(chat_id: str, args: str) -> str:
    arg = (args or "").strip()
    if arg.lower() in ("clear", "清空", "reset"):
        n = store.memory_clear(chat_id)
        return f"已清空 {n} 条记忆。"
    if arg.lower().startswith("del ") or arg.startswith("删除 "):
        raw = arg.split(None, 1)[1].strip() if " " in arg else ""
        rows = store.memory_list(chat_id)
        if raw.isdigit():
            idx = int(raw) - 1
            if 0 <= idx < len(rows):
                store.memory_del(chat_id, rows[idx][0])
                return f"已删除：{rows[idx][1][:40]}"
        return "用法：/memory del 序号（序号看 /memory 列表）"
    rows = store.memory_list(chat_id)
    if not rows:
        return "还没有记忆。想让我记住什么，发「记住：内容」。"
    lines = ["我记住的事："]
    for i, (_mid, content) in enumerate(rows, 1):
        lines.append(f"{i}. {content}")
    lines.append("")
    lines.append("删除：/memory del 序号；清空：/memory clear")
    return "\n".join(lines)


def _cmd_usage(chat_id: str) -> str:
    lines = ["用量（本会话，按上游返回的 token 计）："]
    for label, days in (("今天", 1), ("近7天", 7)):
        rows = store.usage_summary(chat_id, days)
        if not rows:
            lines.append(f"{label}：还没有记录")
            continue
        calls = sum(r[1] for r in rows)
        pt = sum(r[2] for r in rows)
        ct = sum(r[3] for r in rows)
        lines.append(f"{label}：{calls} 次 · 输入 {pt / 1000:.1f}k · 输出 {ct / 1000:.1f}k")
    rows = store.usage_summary(chat_id, 30)
    if rows:
        lines.append("")
        lines.append("按模型（近30天）：")
        for model, calls, pt, ct in rows[:6]:
            lines.append(f"  {model}：{calls} 次 · 入 {pt / 1000:.1f}k / 出 {ct / 1000:.1f}k")
    lines.append("")
    lines.append("提示：免费池不产生费用；付费模型的金额以上游账单为准，这里只记 token。")
    return "\n".join(lines)


def _cmd_new(chat_id: str, name: str) -> str:
    from . import convs

    title = name.strip() or "新对话"
    try:
        cid = convs.create(title, convs.user_of(chat_id))
    except PermissionError as exc:
        return "⚠️ " + str(exc)
    except Exception as exc:
        return f"⚠️ 建对话失败：{exc}"
    if not cid:
        return "⚠️ 建对话失败：没拿到会话 ID。"
    convs.send_text(
        cid,
        f"这是「{title}」。\n\n直接 @我 提问，上下文、模式、模型都和单聊完全分开。\n"
        f"想换名字就发 /rename 新名字，或者直接在飞书里改群名。",
    )
    return f"✅ 已建好「{title}」，去聊天列表找它（群名就是对话名）。"


def _cmd_rename(chat_id: str, name: str) -> str:
    from . import convs

    title = name.strip()
    if not title:
        return "用法：/rename 新名字"
    try:
        convs.rename(chat_id, title)
    except PermissionError as exc:
        return "⚠️ " + str(exc)
    except Exception as exc:
        return f"⚠️ 改名失败：{exc}（单聊不能改名，群才可以）"
    return f"✅ 这个对话改叫「{title}」了。"


def _cmd_convs() -> str:
    from . import convs

    try:
        items = convs.list_chats()
    except PermissionError as exc:
        return "⚠️ " + str(exc)
    except Exception as exc:
        return f"⚠️ 拉对话列表失败：{exc}"
    lines = ["你的对话："]
    for it in items:
        mode = it.get("chat_mode") or ""
        tag = "单聊" if mode == "p2p" else "群"
        lines.append(f"· {it.get('name') or '未命名'}（{tag}）")
    if len(lines) == 1:
        lines.append("· 现在只有单聊这一个")
    lines += ["", "发 /new 名字 新建一个，发 /rename 名字 改当前对话名。"]
    return "\n".join(lines)


def handle(chat_id: str, text: str):
    """返回回复文本；不是本层口令则返回 None。"""
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return None

    body = raw[1:].strip()
    name, _, args = body.partition(" ")
    name = name.lower()

    if name in ("model", "模型", "换模型"):
        return _cmd_model(chat_id, args.strip())
    if name in ("mode", "模式", "档位"):
        return _cmd_mode(chat_id, args.strip())
    if name in ("search", "联网", "搜索"):
        return _cmd_search(chat_id, args.strip())
    if name in ("status", "状态"):
        return _cmd_status(chat_id)
    if name in ("usage", "用量", "token", "tokens"):
        return _cmd_usage(chat_id)
    if name in ("memory", "记忆", "记住"):
        return _cmd_memory(chat_id, args.strip())
    if name in ("help", "帮助", "指令", "?", "？"):
        return _HELP_TEXT
    if name in ("clear", "清空", "重置", "重置对话", "清空对话"):
        return _cmd_clear(chat_id)
    if name in ("new", "新对话", "新建对话", "开对话"):
        return _cmd_new(chat_id, args.strip())
    if name in ("rename", "改名", "重命名"):
        return _cmd_rename(chat_id, args.strip())
    if name in ("convs", "对话", "对话列表", "会话列表"):
        return _cmd_convs()
    return None
