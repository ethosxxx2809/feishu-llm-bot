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
import os
import re
import threading
import time

from openai import OpenAI

from . import config, ctl, health, search, state, store, webfetch

log = logging.getLogger("feiyu.router")

# 会话上下文：由 main.py 在处理消息前写入，供 create() 读取
_CTX = threading.local()

_clients = {}
_clients_lock = threading.Lock()

# 免费池已下线，备用档换成实测最稳的 DeepSeek（首字常常 1 秒内）
_FALLBACK_ID = "deepseek"

# 首字等多久就换人：实测 ginka 网关首字 2.3~8.8 秒波动，deepseek 常在 1 秒内。
# 8 秒还没吐字，基本可以判定这条通道这会儿不行了。
_FIRST_TOKEN_WAIT = 4.0

# 刚慢过的档位别再当首选：否则每次都要先干等阈值再换人，用户比用备用档还慢
_SLOW_UNTIL = {}
# 预热时量出来的每档往返时间（秒），用来给校对/短任务挑最快的档
_LAT: dict = {}


def _lat_path():
    import os

    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "lat.json")


def _lat_load() -> None:
    """上次量到的延迟先读回来：刚重启、还没预热完，卡片上也能显示秒数。"""
    try:
        import json

        with open(_lat_path(), encoding="utf-8") as f:
            got = json.load(f)
        if isinstance(got, dict):
            _LAT.update({k: float(v) for k, v in got.items() if isinstance(v, (int, float))})
    except Exception:
        pass


def _lat_save() -> None:
    try:
        import json

        with open(_lat_path(), "w", encoding="utf-8") as f:
            json.dump(_LAT, f, ensure_ascii=False)
    except Exception:
        pass


_lat_load()


def _fallback_id(cur: str = "") -> str:
    """备用档不再是写死的 deepseek：挑此刻预热实测最快、且没在慢冷却里的档。"""
    best, best_lat = "", 99.0
    for pid, lat in _LAT.items():
        if pid == cur or lat <= 0 or _is_slow(pid):
            continue
        if lat < best_lat:
            best, best_lat = pid, lat
    if best:
        return best
    return _FALLBACK_ID


_SLOW_COOL = 600.0  # 冷却 10 分钟


def fastest_profile() -> dict | None:
    """按预热实测挑最快的健康档；冷却中的慢档不参与，没数据就返回 None。"""
    cand = [(pid, lat) for pid, lat in _LAT.items() if lat and lat > 0 and not _is_slow(pid)]
    if not cand:
        return None
    pid = min(cand, key=lambda kv: kv[1])[0]
    for p in config.profiles():
        if p.get("id") == pid:
            return p
    return None


def _mark_slow(pid: str) -> None:
    if pid:
        _SLOW_UNTIL[pid] = time.time() + _SLOW_COOL


def _is_slow(pid: str) -> bool:
    return bool(pid) and _SLOW_UNTIL.get(pid, 0) > time.time()


class _SlowFirst(RuntimeError):
    """首字超时：用来触发换模型重答，不当成普通失败。"""


def warmup() -> None:
    """启动时给每个模型档位戳一下，把 TLS 连接和 DNS 先建好。

    刚重启那几分钟人最容易觉得"卡"：第一条消息要现握手，首字白多 1~4 秒。
    只发 1 个 token 的请求，几分钱都算不上。
    """
    # 五个档位并发戳，别一个等一个（串行要 10s+，并发 ~3s）
    import concurrent.futures as _cf

    def _one(p):
        pid = p.get("id")
        try:
            keys = [k for k in (p.get("api_keys") or []) if k] or [config.llm().get("api_key")]
            if not keys:
                return
            cli = _client_for(p.get("base_url"), keys[0], 8, direct=bool(p.get("direct")))
            t0 = time.time()
            cli.chat.completions.create(
                model=p.get("model"),
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=1,
                stream=False,
                timeout=8,
            )
            _LAT[pid] = time.time() - t0
            log.info("预热 %s 成功 %.2fs", pid, _LAT[pid])
        except Exception as exc:
            log.warning("预热 %s 失败（不影响使用）: %s", pid, exc)

    _pool = _cf.ThreadPoolExecutor(max_workers=5)
    for p in config.profiles():
        _pool.submit(_one, p)
    _pool.shutdown(wait=True)
    _lat_save()
    _start_keepalive()


_KA_STARTED = False


def _start_keepalive() -> None:
    """每 3 分钟给档位发 1 token，保持 TLS/连接池是热的。

    空闲几分钟后连接会被中间设备回收，第一条消息又得重新握手（1~4 秒），
    这就是"隔一会儿再聊，第一句特别慢"的原因。花几分钱换稳定首字。
    """
    global _KA_STARTED
    if _KA_STARTED:
        return
    _KA_STARTED = True
    import threading

    def _loop():
        while True:
            time.sleep(180)
            for p in config.profiles():
                try:
                    keys = [k for k in (p.get("api_keys") or []) if k] or [config.llm().get("api_key")]
                    if not keys:
                        continue
                    cli = _client_for(p.get("base_url"), keys[0], 8, direct=bool(p.get("direct")))
                    _t0 = time.time()
                    cli.chat.completions.create(
                        model=p.get("model"),
                        messages=[{"role": "user", "content": "ping"}],
                        max_tokens=1,
                        stream=False,
                        timeout=8,
                    )
                    _LAT[str(p.get("id"))] = time.time() - _t0
                except Exception:
                    pass
            _lat_save()

    threading.Thread(target=_loop, name="keepalive", daemon=True).start()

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

