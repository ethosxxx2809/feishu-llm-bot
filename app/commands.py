# -*- coding: utf-8 -*-
"""口令解析：/model、/search、/status 等。

设计约束：
- 只在 bot.handle_builtin_command 之前插一层；命中返回文本，不命中返回 None，
  交回原函数（继续管 /clear、/help）。
- 配置走热加载，改 config.json 后无需重启。
- 回复走飞书 text 消息，不渲染 Markdown，所以排版用纯文本和换行。
"""

from . import cli_bridge, config, store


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
                "vision": bool(p.get("vision")),
                "bare": bool(p.get("bare")),
                "note": str(p.get("note") or ""),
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
        from . import config

        cur = current_model_id(chat_id)
        cfg = config.load()
        img = (cfg.get("image") or {})
        vid = (cfg.get("video") or {})
        _order = {"kimi": 0, "ginka": 1}
        vis = sorted(
            [p for p in config.profiles() if p.get("vision")],
            key=lambda q: _order.get(q.get("id"), 9),
        )
        lines = ["聊天用哪个模型（只影响聊天问答，其他能力各自固定）："]

        def _row(i, p):
            mark = "●" if p["id"] == cur else "○"
            tag = "🆓" if p.get("tier") == "free" else ("🪓" if p.get("bare") else "💰")
            eye = " 👁" if p.get("vision") else ""
            line = f"  {mark} {i}. {tag} {p['label']}  ({p['model']}){eye}"
            if p.get("note"):
                line += f"\n        {p['note']}"
            return line

        normal = [(i, p) for i, p in enumerate(profiles, 1) if not p.get("bare")]
        bare = [(i, p) for i, p in enumerate(profiles, 1) if p.get("bare")]
        for i, p in normal:
            lines.append(_row(i, p))
        if bare:
            lines.append("  —— 风格档（拆掉大部分约束，直白、可能跑题）——")
            for i, p in bare:
                lines.append(_row(i, p))
        lines.append("")
        lines.append("固定分工（不用也不能换）：")
        lines.append(f"  🖼 看图 → {' → '.join(str(q.get('label')) for q in vis) or '未配置'}")
        lines.append(f"  🎨 画图 → 智谱 {(img.get('zhipu') or {}).get('model') or 'cogview-3-flash'}"
                     + ("（已关）" if img.get("enabled") is False else ""))
        lines.append(f"  🎬 视频 → 智谱 {vid.get('model') or 'cogvideox-flash'}"
                     + ("（已关）" if vid.get("enabled") is False else ""))
        lines.append("")
        lines.append("💰 付费按量计费；🪓 破甲风格档；👁 能看图。")
        lines.append("切换方式：/model 序号  或  /model 名称；发「能力路由」看卡片版")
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
    "res": "🔍 资源搜索（只找站，不调模型）",
    "think": "🧠 思考（先推理后结论）",
    "collab": "🧩 多模型协同（3 个模型并行 + 汇总）",
    "fast": "⚡ 速度（最快档 + 直答）",
    "normal": "普通模式（正常聊天，用当前选的模型）",
}
_MODE_ALIAS = {
    "res": "res", "资源": "res", "资源搜索": "res", "找资源": "res", "find": "res", "资源模式": "res", "资源搜索模式": "res",
    "think": "think", "思考": "think", "思考模式": "think", "深想": "think", "深层思考": "think", "深度思考": "think", "深思": "think", "想深点": "think", "深度": "think", "推理": "think", "deep": "think",
    "collab": "collab", "协同": "collab", "协同模式": "collab", "多模型协同": "collab", "多模型协同模式": "collab", "多模型": "collab", "协作": "collab", "multi": "collab",
    "fast": "fast", "速度": "fast", "快速模式": "fast", "速度模式": "fast", "快速": "fast", "速度模式": "fast", "speed": "fast", "快": "fast",
    "off": "normal", "关闭": "normal", "关闭模式": "normal", "普通模式": "normal", "正常模式": "normal", "取消模式": "normal", "正常": "normal", "normal": "normal", "普通": "normal",
}


