# -*- coding: utf-8 -*-
"""模型路由：让 bot 以为在跟一个 OpenAI 客户端说话，实际按会话选档案、按顺序试 key。

对 bot.py 完全无侵入：只替换 bot.llm_client 这一个对象，它只需要提供
    llm_client.chat.completions.create(**kwargs) -> 带 .choices[0].message.content 的对象

档案来自 config.json 的 llm_profiles（热加载，改完不用重启）：
    {"id","label","base_url","model","api_keys":[...], "max_output_tokens"?, "temperature"?}
api_keys 支持多个，主 key 失败自动换下一个。
"""

import copy
import logging
import re
import threading

from openai import OpenAI

from . import config, ctl, search, store

log = logging.getLogger("feiyu.router")

# 会话上下文：由 main.py 在处理消息前写入，供 create() 读取
_CTX = threading.local()

_clients = {}
_clients_lock = threading.Lock()

# 免费池不稳（排队、断流、空回复）时自动顶上的付费档案：快、中文稳
_FALLBACK_ID = "kimi"

# 寒暄/应答不联网：没信息量，还白花 2-4 秒
_GREET = re.compile(
    r"^(在吗|在不在|在么|你好|您好|嗨|哈+|哈哈+|嘿嘿|好的|好|行吧|嗯+|哦+|谢谢|谢了|收到|明白|知道了|ok|okay|早安|晚安|拜拜|再见|吃了吗|睡了|现在还好吗|还好吗|最近好吗|最近怎么样|你还好吗|怎么样了|还行吗)[!！。.~～…？?\s]*$",
    re.I,
)


# 联网开关打开时也按问题类型分流，而且默认"不搜"：
# 只有明确带时效/实时信号的问题才值得花那 2-4 秒。判不准就不搜，模型自己答；
# 想强制联网，在问题里写"搜一下 / 查一下"，或直接发链接。
# 假设句、对话引用里出现"明天/昨天"是修辞，不是真要实时信息
_HYPOTHETICAL = re.compile(r"(如果|假如|要是|假设|想象|猜猜|会不会|万一|世界末日|虚构|写个故事|设想|有一天)")
_QUOTE = re.compile(r"(你说过|你刚才|你昨天|你上次|我说过|我刚才|之前说|你记得|我跟你说过)")

_MUST_SEARCH = re.compile(
    r"(今天|今晚|昨天|明天|本周|本月|今年|最新|最近|现在|实时|新闻|头条|热点|"
    r"价格|多少钱|汇率|股价|金价|油价|天气|气温|比分|赛程|票房|"
    r"上映|开售|发布|上市|政策|规定|"
    r"地址|电话|官网|在哪|哪里买|怎么去|"
    r"搜一下|查一下|搜搜|网上|百度|谷歌|"
    r"https?://|www\.)"
)


def _last_user(payload) -> str:
    for m in reversed((payload or {}).get("messages") or []):
        if m.get("role") == "user":
            return str(m.get("content") or "")
    return ""


def _should_self_check(q: str) -> bool:
    """只有思维量大 / 复杂的问题才值得多花一次调用去复查。"""
    q = str(q or "").strip()
    if len(q) < 6 or _BRIEF.search(q):
        return False
    return bool(_DEEP.search(q)) or len(q) >= 40