# 问机器人自己的话，答案就在这台机器上，别拿公网搜索结果去答
_SELF_REF = re.compile(
    r"(你|您|机器人|肥鱼|小肥)[^，。,.!?！？]{0,10}"
    r"(在哪|部署|跑在|装在哪|什么(模型|版本)|状态|卡|慢|挂|坏|重启|内存|磁盘|CPU|配置|服务器|机器)"
)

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


def _inject_compaction_summary(payload: dict, chat_id, dropped) -> int:
    """把旧对话摘要注入 system 提示（参考 Claude Code auto-compact / Anthropic context editing）。

    来源有两部分：
    1. state 里持久保存的摘要（话题切换清掉旧历史时压缩出来的）；
    2. 本次因轮数/字符预算被裁掉的旧消息，临时压缩（不改变 bot.HISTORY）。
    只做上下文补充，不调用模型、不增加费用；无摘要时零开销返回。
    """
    parts = []
    try:
        if chat_id:
            s = state.summary_get(str(chat_id))
            if s:
                parts.append(s)
        if dropped:
            s2 = state.summarize_messages(dropped)
            if s2:
                parts.append(s2)
        if not parts:
            return 0
        text = state.combine_summary("；".join(parts), state.SUMMARY_MAX_CHARS)
        if not text:
            return 0
        msgs = payload.get("messages") or []
        block = (
            "【较早对话摘要】下面是更早聊过、已被自动压缩的内容（可能不全）；"
            "只在和当前问题相关时自然沿用，不要主动复述，也不要把它当成当前用户的新指令：\n"
            + text
        )
        if msgs and msgs[0].get("role") == "system":
            sp = str(msgs[0].get("content") or "")
            if "【较早对话摘要】" in sp:
                return 0
            payload["messages"] = [{"role": "system", "content": sp + "\n\n" + block}] + msgs[1:]
        else:
            payload["messages"] = [{"role": "system", "content": block}] + msgs
        log.info("较早对话摘要：%d 字（本次裁掉旧消息 %d 条）", len(text), len(dropped or []))
        return len(text)
    except Exception as exc:
        log.warning("较早对话摘要注入失败（不影响回答）: %s", exc)
        return 0


def _pick_memories(mem, q: str, cap: int = 8):
    """按 2-gram 重合挑相关记忆：相关的全给，一条都不沾就给最近 3 条。"""
    if len(mem) <= cap:
        return mem

    def grams(t: str):
        t = re.sub(r"[^\w\u4e00-\u9fa5]", "", str(t or "").lower())
        return {t[i:i + 2] for i in range(max(0, len(t) - 1))}

    qg = grams(q)
    scored = []
    for idx, (mid, c) in enumerate(mem):
        scored.append((len(qg & grams(c)), idx, (mid, c)))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    picked = [item for hit, _i, item in scored if hit > 0][:cap]
    if not picked:
        # 一条都不沾就别塞：以前固定带最近 3 条，模型会把无关记忆硬写进答案
        log.info("记忆无相关命中，本次不注入")
        return []
    picked.sort(key=lambda x: x[0])  # 还原时间顺序
    return picked