def _cmd_mode(chat_id: str, args: str) -> str:
    cur = store.get(chat_id).get("mode") or "normal"
    a = (args or "").strip().lower()
    if not a:
        return (
            f"当前模式：{_MODE_LABEL.get(cur, cur)}\n"
            "切换：/mode res（资源搜索） /mode think（思考） /mode collab（多模型协同） /mode fast（速度） /mode off（关闭）\n"
            "直接说「普通模式」「资源模式」「思考模式」「速度模式」「关闭模式」也行。"
        )
    m = _MODE_ALIAS.get(a)
    if not m:
        return "没这个档位。可选：res（资源搜索）/ think（思考）/ collab（多模型协同）/ fast（速度）/ off（关闭）。"
    store.set_mode(chat_id, m)
    if m == "res":
        return ("已切到 🔍 资源搜索。直接发关键词就行：4K 电影、动漫、电子书、软件、种子。\n"
                "这个模式下不聊闲话、不调模型；要聊天就发 /mode off。")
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
    tag = "💰 付费 · "
    warn = ""
    if str(mid).startswith("deepseek-jb"):
        warn = "\n⚠️ 这是破甲实验档：走第三方中转，慢且可能跑题，日常建议 /model 1"
    try:
        _cap = min(int((config.llm() or {}).get("max_history_rounds") or 40), 14)
    except Exception:
        _cap = 14
    return (
        f"当前模型：{tag}{_label(mid)}（{mid}）\n"
        f"模式：{_MODE_LABEL.get(mode, mode)}\n"
        f"联网搜索：{'开启' if search_on else '关闭'}"
        f"{'' if connected else '（服务未接入）'}\n"
        f"上下文：当前 {_ctx_rounds(chat_id)} 轮（最多带最近 {_cap} 轮；更早内容会压缩成摘要）\n"
        f"指令：/model  /mode  /search  /status  /usage  /memory  /clear  /help" + warn
    )


_HELP_TEXT = """我可以这样用：

【直接聊】
发文字就行，不用加指令。
发图片我也能看：教材截图、错题、报错页面都行，可以配一句话问。
复杂题（分析、对比、计算、辨证这类）答完会自动复查一遍，有错直接改，没错不动。

【让我直接做事】
做文件：做一份关于「肥鱼机器人」的 PPT / Word / 表格（直接出文件，不聊天）
做 PPT/Word 可以带大纲：做一份 PPT，大纲：1. 背景 2. 功能 3. 下一步（会按规定章节写）
导出：把上一条整理成表格、把刚才做成 PPT（只排版，不重新生成）
找资源：找一部电影、下载 Photoshop、在哪看沙丘（走资源站，不聊版权）
注意：问「PPT 怎么做」这类问题仍会正常回答，不会强行出文件。

【画图】
画一张橘猫在窗台晒太阳
帮我画个赛博朋克风的城市夜景（也可以 /draw a cat on a desk）
每次「画…」会先问用不用免费：回「免费」走魔搭；回「不用免费」走方舟，方舟画不出来自动落智谱。
不想被问就在话里直接说「用免费」「用方舟」或「用智谱」。

【视频】
文生视频：生成视频：傍晚的海边，浪一层层推上岸
图生视频：发一张图 + 一句「让它跳起舞来」（图+字可以合在一条里发）
一次出 6 秒左右，约 1~4 分钟；免费模型带水印，同时只能跑一个。
想快就用：/视频 快 傍晚的海边，浪一层层推上岸（免费 Flash，约 60~90 秒，带水印）

【也可以直接说中文】
换模型、开联网、关联网、看用量、你记得什么、清空记忆、帮助
（整句话正好是这些词才当指令；带问号或带别的内容，会正常聊天，不会误触发）

【让我记住】
记住：我不吃辣
（必须带冒号或空格；只有这种明确说法才会写进记忆库）

【指令】
/panel   打开控制台卡片，切模型和联网都点按钮
/model   看模型列表；也可以 /model 2 直接切
/mode    五个档位：normal/off 普通（正常聊天）/ res 资源搜索（只找站不调模型）/ think 思考（先推理后结论）/ collab 多模型协同 / fast 速度
/search  联网开关：/search on、/search off
/status  现在用的哪个模型、联网开没开
/usage   这个会话花了多少 token（今天 / 近7天 / 近30天）
/memory  我记住的事；/memory del 2 删第2条；/memory clear 全清
/new 名字  新建一个对话（一个飞书群就是一个独立对话，上下文互不干扰）
/rename 名字  改当前对话的名字（单聊不能改，群可以）
/convs   看我有几个对话
/draw 描述  文生图，先问免费/付费（也可说「画一张…」）
/export  把上一条回答里的表格导成 Excel（也可说「导出表格」）
/word    把上一条回答整理成 Word（「导出Word」「整理成文档」）
/ppt     把上一条回答做成 PPT（「做成PPT」）
/clear   清空对话历史（长期记忆不清，要清用 /memory clear）
/help    这张清单"""