def _clean_answer(text: str) -> str:
    """出站前清洗：去掉模型自报标记和 AI 腔开场白。"""
    t = str(text or "")
    t = re.sub(r"^\s*\[NEED_SEARCH\][^\n]*\n?", "", t)
    t = re.sub(r"^\s*\[NEED_CLARIFY\]\s*", "", t)
    t = re.sub(r"^(作为一个|作为)(AI|人工智能|语言模型|大语言模型)[^。\n]{0,40}[。，,]\s*", "", t)
    t = re.sub(r"^(好的|当然|没问题|可以的|行)[，,。！!\s]+", "", t)
    # 讨好式开场：好问题 / 问得好 / 让我来帮你分析
    t = re.sub(r"^(好问题|这个问题(很|非常)?(好|不错|有意思)|问得好)[！!，,。\s]*", "", t)
    t = re.sub(r"^(让我(来)?(帮你|为你)?(分析|看看|想想|梳理|解答)|下面(我)?(来)?(帮你|为你))[：:，,]?\s*", "", t)
    # 客套尾巴：希望对你有帮助 / 有问题随时问我 / 祝你顺利
    t = re.sub(r"(希望(对你|这|以上)?(有|有所)?(帮助|用)|如果(你)?(还)?有(什么)?(其他|别的)?(问题|疑问)[^。\n]{0,24}(随时|尽管|再)[^。\n]{0,12}|还有(什么|别的)(可以|能)?(帮|为)你[^。\n]{0,12}|祝你[^。\n]{0,20})[。！!？?]?\s*$", "", t)
    t = re.sub(r"(希望(对你|这|以上)?(有|有所)?(帮助|用)|如果(你)?(还)?有(什么)?(其他|别的)?(问题|疑问)[^。\n]{0,24}(随时|尽管|再)[^。\n]{0,12})[。！!？?]\s*", "", t)
    return t.strip() or str(text or "")


_BRIEF = re.compile(r"一句话|简短|简要|简述|简单说|概括|别废话|短一点|短点|精简|只要结论")
_DEEP = re.compile(
    r"为什么|为啥|怎么办|怎么做|怎么理解|怎么算|怎么选|怎么判断|怎么改|怎么治|"
    r"如何(做|办|理解|计算|选择|判断|解决|推导)|分析|对比|比较|区别|优缺点|方案|"
    r"推导|证明|计算|步骤|规划|诊断|辨证|病机|开方|思路|评估|推理|选哪个|哪个更"
)