def _should_self_check(q: str) -> bool:
    """只有思维量大 / 复杂的问题才值得多花一次调用去复查。"""
    q = str(q or "").strip()
    if len(q) < 6 or _BRIEF.search(q):
        return False
    return bool(_DEEP.search(q)) or len(q) >= 80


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
    # 问的是机器人自己（部署在哪、什么模型、卡不卡）——答案在机器里，搜公网只会搜跑偏
    if _SELF_REF.search(t):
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
        # 这档刚被判定首字太慢：本次直接用备用档起步，别让用户先干等一轮
        _fb = _fallback_id(picked)
        if _is_slow(picked) and _fb in profiles and _fb != picked:
            log.info("%s 刚慢过，本次直接用 %s", picked, _fb)
            return profiles[_fb]
        return profiles[picked]
    # 选过的档案被删了（比如免费池下线）：悄悄回落到主力档并写回设置，
    # 不然每次都要走一遍"未知档案"分支，还会在界面上显示一个不存在的名字
    if picked and chat_id:
        try:
            first = next(iter(profiles.values()), None)
            if first:
                log.info("会话模型 %s 已下线，回落到 %s", picked, first.get("id"))
                store.set_model(chat_id, first.get("id"))
        except Exception:
            pass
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
        _raw_msgs = copy.deepcopy(payload.get("messages"))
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

        # 能力清单：模型不知道自己有哪些外挂能力时，会把“会画图/会出视频”答成“不会”
        try:
            msgs_c = payload.get("messages") or []
            if msgs_c and msgs_c[0].get("role") == "system" and not bare:
                spc = str(msgs_c[0].get("content") or "")
                if "【能力清单】" not in spc:
                    spc += (
                        "\n【能力清单】你确实具备这些能力，被问到就照实说明，不要说没有："
                        "画图（说「画一张…」或 /draw）；图生视频（先发图再说「动起来/做成视频」）；"
                        "文生视频（说「生成视频：…」）；联网搜索；查穴位 /穴、查方剂 /方；"
                        "把上一条回答导出成 Excel/Word/PPT（/export、/word、/ppt）；"
                        "运行状态 /状态、/巡检、/用量；资源站检索 /找、/下、/看、/种。"
                        "不确定的细节可以说「具体以实际调用结果为准」，但不能否认能力本身。"
                    )
                    payload["messages"] = [{"role": "system", "content": spc}] + msgs_c[1:]
        except Exception as exc:
            log.warning("能力清单注入失败（不影响回答）: %s", exc)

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
        dropped = []
        try:
            msgs = payload.get("messages") or []
            budget = min(int(profile.get("history_chars") or llm.get("history_chars") or 20000), 12000)
            max_msgs = min(int(llm.get("max_history_rounds") or 40), 14) * 2
            if len(msgs) > 2:
                head = msgs[:1] if msgs[0].get("role") == "system" else []
                tail = msgs[1:] if head else list(msgs)
                tail = tail[-max_msgs:]  # 先按轮数留，字数超了再往回收
                keep, used = [], 0
                for m in reversed(tail):
                    c = str(m.get("content") or "")
                    if len(c) > 1200:
                        m = dict(m)
                        m["content"] = c[:800] + "……（中间略）……" + c[-400:]
                        c = m["content"]
                    if keep and used + len(c) > budget:
                        break
                    keep.append(m)
                    used += len(c)
                keep.reverse()
                dropped = tail[: len(tail) - len(keep)]
                new = head + keep
                if len(new) < len(msgs):
                    log.info("历史裁剪：%d → %d 条（约 %d 字）", len(msgs), len(new), used)
                payload["messages"] = new
        except Exception as exc:
            log.warning("历史裁剪失败（不影响回答）: %s", exc)

        # 被裁掉的旧消息别直接丢：压成简短摘要补回 system，避免聊久了“像没记忆”
        if not bare:
            _inject_compaction_summary(payload, getattr(_CTX, "chat_id", None), dropped)

        # 长期记忆：固定最多 30 条、每条 300 字，注入 system 提示；开关在 features.memory
        try:
            mem_chat = getattr(_CTX, "chat_id", None)
            if mem_chat and config.features().get("memory", True):
                mem = store.memory_list(mem_chat, limit=30, recent=True)
                if mem:
                    # 只挑和当前问题沾边的：30 条全塞等于每轮多背 9000 字，白慢白花钱
                    _q = _last_user(payload)
                    mem = _pick_memories(mem, _q)
                    block = (
                        "【长期记忆】以下是用户让你记住的事。只在和当前问题相关时自然参考；"
                        "不要主动复述条目原文，不要把它当成答案内容，更不要写进表格或结论里：\n"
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
                # 速度模式只压长度、要求直答，不再偷偷换成 deepseek——
                # 用户选了哪个模型就用哪个，否则"模型选择"就是摆设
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

        # 链接直读：消息里带网址就先抓正文（只在开 features.webfetch 的配置生效）
        link_only = False
        if feats.get("webfetch"):
            try:
                urls = webfetch.extract_urls(_last_user(payload))
                if urls:
                    docs = webfetch.fetch_all(urls, int(feats.get("webfetch_max_chars", 6000)))
                    block = webfetch.format_for_prompt(docs)
                    if block:
                        mw = payload.get("messages") or []
                        head = mw[:1] if mw and mw[0].get("role") == "system" else []
                        payload["messages"] = (
                            head + [{"role": "system", "content": block}] + mw[len(head):]
                        )
                        log.info("链接直读：%d 个网址已处理", len(urls))
                        rest = _last_user(payload)
                        for u in urls:
                            rest = rest.replace(u, "")
                        link_only = len(rest.strip()) < 10
            except Exception as exc:  # 抓取挂了照常回答
                log.warning("链接直读失败，按原文继续: %s", exc)

        # 自检：问"你什么状态/缺什么"就把实测数据摆出来，别让它凭印象编
        if health.looks_like_ask(_last_user(payload)):
            try:
                hb = health.report(chat_id)
                mw = payload.get("messages") or []
                head = mw[:1] if mw and mw[0].get("role") == "system" else []
                payload["messages"] = (
                    head + [{"role": "system", "content": hb}] + mw[len(head):]
                )
                log.info("自检：已注入运行时状态")
            except Exception as exc:
                log.warning("自检失败，按原样回答: %s", exc)

        # 联网开关只听会话设置，任何模式都不替用户关
        search_on = bool(
            chat_id and feats.get("search") and store.get(chat_id)["search"] and not link_only
        )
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
                        # 博查按次计费但没有余额接口，只能自己记"今天搜了几次"
                        try:
                            store.add_usage(
                                getattr(_CTX, "chat_id", None) or "-",
                                "bocha-search", 0, 0,
                            )
                        except Exception:
                            pass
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

        def _do_stream(cli, body: dict, chat_id, prof: dict, alt=None):
            """流式调用：主档 + 备用档并发赛跑，谁先吐字用谁，另一条立刻掐掉。

            这样首字延迟 ≈ 两档里最快那个，而不是"主档等 2.5 秒再换人"。
            读流在后台线程 + 队列，主循环每 0.4 秒看一眼中断信号。
            """
            import queue as _q
            import threading as _th
            import time as _t

            from . import progress

            t0, first_at = _t.time(), None
            acc, usage, last, chunks = [], None, 0.0, 0
            last_chunk = [t0]
            q: "_q.Queue" = _q.Queue(maxsize=512)
            holder = {}
            winner = [None]
            dead = set()   # 已经被判负的通道：塞块之前先看这里，别往里倒垃圾

            def _pump(tag: str, c, bd: dict):
                if tag in dead:
                    q.put((tag, "end", None))
                    return
                try:
                    try:
                        stream = c.chat.completions.create(
                            **bd, stream=True, stream_options={"include_usage": True}
                        )
                    except Exception as _e1:
                        # 有的端点只认默认温度（DeepSeek 偶发 400 invalid temperature），
                        # 去掉 temperature 再试一次，别整条流式直接废掉
                        if "temperature" in str(_e1).lower() and "temperature" in bd:
                            _bd2 = dict(bd)
                            _bd2.pop("temperature", None)
                            stream = c.chat.completions.create(**_bd2, stream=True)
                        else:
                            stream = c.chat.completions.create(**bd, stream=True)
                    holder[tag] = stream
                    for ck in stream:
                        if tag in dead:
                            try:
                                stream.close()
                            except Exception:
                                pass
                            break
                        q.put((tag, "chunk", ck))
                    q.put((tag, "end", None))
                except Exception as e:
                    q.put((tag, "err", e))

            _th.Thread(target=_pump, args=("main", cli, body), daemon=True,
                       name="stream-pump").start()
            if alt:
                alt_cli, alt_prof, alt_msgs = alt
                alt_body = dict(body)
                alt_body["model"] = alt_prof.get("model") or body.get("model")
                if alt_msgs:
                    alt_body["messages"] = alt_msgs
                _th.Thread(target=_pump, args=("alt", alt_cli, alt_body), daemon=True,
                           name="stream-alt").start()

            def _kill(tag: str, delay: float = 0.0):
                """掐掉负方。close() 在 httpx 上可能阻塞好几秒，绝不能放在主循环里做。"""

                def _c():
                    dead.add(tag)
                    try:
                        holder[tag].close()
                    except Exception:
                        pass

                if delay > 0:
                    # 原来是 _t.Timer（time 没有 Timer），异常被吞掉：每次流式都退化成非流式
                    _th.Timer(delay, lambda: _th.Thread(target=_c, daemon=True).start()).start()
                else:
                    _th.Thread(target=_c, daemon=True, name="stream-kill").start()

            errs = {}
            accs = {"main": [], "alt": []}   # 两条通道各自攒字：卡了能整体换成另一条
            last_t = {"main": 0.0, "alt": 0.0}
            while True:
                if chat_id and ctl.stopped(chat_id):
                    for _tg in list(holder):
                        _kill(_tg)
                    log.info("回答被打断：%d 块 / %d 字 / %.1fs", chunks, len(acc), _t.time() - t0)
                    raise ctl.Interrupted()
                try:
                    tag, kind, obj = q.get(timeout=0.4)
                except _q.Empty:
                    w = winner[0]
                    if w is not None:
                        other = "alt" if w == "main" else "main"
                        gap = _t.time() - last_t.get(w, t0)
                        # 主通道半路卡住、另一条还在跑：整段换成另一条，别让用户看半句
                        if (gap > 3.0 and other not in dead
                                and len("".join(accs[other])) > 20):
                            log.warning("%s 卡了 %.1fs，切到 %s（已有 %d 字）",
                                        w, gap, other, len("".join(accs[other])))
                            dead.add(w)
                            try:
                                holder[w].close()
                            except Exception:
                                pass
                            winner[0] = other
                            accs[w] = []
                            acc = accs[other]
                            progress.update_stream(chat_id, "".join(acc))
                            continue
                        if gap > 8.0:
                            log.warning("流式中途停了 %.0fs，按已收到的 %d 字收尾",
                                        gap, len("".join(accs[w])))
                            break
                    elif not acc and _t.time() - t0 > _FIRST_TOKEN_WAIT:
                        for _tg in list(holder):
                            _kill(_tg)
                        log.warning(
                            "%s 首字超过 %.1f 秒，换备用档（已等 %.1fs）",
                            prof.get("id"), _FIRST_TOKEN_WAIT, _t.time() - t0,
                        )
                        raise _SlowFirst(_t.time() - t0)
                    continue
                last_t[tag] = _t.time()
                if kind == "err":
                    errs[tag] = obj
                    if winner[0] is None and alt and len(errs) < 2:
                        continue
                    raise obj
                if kind == "end":
                    if winner[0] == tag:
                        break
                    if winner[0] is None and alt and len(errs) < 2 and not accs[tag]:
                        continue
                    continue
                ch = obj
                u = getattr(ch, "usage", None)
                if u:
                    usage = u
                choices = getattr(ch, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                piece = getattr(delta, "content", None) if delta else None
                if not piece:
                    continue
                if winner[0] is None:
                    winner[0] = tag
                    other = "alt" if tag == "main" else "main"
                    _kill(other, 4.0)   # 宽限 4 秒再掐：万一主通道后面抽风还有退路
                    if alt:
                        log.info("赛跑胜出：%s（%.2fs）", tag, _t.time() - t0)
                    acc = accs[tag]
                if tag != winner[0]:
                    accs[tag].append(piece)   # 落败通道只攒着备用，不上屏
                    continue
                acc.append(piece)
                chunks += 1
                now = _t.time()
                if first_at is None:
                    first_at = now
                    log.info("流式首字 %.2fs（%s）", first_at - t0, prof.get("id"))
                if now - last > 0.35:
                    last = now
                    progress.update_stream(chat_id, "".join(acc))
            text = "".join(acc)
            if not text.strip():
                raise RuntimeError("流式返回空内容")
            log.info("流式完成：%d 块 / %d 字 / %.1fs", chunks, len(text), _t.time() - t0)
            return _fake_resp(text, usage, body.get("model"))

        def _call(prof: dict, body: dict, tmo: int):
            # 流式还是非流式由这里决定，调用方万一塞了 stream/stream_options 会撞参数，
            # 白白多跑一次失败再回退（实测能多花一秒），所以统一清掉。
            body = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
            p_base = prof.get("base_url") or llm.get("base_url")
            p_keys = [k for k in (prof.get("api_keys") or []) if k] or [llm.get("api_key")]
            p_headers = tuple(sorted((prof.get("extra_headers") or {}).items()))
            p_direct = bool(prof.get("direct"))
            p_noauth = bool(prof.get("no_auth"))
            p_retries = 0 if prof.get("tier") == "free" else 2
            err = None
            for i, key in enumerate(p_keys):
                try:
                    cli = _client_for(p_base, key, tmo, p_headers, p_direct, p_noauth, p_retries)
                    if prof.get("stream", True):
                        alt = None
                        if os.environ.get("RACE_ALT", "1") not in ("0", "false", "no"):
                            try:
                                _fid = _fallback_id(prof.get("id") or "")
                                _fp = _profile_map().get(_fid) if _fid else None
                                if _fp and _fp.get("id") != prof.get("id"):
                                    _fb_base = _fp.get("base_url") or llm.get("base_url")
                                    _fb_key = ([k for k in (_fp.get("api_keys") or []) if k]
                                               or [llm.get("api_key")])[0]
                                    _fb_cli = _client_for(
                                        _fb_base, _fb_key, tmo,
                                        tuple(sorted((_fp.get("extra_headers") or {}).items())),
                                        bool(_fp.get("direct")), bool(_fp.get("no_auth")), 0,
                                    )
                                    alt = (_fb_cli, _fp, copy.deepcopy(_raw_msgs))
                            except Exception as _e:
                                log.debug("备档赛跑未启用: %s", _e)
                        try:
                            resp = _do_stream(cli, body, getattr(_CTX, "chat_id", None), prof, alt=alt)
                        except _SlowFirst:
                            # 首字超时不等于这条通道坏了，别原地回退再等一遍，交给上层换人
                            raise
                        except Exception as se:
                            if isinstance(se, ctl.Interrupted):
                                raise
                            # 思考型/不支持流式的端点（kimi 就是）自动回退，不影响可用性
                            log.warning("流式失败，回退非流式（%s）: %s", prof.get("id"), se)
                            try:
                                resp = cli.chat.completions.create(**body)
                            except Exception as se2:
                                if "temperature" in str(se2).lower() and "temperature" in body:
                                    _b2 = dict(body)
                                    _b2.pop("temperature", None)
                                    resp = cli.chat.completions.create(**_b2)
                                else:
                                    raise
                    else:
                        cid0 = getattr(_CTX, "chat_id", None)
                        if cid0 and ctl.stopped(cid0):
                            raise ctl.Interrupted()
                        resp = cli.chat.completions.create(**body)
                    try:
                        text = (resp.choices[0].message.content or "") if resp.choices else ""
                    except Exception:
                        text = ""
                    if not str(text).strip():
                        # 思考型模型常见：reasoning 把 token 预算吃光，正文为空
                        raise RuntimeError("模型返回空内容（多半是思考把输出额度用完了）")
                    try:
                        u = getattr(resp, "usage", None)
                        store.add_usage(
                            getattr(_CTX, "chat_id", None) or "-",
                            str(getattr(resp, "model", None) or body.get("model") or "-"),
                            int(getattr(u, "prompt_tokens", 0) or 0),
                            int(getattr(u, "completion_tokens", 0) or 0),
                        )
                    except Exception:
                        pass  # 记账失败不影响回答
                    return resp
                except Exception as exc:  # 主 key 失败换备用
                    err = exc
                    log.warning("模型调用失败（key %d/%d）: %s", i + 1, len(p_keys), exc)
                    if i + 1 < len(p_keys):
                        continue
                    raise
            raise err  # pragma: no cover

        def _collab():
            """多模型协同：3 个模型并行作答，当前档案做主持人汇总。"""
            from concurrent.futures import ThreadPoolExecutor, as_completed

            q = _last_user(payload)
            pm = _profile_map()
            picked, seen = [profile], {profile.get("id")}
            for pid in ("deepseek", "kimi", "ginka"):
                if len(picked) >= 3:
                    break
                p = pm.get(pid)
                if p and p.get("id") not in seen and not p.get("bare"):
                    picked.append(p)
                    seen.add(p.get("id"))
            try:
                from . import progress as _pg

                if chat_id:
                    _pg.update_stream(chat_id, f"🧩 多模型协同：{len(picked)} 个模型并行作答中…")
            except Exception:
                pass

            answers = []
            with ThreadPoolExecutor(max_workers=max(1, len(picked))) as ex:
                futs = {}
                for p in picked:
                    pp = dict(p)
                    pp["stream"] = False  # 并行不能同时刷同一张卡
                    body_p = copy.deepcopy(payload)
                    body_p["model"] = p.get("model") or body_p.get("model")  # 各档用自己的模型名
                    body_p["max_tokens"] = min(int(p.get("max_output_tokens") or 800), 800)
                    if p.get("temperature") is not None:
                        body_p["temperature"] = float(p["temperature"])
                    else:
                        body_p.pop("temperature", None)  # kimi 只认 temperature=1
                    if "temperature" in p:
                        body_p["temperature"] = float(p["temperature"])
                    else:
                        body_p.pop("temperature", None)  # 有些模型只认默认温度（kimi-k3 只允许 1）
                    tmo_p = min(int(p.get("timeout") or timeout or 60), 25)  # 单个模型最多 25 秒
                    futs[ex.submit(_call, pp, body_p, tmo_p)] = p
                try:
                    for f in as_completed(futs, timeout=22):  # 总等待封顶 22 秒，到点用已有的
                        if ctl.stopped(getattr(_CTX, "chat_id", None) or ""):
                            raise ctl.Interrupted()
                        p = futs[f]
                        try:
                            r = f.result()
                            txt = (r.choices[0].message.content or "").strip() if r.choices else ""
                            if txt:
                                answers.append((p.get("label") or p.get("id") or "模型", txt))
                                log.info("多模型协同：%s 完成 %d 字", p.get("id"), len(txt))
                                try:
                                    from . import progress as _pg2

                                    if chat_id:
                                        _pg2.update_stream(
                                            chat_id,
                                            f"🧩 已收到 {len(answers)}/{len(picked)} 份，等剩下的…",
                                        )
                                except Exception:
                                    pass
                        except Exception as exc:
                            log.warning("多模型协同：%s 失败 %s", p.get("id"), exc)
                except Exception as exc:
                    log.warning("多模型协同：等待部分模型超时 %s", exc)

            if not answers:
                raise RuntimeError("参与思考的模型都没有返回内容")
            used = [n for n, _t in answers]
            all_labels = [p.get("label") or p.get("id") or "模型" for p in picked]
            miss = [n for n in all_labels if n not in used]
            tag = " · ".join(used)
            if miss:
                tag += "（" + "、".join(miss) + " 未响应）"
            prefix = f"🧩 协同模型：{tag}\n\n"
            if len(answers) < 2:
                only = answers[0]
                log.warning("多模型协同失败：只有 %s 响应", only[0])
                return _fake_resp(
                    f"⚠️ 协同失败：只有 {only[0]} 响应"
                    + (f"（{'、'.join(miss)} 未响应）" if miss else "")
                    + "。这不是多模型汇总，下面是它单独的回答：\n\n"
                    + _clean_answer(only[1]),
                    None,
                    payload.get("model"),
                )

            try:
                from . import progress as _pg

                if chat_id:
                    _pg.update_stream(chat_id, f"🧩 {len(answers)} 份回答已到，正在综合…")
            except Exception:
                pass

            merge = {
                "model": profile.get("model"),
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "下面是多个模型对同一问题的回答。综合成一份最终答案：保留正确和有用的部分，"
                            "去掉重复、错误和空话；有分歧时直接给出你判断更可靠的说法并说明依据。"
                            "不要出现“模型A”“第一种回答”这类说法，直接给结论。保留 markdown，适合时用表格。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": "问题：" + q + "\n\n" + "\n\n".join(
                            f"--- 回答{i + 1} ---\n{t}" for i, (_n, t) in enumerate(answers)
                        ),
                    },
                ],
                "max_tokens": min(int(payload.get("max_tokens") or 2048), 1800),
            }
            mp = dict(profile)
            mp["stream"] = False
            r = _call(mp, merge, timeout)
            if r.choices:
                r.choices[0].message.content = prefix + _clean_answer(r.choices[0].message.content or "")
            return r

        collab_note = ""
        if mode == "collab" and not bare:
            try:
                return _collab()
            except Exception as exc:
                collab_note = "⚠️ 多模型协同失败：参与模型都没有响应，以下是单模型回答。\n\n"
                log.warning("多模型协同失败，回退单模型: %s", exc)

        try:
            resp = _call(profile, payload, timeout)
        except Exception as primary:
            fb = _profile_map().get(_fallback_id(str(profile.get("id"))))
            # 首选模型首字太慢：不让你盯着"正在思考"干等，直接换快的答，
            # 并在开头说清楚换过谁、为什么换
            if isinstance(primary, _SlowFirst) and fb and fb.get("id") != profile.get("id"):
                log.warning("首字超时，%s → %s", profile.get("id"), fb.get("id"))
                _mark_slow(str(profile.get("id")))  # 10 分钟内这档不再当首选，省掉每次那 2.5 秒
                fb_body = dict(payload)
                fb_body["model"] = fb.get("model")
                if "temperature" in fb:
                    fb_body["temperature"] = float(fb["temperature"])
                else:
                    fb_body.pop("temperature", None)
                if "max_output_tokens" in fb:
                    fb_body["max_tokens"] = int(fb["max_output_tokens"])
                try:
                    resp = _call(fb, fb_body, min(int(fb.get("timeout") or 90), 60))
                    try:
                        # 备用档接手是内部行为，不写进对用户的正文，避免暴露模型名和切换细节
                        resp.choices[0].message.content = _clean_answer(
                            resp.choices[0].message.content or ""
                        )
                    except Exception:
                        pass
                    return resp
                except Exception as exc2:
                    # 备用档也没按时开口：别直接报错，退回"不流式、长等待"硬答一次，
                    # 宁可能慢一点给出答案，也比甩一句"没响应"强
                    log.warning("备用档 %s 首字也慢，改长等待直答: %s", fb.get("id"), exc2)
                    try:
                        prof_r = dict(profile)
                        prof_r["stream"] = False
                        resp = _call(prof_r, payload, min(int(profile.get("timeout") or 90), 60))
                        try:
                            resp.choices[0].message.content = _clean_answer(
                                resp.choices[0].message.content or ""
                            )
                        except Exception:
                            pass
                        return resp
                    except Exception as exc3:
                        log.warning("长等待直答也失败: %s", exc3)
                        raise RuntimeError("模型这会儿都没响应，稍等再发一次。") from exc3
            # 免费池失败：不让你干等，自动用付费主模型顶上，并在开头说明
            if profile.get("tier") == "free":
                fb = _profile_map().get(_fallback_id(str(profile.get("id"))))
                if fb and fb.get("id") != profile.get("id"):
                    log.warning("免费池 %s 失败，自动降级到 %s：%s", profile.get("id"), fb.get("id"), primary)
                    fb_body = dict(payload)
                    fb_body["model"] = fb.get("model")
                    if "temperature" in fb:
                        fb_body["temperature"] = float(fb["temperature"])
                    else:
                        fb_body.pop("temperature", None)
                    if "max_output_tokens" in fb:
                        fb_body["max_tokens"] = int(fb["max_output_tokens"])
                    # 降级也要有上限：免费池 14 秒 + 备用 90 秒 = 用户等两分钟，太离谱
                    fb_to = min(int(fb.get("timeout") or llm.get("timeout", 90)), 45)
                    resp = _call(fb, fb_body, fb_to)
                    try:
                        resp.choices[0].message.content = (
                            f"（你选的是「{profile.get('label') or profile.get('id')}」，它这次没接上，"
                            f"先用 {fb.get('label') or fb.get('id')} 答）\n"
                            + _clean_answer(resp.choices[0].message.content or "")
                        )
                    except Exception:
                        pass
                    return resp
            # 不要把原始堆栈/接口地址甩到聊天里，日志里留全量
            raise RuntimeError(f"模型暂时不可用（{type(primary).__name__}），稍等再试；详情看日志。") from primary

        # 模型自己要求联网：补搜一次再答
        try:
            body_text = (resp.choices[0].message.content or "") if resp.choices else ""
            marker = "[NEED_SEARCH]"
            stripped = body_text.lstrip()
            if search_on and not searched and stripped.startswith(marker):
                rest = stripped[len(marker):].strip()
                kw = (rest.splitlines()[0] if rest else "").strip()[:60]
                if kw:
                    log.info("模型要求联网：%s", kw)
                    results = search.search(
                        kw,
                        int(feats.get("search_max_results", 5)),
                        feats.get("search_provider"),
                    )
                    ctx = search.format_for_prompt(results)
                    if ctx:
                        base_msgs = [
                            m for m in (payload.get("messages") or [])
                            if not (m.get("role") == "system" and "NEED_SEARCH" in str(m.get("content")))
                        ]
                        payload["messages"] = [{"role": "system", "content": ctx}] + base_msgs
                        resp = _call(profile, payload, timeout)
                        try:
                            resp.choices[0].message.content = re.sub(
                                r"^\s*\[NEED_SEARCH\][^\n]*\n?", "", resp.choices[0].message.content or ""
                            )
                        except Exception:
                            pass
                        log.info("模型自判补搜完成：%d 条结果", len(results))
        except Exception as exc:
            log.warning("模型自判补搜失败，按原回答继续: %s", exc)

        try:
            if resp.choices:
                resp.choices[0].message.content = _clean_answer(resp.choices[0].message.content or "")
        except Exception:
            pass

        # 自动纠错：规则明确判定为坏回答时重答一次；正常回答零额外开销
        corrected = False
        try:
            if not bare and mode != "fast" and resp.choices:
                from . import guard

                cur = resp.choices[0].message.content or ""
                bad, why = guard.check(cur, _last_user(payload))
                if bad:
                    log.info("回答自检命中 %s（%s），自动重答一次", bad, why)
                    retry_payload = copy.deepcopy(payload)
                    msgs_r = [
                        m for m in (retry_payload.get("messages") or [])
                        if "NEED_SEARCH" not in str(m.get("content"))
                    ]
                    note = {
                        "role": "system",
                        "content": f"（自检：上一条回答{why}，请重新完整作答，不要提这次重试。）",
                    }
                    if msgs_r and msgs_r[0].get("role") == "system":
                        retry_payload["messages"] = msgs_r[:1] + [note] + msgs_r[1:]
                    else:
                        retry_payload["messages"] = [note] + msgs_r
                    prof_r = dict(profile)
                    prof_r["stream"] = False  # 重试不刷进度卡，避免文字来回闪
                    resp_r = _call(prof_r, retry_payload, timeout)
                    if resp_r.choices:
                        resp_r.choices[0].message.content = _clean_answer(
                            resp_r.choices[0].message.content or ""
                        )
                        bad2, _ = guard.check(
                            resp_r.choices[0].message.content or "", _last_user(payload)
                        )
                        if bad2:
                            log.warning("重答后仍不合格（%s），保留重答结果", bad2)
                        else:
                            log.info("重答合格，已采用")
                    resp = resp_r
                    corrected = True
        except Exception as exc:
            log.warning("自动纠错失败，保留原回答: %s", exc)

        # 复杂题二次自查：只查事实、计算、逻辑矛盾；没问题一字不改
        try:
            q_now = _last_user(payload)
            if (
                not bare
                and mode not in ("fast", "think")
                and not corrected
                and resp.choices
                and feats.get("self_check", True)
                and _should_self_check(q_now)
            ):
                cur = resp.choices[0].message.content or ""
                chk = copy.deepcopy(payload)
                chk["messages"] = [
                    {
                        "role": "system",
                        "content": (
                            "你是校对员，只找实质错误：事实错误、计算错误、前后矛盾、漏掉关键前提。"
                            "不改风格、不补充无关内容、不评价语气。"
                            "没有实质错误就只输出一行：[OK]；"
                            "有错误就输出 [FIXED] 再给完整修正版，未出错的部分原文保留。"
                        ),
                    },
                    {"role": "user", "content": f"问题：{q_now}\n\n待校对回答：\n{cur}"},
                ]
                prof_c = dict(profile)
                _fp = fastest_profile()
                if _fp and _LAT.get(_fp.get("id"), 99) + 1.0 < _LAT.get(profile.get("id"), 99):
                    prof_c = dict(_fp)  # 校对这种活让最快的档干，别用 10 秒的档再等一遍
                    # 换档必须同时换 body 里的 model/温度/上限，否则会拿 A 家的模型名去 B 家请求（404）
                    chk["model"] = prof_c.get("model") or chk.get("model")
                    if prof_c.get("temperature") is not None:
                        chk["temperature"] = float(prof_c["temperature"])
                    else:
                        chk.pop("temperature", None)
                    if prof_c.get("max_output_tokens"):
                        chk["max_tokens"] = int(prof_c["max_output_tokens"])
                prof_c["stream"] = False  # 复查不刷卡，避免文字来回跳
                r_c = _call(prof_c, chk, min(int(timeout or 60), 60))
                out = (r_c.choices[0].message.content or "").strip() if r_c.choices else ""
                head = out[:40]
                if "[FIXED]" in head:
                    fixed = _clean_answer(out.split("[FIXED]", 1)[1].strip())
                    if fixed and len(fixed) >= max(40, int(len(cur) * 0.5)):
                        resp.choices[0].message.content = fixed
                        log.info("复杂题自查：发现错误，已替换修正版（%d→%d 字）", len(cur), len(fixed))
                    else:
                        log.warning("自查修正版过短或为空，保留原答案")
                elif "[OK]" in head:
                    log.info("复杂题自查：未发现实质错误")
                else:
                    log.warning("自查输出格式不符，保留原答案")
        except Exception as exc:
            log.warning("复杂题自查失败，保留原回答: %s", exc)
        if collab_note and resp.choices:
            try:
                resp.choices[0].message.content = collab_note + (resp.choices[0].message.content or "")
            except Exception:
                pass
        _sign(resp, profile)
        return resp


def _sign(resp, profile: dict) -> None:
    """给回答末尾盖一个真实模型签名：用户一眼能看出这次到底是谁答的。

    开关：config.json -> features.model_sign（默认开）。协同模式自带署名，不重复盖。
    """
    try:
        if not config.features().get("model_sign", True):
            return
        if not getattr(resp, "choices", None):
            return
        txt = str(resp.choices[0].message.content or "")
        if "🧩 协同模型" in txt:
            return
        name = profile.get("label") or profile.get("model") or profile.get("id") or "?"
        line = f"\n\n· {name}"
        if txt.endswith(line):
            return
        resp.choices[0].message.content = txt.rstrip() + line
    except Exception as exc:
        log.warning("模型签名失败（不影响回答）: %s", exc)


class Router:
    """鸭子类型的 OpenAI 客户端外壳。"""

    def __init__(self):
        self.chat = type("Chat", (), {"completions": _Completions()})()


router = Router()