def _cmd_clear(chat_id: str) -> str:
    import bot
    from . import state

    with bot.HISTORY_LOCK:
        bot.HISTORY.pop(chat_id, None)
    try:
        state.PAGE_STATE.pop(chat_id, None)
        state.RESOURCE_STATE.pop(chat_id, None)
        state.CREATION_STATE.pop(chat_id, None)
        state.clear_summary(chat_id)
        from . import topic

        topic.reset(chat_id)
    except Exception:
        pass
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


def _cmd_wallet(chat_id: str) -> str:
    """/wallet：余量明细 + 各家充值入口，一条文字回完，不用开卡。"""
    from . import wallet

    d = wallet.summary(chat_id)
    lines = ["💰 余量", ""]
    links = wallet.TOPUP
    url_of = {
        "DeepSeek": links["deepseek"][1],
        "Kimi": links["kimi"][1],
        "GPT系(GINKA)": links["ginka"][1],
        "破甲 DS": links["ginka"][1],
        "智谱（图/视频）": links["zhipu"][1],
        "博查（联网搜索）": links["bocha"][1],
    }
    for name, bal, n in d["channels"]:
        got = str(bal).startswith(("¥", "$"))
        mark = "🟢" if got else "⚪"
        lines.append(f"{mark} {name}：{bal}（今天 {n} 次）")
        url = url_of.get(name)
        if url:
            lines.append(f"　　{url}")
    lines += ["", "余额缓存 2 分钟，博查按次计费、无余额接口，金额以上游账单为准。"]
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
    lines.append("提示：这里只记 token，金额以上游账单为准。")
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


_DRAW_HELP = (
    "🎨 画图怎么用\n"
    "· 直接说：「画一张八重神子站在霓虹街头」「把这张换成白裙子」\n"
    "· 带图发：图 + 你的要求，图会当参考图，人物保得住\n"
    "· 换笔触：/画风 厚涂（可选：动漫、赛博朋克、写实、电影感、3D、水彩、国风、像素、漫画、黏土、胶片）\n"
    "· 每次画图先问：免费（魔搭，0 元，60~80 秒）/ 不用免费（方舟，10~20 秒，失败自动落智谱 CogView-4）\n"
    "· 想跳过询问：句子里直接说「用免费」「用方舟」「用智谱」"
)
_VIDEO_HELP = (
    "🎬 视频怎么用\n"
    "· 文生视频：「生成一段视频：雨夜霓虹街头，镜头缓慢推进」\n"
    "· 图生视频：「把这张做成视频，镜头绕人物转一圈」（用你说的那张图当首帧）\n"
    "· 默认走智谱 CogVideoX-3，约 1~4 分钟；出完直接发回这个对话"
)
_REF_HELP = (
    "🖼 参考图规则（优先级从高到低）\n"
    "1. 你自己发的图 —— 直接当底图做图生图，最像\n"
    "2. 联网找的官方立绘 —— 只对人物/道具/动物去找，服装鞋场景不找\n"
    "3. 没有参考图 —— 才退回文生图（这时长相只能靠描述，会不太像）\n"
    "换衣服、换背景、换画风都在这套流程里做，人物五官/发型/瞳色不动。"
)