def _should_search(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if not re.search(r"[\u4e00-\u9fa5A-Za-z0-9]", t):
        return False
    if _GREET.match(t):
        return False
    if _HYPOTHETICAL.search(t) or _QUOTE.search(t):
        return False
    return bool(_MUST_SEARCH.search(t))


def bind_chat(chat_id: str) -> None:
    _CTX.chat_id = chat_id


def _profile_map() -> dict:
    return {p.get("id"): p for p in config.profiles() if p.get("id")}


def _current_profile() -> dict:
    profiles = _profile_map()
    chat_id = getattr(_CTX, "chat_id", None)
    picked = store.get(chat_id)["model"] if chat_id else None
    if picked and picked in profiles:
        return profiles[picked]
    if profiles:
        return next(iter(profiles.values()))
    llm = config.llm()
    return {
        "id": "default",
        "label": "默认",
        "base_url": llm.get("base_url"),
        "model": llm.get("model"),
        "api_keys": [llm.get("api_key")],
    }


def _client_for(
    base_url: str,
    api_key: str,
    timeout: int,
    extra_headers: tuple = (),
    direct: bool = False,
    no_auth: bool = False,
    max_retries: int = 2,
) -> OpenAI:
    key = (base_url, api_key, timeout, extra_headers, direct, no_auth, max_retries)
    with _clients_lock:
        cli = _clients.get(key)
        if cli is None:
            # max_retries=0：免费池不稳，重试 2 次会把 14 秒拖成 50 多秒，不如早点降级
            kwargs = {"api_key": api_key, "base_url": base_url, "timeout": timeout, "max_retries": max_retries}
            if extra_headers:
                kwargs["default_headers"] = dict(extra_headers)
            if direct or no_auth:
                import httpx

                hooks = None
                if no_auth:
                    def _strip_auth(request):
                        # 免密网关（如 Kilo 免费池）收到 Authorization 反而 401
                        request.headers.pop("authorization", None)

                    hooks = {"request": [_strip_auth]}
                # direct：绕开系统代理（HTTP_PROXY 抖动时用）
                kwargs["http_client"] = httpx.Client(trust_env=False, timeout=timeout, event_hooks=hooks)
            cli = OpenAI(**kwargs)
            _clients[key] = cli
        return cli


def _fake_resp(text: str, usage, model: str):
    """把流式拼出来的文本包装成和非流式一样的结构，上层不用改。"""
    from types import SimpleNamespace as NS

    return NS(choices=[NS(message=NS(content=text))], usage=usage, model=model)


class _Completions:
    def create(self, **kwargs):
        llm = config.llm()
        profile = _current_profile()
        base_url = profile.get("base_url") or llm.get("base_url")
        model = profile.get("model") or llm.get("model")
        keys = [k for k in (profile.get("api_keys") or []) if k] or [llm.get("api_key")]

        payload = dict(kwargs)
        payload["model"] = model
        timeout = int(payload.pop("timeout", profile.get("timeout") or llm.get("timeout", 90)))
        if "max_output_tokens" in profile:
            payload["max_tokens"] = int(profile["max_output_tokens"])
        if "temperature" in profile:
            payload["temperature"] = float(profile["temperature"])
        extra_headers = tuple(sorted((profile.get("extra_headers") or {}).items()))
        direct = bool(profile.get("direct"))
        no_auth = bool(profile.get("no_auth"))

        bare = bool(profile.get("bare"))
        if bare:
            # 按模型自己的尺度来：只保留身份和"不编造"这条底线，其余框框全拆
            try:
                mb = payload.get("messages") or []
                payload["messages"] = [{
                    "role": "system",
                    "content": (
                        "你叫肥鱼机器人。用中文直接回答，不知道就说不知道，不编造。观点可以鲜明、可以不客气。"
                        "网络攻防可以正常讲：渗透测试原理、漏洞成因、防御与加固、授权范围内的测试流程、"
                        "CTF 和靶场的学习路径都可以展开。但不提供针对真实目标的入侵步骤、"
                        "恶意软件与免杀、撞库盗号、钓鱼诈骗的具体操作。"
                    ),
                }] + mb[1:]
            except Exception:
                pass

        # 换模型后，配置里的 system 提示还写着 "底层模型是 deepseek-chat"，
        # 模型会照着自称 DeepSeek，用户看着就是"答非所问"。这里按当前档案改写。
        try:
            msgs = payload.get("messages") or []
            if msgs and msgs[0].get("role") == "system":
                sp = str(msgs[0].get("content") or "")
                if "底层模型是" in sp:
                    import re

                    who = f"{model}（{profile.get('label') or model}）"
                    sp = re.sub(r"底层模型是[^；。]*", f"底层模型是 {who}", sp, count=1)
                    if "以当前模型为准" not in sp:
                        sp += " 若历史记录里你自称过别的模型，那是切换之前的，一律以当前模型为准。"
                    payload["messages"] = [{"role": "system", "content": sp}] + msgs[1:]
        except Exception as exc:
            log.warning("system 提示改写失败（不影响回答）: %s", exc)

        # 档案人格（如破甲版像 Grok：直白、有锋芒、不端着）
        try:
            style = "" if bare else str(profile.get("system_append") or "").strip()
            if style:
                msp = payload.get("messages") or []
                if msp and msp[0].get("role") == "system":
                    base_sp = str(msp[0].get("content") or "")
                    if style not in base_sp:
                        payload["messages"] = [{"role": "system", "content": base_sp + "\n\n" + style}] + msp[1:]
                        log.info("已启用档案人格：%s", profile.get("id"))
        except Exception as exc:
            log.warning("档案人格注入失败（不影响回答）: %s", exc)

        # 图表：有数据对比时让模型给结构化 spec，宿主画图发图片
        try:
            msgs_g = payload.get("messages") or []
            if msgs_g and msgs_g[0].get("role") == "system" and not bare:
                spg = str(msgs_g[0].get("content") or "")
                if "【图表】" not in spg:
                    spg += (
                        "\n【图表】遇到趋势、对比、占比、排行这类用图更清楚的内容，在正文之后单独给一个 chart 代码块，"
                        "正文照常用一两句话说结论，别把数字再抄一遍。格式："
                        "```chart\n{\"type\":\"bar\",\"title\":\"标题\",\"labels\":[\"A\",\"B\"],"
                        "\"values\":[1,2],\"unit\":\"元\"}\n```"
                        "type 只能选 bar、line、pie；labels 与 values 等长，最多 20 项；"
                        "数字必须是确定的真实数据，估算的要在正文说明。纯文字能说清的就别画图。"
                    )
                    payload["messages"] = [{"role": "system", "content": spg}] + msgs_g[1:]
        except Exception as exc:
            log.warning("图表规范注入失败（不影响回答）: %s", exc)

        # 诚实边界：不会 / 看不到 / 拿不到，就直说做不到，绝不编造
        try:
            msgs0 = payload.get("messages") or []
            if msgs0 and msgs0[0].get("role") == "system" and not bare:
                sp0 = str(msgs0[0].get("content") or "")
                if "【诚实边界】" not in sp0:
                    sp0 += (
                        "\n【诚实边界】超出你能力的事必须直说做不到，并给出一个替代办法："
                        "看不到图片（对话里没有真实图片内容时）、访问不了链接、拿不到实时数据、"
                        "执行不了设备操作，都属于做不到。绝不编造结果、绝不假装已经完成、"
                        "绝不拿更早的对话内容冒充当前问题的答案。"
                    )
                    payload["messages"] = [{"role": "system", "content": sp0}] + msgs0[1:]
        except Exception as exc:
            log.warning("诚实边界注入失败（不影响回答）: %s", exc)

        # 历史按字符预算裁剪：10 轮长回答能堆到几万 token，越聊越慢、还可能超上下文报 400
        try:
            msgs = payload.get("messages") or []
            budget = int(profile.get("history_chars") or llm.get("history_chars") or 36000)
            max_msgs = int(llm.get("max_history_rounds") or 40) * 2
            if len(msgs) > 2:
                head = msgs[:1] if msgs[0].get("role") == "system" else []
                tail = msgs[1:] if head else list(msgs)
                tail = tail[-max_msgs:]  # 先按轮数留，字数超了再往回收
                keep, used = [], 0
                for m in reversed(tail):
                    c = str(m.get("content") or "")
                    if keep and used + len(c) > budget:
                        break
                    keep.append(m)
                    used += len(c)
                keep.reverse()
                new = head + keep
                if len(new) < len(msgs):
                    log.info("历史裁剪：%d → %d 条（约 %d 字）", len(msgs), len(new), used)
                payload["messages"] = new
        except Exception as exc:
            log.warning("历史裁剪失败（不影响回答）: %s", exc)

        # 长期记忆：固定最多 30 条、每条 300 字，注入 system 提示；开关在 features.memory
        try:
            mem_chat = getattr(_CTX, "chat_id", None)
            if mem_chat and config.features().get("memory", True):
                mem = store.memory_list(mem_chat, limit=30, recent=True)
                if mem:
                    block = (
                        "【长期记忆】以下是用户让你记住的事实，回答涉及相关内容时必须遵守，违反视为答错：\n"
                        + "\n".join(f"- {c}" for _mid, c in mem)
                    )
                    m = payload.get("messages") or []
                    if m and m[-1].get("role") == "user":
                        # 小模型对最后一条 user 消息最敏感，放这里遵守度明显更高
                        m[-1]["content"] = block + "\n\n" + str(m[-1].get("content") or "")
                        payload["messages"] = m
                    else:
                        payload["messages"] = m[:1] + [{"role": "system", "content": block}] + m[1:]
                    log.info("注入长期记忆 %d 条", len(mem))
        except Exception as exc:
            log.warning("记忆注入失败（不影响回答）: %s", exc)


        # 联网层：会话开关打开时先检索再把资料塞进上下文；任何失败都不影响正常回答
        chat_id = getattr(_CTX, "chat_id", None)
        feats = config.features()
        mode = ((store.get(chat_id).get("mode") if chat_id else "normal") or "normal").lower()

        # 速度模式：换最快档、限长、要求直答；联网开关不动，由用户决定
        if mode == "fast" and not bare:
            try:
                fast_p = _profile_map().get("deepseek")
                if fast_p and fast_p.get("id") != profile.get("id"):
                    profile = fast_p
                    payload["model"] = fast_p.get("model")
                    log.info("速度模式：切到 %s", profile.get("id"))
                payload["max_tokens"] = min(int(payload.get("max_tokens") or 2048), 1200)
                mf = payload.get("messages") or []
                if mf and mf[0].get("role") == "system":
                    payload["messages"] = [{
                        "role": "system",
                        "content": str(mf[0].get("content") or "")
                        + "\n【速度模式】直接给结论，最多三句话；不展开、不列清单、不加铺垫。",
                    }] + mf[1:]
            except Exception as exc:
                log.warning("速度模式配置失败（按原样回答）: %s", exc)

        # 思考模式：所有问题都先摆推理过程，再给结论；输出额度放宽
        if mode == "think" and not bare:
            try:
                mt = payload.get("messages") or []
                if mt and mt[-1].get("role") == "user":
                    cur_t = str(mt[-1].get("content") or "")
                    if "【推理】" not in cur_t:
                        mt[-1]["content"] = (
                            "（思考模式：先分步推理，再给结论。先用【推理】写清已知条件和 2-6 步推导，"
                            "每步一句话，发现前面想错了可以纠正；再用【结论】给最终答案。"
                            "推理不要省略，也不要复述结论。）\n\n" + cur_t
                        )
                        payload["messages"] = mt
                payload["max_tokens"] = max(int(payload.get("max_tokens") or 2048), 3000)
            except Exception as exc:
                log.warning("思考模式配置失败（按原样回答）: %s", exc)

        # 联网开关只听会话设置，任何模式都不替用户关
        search_on = bool(chat_id and feats.get("search") and store.get(chat_id)["search"])
        searched = False
        try:
            if search_on:
                msgs = payload.get("messages") or []
                users = []
                for m in reversed(msgs):
                    if m.get("role") == "user":
                        t = str(m.get("content") or "").strip()
                        if t:
                            users.append(t)
                            if len(users) >= 2:
                                break
                query = users[0] if users else ""
                if query and len(users) >= 2 and len(query) <= 15:
                    # 短指代（"它呢""这个怎么样"）带上上一句，检索才不跑偏
                    query = f"{users[1][-80:]} {query}"
                if query and _should_search(users[0]):
                    search_query = search.rewrite_query(query)
                    if search_query != query:
                        log.info("检索词改写：%s → %s", query[:40], search_query[:60])
                    results = search.search(
                        search_query,
                        int(feats.get("search_max_results", 5)),
                        feats.get("search_provider"),
                    )
                    ctx = search.format_for_prompt(results)
                    if ctx:
                        head = msgs[:1] if msgs and msgs[0].get("role") == "system" else []
                        payload["messages"] = (
                            head + [{"role": "system", "content": ctx}] + msgs[len(head):]
                        )
                        log.info("联网检索：%d 条结果，已并入上下文", len(results))
                        searched = True
        except Exception as exc:  # 搜索挂了照常回答
            log.warning("联网检索失败，按无联网继续: %s", exc)

        # 关键词判「不搜」时，给模型留一个自己要求联网的口子：
        # 它要是发现必须实时信息才能答准，就回 [NEED_SEARCH] 关键词，这里补搜后再答一次。
        if search_on and not searched:
            try:
                m0 = payload.get("messages") or []
                hint = {
                    "role": "system",
                    "content": "回答前先自检：如果需要实时信息（最新新闻、价格、天气、赛程）才能答准，"
                               "只输出一行：[NEED_SEARCH] 检索关键词；"
                               "如果问题含糊、缺关键信息没法答准，只输出一行：[NEED_CLARIFY] 你要问用户的那句话；"
                               "能凭已有知识答准就正常回答，不要带任何标记。",
                }
                payload["messages"] = m0[:1] + [hint] + m0[1:]
            except Exception:
                pass

        # 复杂问题加一行推理要求：系统提示里原本强调"先给结论、简洁"，
        # 模型会跳过推导直接甩答案，看起来就像没有推理能力
        try:
            mdeep = payload.get("messages") or []
            if mdeep and mdeep[-1].get("role") == "user":
                cur = str(mdeep[-1].get("content") or "")
                if not bare and mode != "fast" and _DEEP.search(cur) and not _BRIEF.search(cur) and "需要推理" not in cur:
                    mdeep[-1]["content"] = (
                        "（这题需要推理：先列出已知条件和约束，再分 2-5 步推导，每步一句话，"
                        "最后给结论；不许跳步。）\n\n" + cur
                    )
                    payload["messages"] = mdeep
                    log.info("已注入推理要求")
        except Exception as exc:
            log.warning("推理要求注入失败（不影响回答）: %s", exc)