def _cmd_style(chat_id: str, args: str) -> str:
    from . import store, styles

    cur = store.get(chat_id).get("style") or ""
    a = (args or "").strip()
    if not a:
        head = f"当前画风：{cur}" if cur else "当前画风：跟随提示词（没设预设）"
        return head + "\n\n" + styles.list_text()
    if a in ("关", "关闭", "无", "默认", "off", "auto"):
        store.set_style(chat_id, "")
        return "已关掉画风预设，之后按你提示词里的说法画。"
    label = styles.label_of(a)
    if not label:
        return f"没有「{a}」这个预设。\n\n" + styles.list_text()
    store.set_style(chat_id, label)
    return f"✅ 画风已设成「{label}」：{styles.prompt_of(label)}\n人物的脸、发型、瞳色仍以参考图为准。"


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
    if name in ("wallet", "余量", "余额", "充值", "balance"):
        return _cmd_wallet(chat_id)
    if name in ("draw", "画图", "画一张", "生图"):
        # 只发 /draw 才给帮助；/draw 一只橘猫 这类带描述的放回主流程交给 imagegen
        return _DRAW_HELP if not args.strip() else None
    if name in ("video", "视频", "生成视频"):
        return _VIDEO_HELP if not args.strip() else None
    if name in ("ref", "参考图", "参考"):
        return _REF_HELP
    if name in ("style", "画风", "画风预设"):
        return _cmd_style(chat_id, args.strip())
    if name in ("check", "巡检"):
        from . import monitor
        return monitor.snapshot()
    if name in ("acu", "穴", "穴位"):
        from . import kb
        q = args.strip()
        r = kb.acu_region(q)
        if not r:
            return f"没查到「{q}」。可试：合谷 / LI4 / 足三里"
        import json as _j
        return "【%s】归经 %s｜靠近 %s\n坐标 L (%0.1f, %0.1f, %0.1f) mm\n%s" % (
            r["name"], kb.acu_lookup(q)["meridian"], r["bone"], r["x"], r["y"], r["z"],
            "双侧" if len(kb.acu_lookup(q)["sides"]) == 2 else "单侧")
    if name in ("fang", "方", "方剂"):
        from . import kb
        q = args.strip()
        c = kb.fangji_card(q)
        return c or f"标准汤头歌诀库里没有「{q}」"
    if name in ("char", "角色"):
        from . import chars
        k, t = chars.find(args.strip())
        return f"{k}：{t}" if k else chars.list_all()
    if name in ("refs", "参考图库"):
        from . import refs
        sub, _, rest = args.strip().partition(" ")
        sub = sub.strip()
        if sub in ("存", "save"):
            nm, _, url = rest.strip().partition(" ")
            try:
                return refs.save(nm, url.strip())
            except Exception as exc:
                return f"⛔ {exc}"
        if sub in ("删", "delete", "rm"):
            return refs.delete(rest.strip())
        if sub in ("列表", "list", "ls", ""):
            return refs.list_all()
        return "用法：/参考图 存 名字 https://图片地址 ｜ /参考图 列表 ｜ /参考图 删 名字"
    if name in ("media", "媒体"):
        import threading
        from . import charts, convs, media
        sub, _, rest = args.strip().partition(" ")
        items = [x for x in rest.split() if x]
        if sub not in ("gif", "GIF", "压缩", "compress", "封面", "cover", "拼图", "grid"):
            return "用法：/媒体 gif <地址> ｜ 压缩 ｜ 封面 ｜ 拼图 <图1> <图2> ..."

        def _work():
            try:
                if sub in ("gif", "GIF"):
                    path = media.to_gif(items[0])
                elif sub in ("压缩", "compress"):
                    path = media.compress(items[0])
                elif sub in ("封面", "cover"):
                    path = media.cover(items[0])
                else:
                    path = media.grid(items)
                key = charts._upload(path)
                if not key:
                    raise RuntimeError("上传飞书失败")
                convs._call("POST", "/im/v1/messages?receive_id_type=chat_id",
                            json={"receive_id": chat_id, "msg_type": "image",
                                  "content": __import__("json").dumps({"image_key": key})})
            except Exception as exc:
                convs.send_text(chat_id, f"⛔ 媒体处理失败：{exc}")

        threading.Thread(target=_work, daemon=True).start()
        return f"⏳ 开始{('拼图' if sub in ('拼图','grid') else sub)}，好了会直接发你，这期间可以继续聊。"
    if name in ("cli", "命令行"):
        admin_chat = str((config.load().get("feishu") or {}).get("admin_chat_id") or "").strip()
        if not admin_chat or chat_id != admin_chat:
            return "⛔ /cli 只允许管理员单聊使用（在 config.json 的 feishu.admin_chat_id 配置）。"
        parts = args.strip().split()
        if not parts or parts[0] == "probe":
            return cli_bridge.probe()
        return cli_bridge.run(parts[0], parts[1:])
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
