# -*- coding: utf-8 -*-
"""钱包：能自动查的余额自动查，查不到的给充值入口。

实测（2026-12-14）：
- DeepSeek 官方 GET /user/balance 可查，返回人民币余额
- Kimi(Moonshot) GET /v1/users/me/balance 可查
- 智谱 无公开余额接口（返回网页/404），只能给控制台链接
- ginka（GPT 系、破甲 DS）没有余额接口，返回 404 Invalid URL

余额是"顺手看一眼"的东西，不追求实时：缓存 2 分钟，查询失败就显示查不到，
绝不让一张余额卡把整个回调拖住。
"""

import json
import logging
import threading
import time

import httpx

from . import config, imgquota, store

log = logging.getLogger("feiyu.wallet")

_TTL = 120.0
_cache = {}  # key -> (到期时间, 文本)
_inflight = set()          # 正在后台刷新的 key，防止线程堆成山
_inflight_lock = threading.Lock()
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

# 充值页。用户自己换 key / 换平台时改这里就够了
TOPUP = {
    "deepseek": ("给 DeepSeek 充值", "https://platform.deepseek.com/top_up"),
    "kimi": ("给 Kimi 充值", "https://platform.moonshot.cn/console/pay"),
    "zhipu": ("智谱控制台", "https://open.bigmodel.cn/console/overview"),
    "ginka": ("GINKA 充值", "https://api.ginka.cloud/wallet"),
    "bocha": ("博查控制台", "https://open.bochaai.com"),
}


def _key_of(pid: str) -> str:
    for p in config.profiles():
        if p.get("id") == pid:
            keys = [k for k in (p.get("api_keys") or []) if k]
            return keys[0] if keys else ""
    return ""


def _run(name: str, fn) -> str:
    try:
        val = fn()
    except Exception as exc:
        log.warning("查余额失败 %s: %s", name, exc)
        val = "查不到"
    _cache[name] = (time.time() + _TTL, val)
    return val


def _refresh_async(name: str, fn) -> None:
    """过期了就把刷新丢到后台：旧数字先顶着，别让人对着按钮转圈。"""
    with _inflight_lock:
        if name in _inflight:
            return
        _inflight.add(name)

    def bg():
        try:
            _run(name, fn)
        finally:
            with _inflight_lock:
                _inflight.discard(name)

    threading.Thread(target=bg, daemon=True).start()


def _cached(name: str, fn) -> str:
    hit = _cache.get(name)
    if hit:
        exp, val = hit
        if exp > time.time():
            return val
        _refresh_async(name, fn)   # 过期：先给旧值，后台换新
        return val
    return _run(name, fn)          # 今天头一次查，只能等这一下


def _get_json(url: str, key: str):
    # 4 秒封顶：余额是"顺手看一眼"的东西，某家接口抽风不该把整张状态卡拖住
    r = httpx.get(url, headers={"Authorization": "Bearer " + key, **UA}, timeout=4, trust_env=False)
    r.raise_for_status()
    return r.json()


def deepseek_balance() -> str:
    key = _key_of("deepseek")
    if not key:
        return "未配置"

    def go():
        d = _get_json("https://api.deepseek.com/user/balance", key)
        infos = d.get("balance_infos") or []
        if not infos:
            return "查不到"
        cny = next((i for i in infos if i.get("currency") == "CNY"), infos[0])
        return f"¥{cny.get('total_balance', '?')}"

    return _cached("deepseek", go)


def kimi_balance() -> str:
    key = _key_of("kimi")
    if not key:
        return "未配置"

    def go():
        d = _get_json("https://api.moonshot.cn/v1/users/me/balance", key)
        bal = (d.get("data") or {}).get("available_balance")
        return f"¥{bal:.2f}" if isinstance(bal, (int, float)) else "查不到"

    return _cached("kimi", go)


def ginka_balance() -> str:
    """GINKA（GPT 系、破甲 DS 共用同一个账号）。

    这类中转站支持 OpenAI 那套计费接口：
      /v1/dashboard/billing/subscription -> hard_limit_usd（总额度，美元）
      /v1/dashboard/billing/usage        -> total_usage（已用，单位是美分）
    剩余 = 额度 - 已用/100。查不到就老实说查不到。
    """
    prof = next((p for p in config.profiles() if p.get("id") == "ginka"), None)
    if not prof:
        prof = next((p for p in config.profiles() if "ginka.cloud" in str(p.get("base_url"))), None)
    if not prof:
        return "未配置"
    keys = [k for k in (prof.get("api_keys") or []) if k]
    if not keys:
        return "未配置"
    root = str(prof.get("base_url") or "").rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]

    def go():
        sub = _get_json(root + "/v1/dashboard/billing/subscription", keys[0])
        hard = float(sub.get("hard_limit_usd") or 0)
        used = 0.0
        try:
            use = _get_json(root + "/v1/dashboard/billing/usage", keys[0])
            used = float(use.get("total_usage") or 0) / 100.0
        except Exception:
            pass
        if hard <= 0:
            return "查不到"
        return f"${hard - used:.2f}"

    return _cached("ginka", go)


def relay_balance() -> str:
    """中转站（wlzimageai）点数：GET /v1/usage 的 account.points。

    它没有余额接口之外的账单接口，点数就是全部信息：1K 图 5 点/张。
    """
    sub = ((config.load().get("image") or {}).get("relay")) or {}
    key = str(sub.get("api_key") or "")
    base = str(sub.get("base") or "").rstrip("/")
    if sub.get("enabled") is not True:
        # 通道已经停了还去请求一次，等于让「余量」白等 5 秒超时
        return "已停用"
    if not key or not base:
        return "未配置"

    def go():
        r = httpx.get(base + "/usage", headers={"Authorization": "Bearer " + key, **UA},
                      timeout=5, trust_env=False)
        r.raise_for_status()
        pts = ((r.json() or {}).get("account") or {}).get("points")
        if pts is None:
            return "查不到"
        try:
            return f"{int(pts)} 点 ≈ {int(pts) // 5} 张"
        except Exception:
            return f"{pts} 点"

    return _cached("relay", go)


def usage_today(chat_id: str) -> dict:
    """今天的调用次数，按模型汇总，用来判断"余额去哪了"。"""
    try:
        rows = store.usage_summary(chat_id, days=1)
    except Exception:
        return {}
    out = {}
    for model, calls, pt, ct in rows:
        out[str(model)] = {"calls": int(calls), "pt": int(pt), "ct": int(ct)}
    return out


def _short_model(m: str) -> str:
    m = m.lower()
    for tag, name in (
        ("deepseek", "DeepSeek"),
        ("gpt-6", "GPT系"),
        ("kimi", "Kimi"),
        ("glm", "智谱文本"),
        ("cogview", "智谱画图"),
        ("cogvideo", "智谱视频"),
        ("bocha", "博查搜索"),
    ):
        if tag in m:
            return name
    return m[:14] or "-"


def summary(chat_id: str) -> dict:
    """给卡片用的一份数据：各通道余额 + 今天各模型调用次数。

    三个通道并行查：串行查一次要 2~4 秒，用户按完按钮干等就白做了这个功能。
    """
    rows = usage_today(chat_id)
    calls = {}
    for model, d in rows.items():
        name = _short_model(model)
        calls[name] = calls.get(name, 0) + d["calls"]

    def c(*names):
        return sum(calls.get(n, 0) for n in names) or 0

    vals = {}
    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {
                "deepseek": pool.submit(deepseek_balance),
                "kimi": pool.submit(kimi_balance),
                "ginka": pool.submit(ginka_balance),
                "relay": pool.submit(relay_balance),
            }
            for name, fut in futs.items():
                try:
                    vals[name] = fut.result(timeout=10)
                except Exception:
                    vals[name] = "查不到"
    except Exception as exc:
        log.warning("并行查余额失败: %s", exc)
        vals = {}

    ds = vals.get("deepseek", "查不到")
    km = vals.get("kimi", "查不到")
    gk = vals.get("ginka", "查不到")
    iq = imgquota.summary()
    return {
        "channels": [
            ("DeepSeek", ds, c("DeepSeek")),
            ("Kimi", km, c("Kimi")),
            ("GPT系(GINKA)", gk, c("GPT系")),
            ("破甲 DS", gk, 0),
            ("智谱（画图）", f"记账约剩 {iq['zp_left']:.2f} 元", iq["zp4_imgs"]),
            ("博查（联网搜索）", "按次计费", c("博查搜索")),
            ("魔搭（画图）", f"{iq['ms_left']:.0f} 魔粒", iq["ms_imgs"]),
            ("火山 Agent Plan", f"{iq['afp_left']:.0f} AFP ≈ {iq['afp_img_left']} 张", iq["ark_imgs"] + iq["ark_edit_imgs"]),
            ("中转站（画图）", vals.get("relay") or relay_balance(), iq["relay_imgs"]),
        ],
        "total_calls": sum(calls.values()),
        "headline": f"DeepSeek {ds}　｜　Kimi {km}　｜　GINKA {gk}",
    }


def _row(name: str, bal: str, calls: int, url: str) -> dict:
    """一行：左边名称+余额，右边一个小按钮直接去充值/后台。

    旧版卡片（1.0）不允许在 column 里放 action 组件（实测报 200410），
    所以这张卡单独用 2.0 结构：column 里可以放小按钮，正好一行一个。
    """
    got = str(bal).startswith("¥") or str(bal).startswith("$") or "AFP" in str(bal)
    flag = "🟢" if got else "⚪"
    if url:
        btn = {
            "tag": "button",
            "text": {"tag": "plain_text", "content": "💳 充值"},
            "type": "default_filled",
            "size": "small",
            "behaviors": [{"type": "open_url", "default_url": url}],
        }
    else:
        btn = {
            "tag": "button",
            "text": {"tag": "plain_text", "content": "🔄"},
            "type": "default",
            "size": "small",
            "behaviors": [{"type": "callback", "value": {"a": "wallet", "v": "refresh"}}],
        }
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 4,
                "vertical_align": "center",
                "elements": [
                    {
                        "tag": "markdown",
                        "content": f"**{name}**　{flag} {bal}\n<font color='grey'>今天 {calls} 次</font>",
                    }
                ],
            },
            {
                "tag": "column",
                "width": "auto",
                "vertical_align": "center",
                "elements": [btn],
            },
        ],
    }


def card(chat_id: str) -> dict:
    data = summary(chat_id)
    links = {
        "DeepSeek": TOPUP["deepseek"][1],
        "Kimi": TOPUP["kimi"][1],
        "GPT系(GINKA)": TOPUP["ginka"][1],
        "破甲 DS": TOPUP["ginka"][1],
        "智谱（图/视频）": TOPUP["zhipu"][1],
        "博查（联网搜索）": TOPUP["bocha"][1],
        "魔搭（画图）": "https://modelscope.cn/models/Qwen/Qwen-Image",
        "中转站（画图）": "https://wlzimageai.asia",
        "火山 Agent Plan": "https://console.volcengine.com/ark/region:cn-beijing/subscription/agent-plan",
    }

    elements = [
        {
            "tag": "markdown",
            "content": f"**{data.get('headline') or '余额查询失败'}**",
        },
        {"tag": "hr"},
    ]
    for name, bal, n in data["channels"]:
        elements.append(_row(name, bal, n, links.get(name, "")))

    elements += [
        {"tag": "hr"},
        {
            "tag": "markdown",
            "content": "<font color='grey'>每行右边的按钮直接跳各家充值页。余额缓存 2 分钟；博查没有余额接口，只能看搜了几次。</font>",
        },
        {
            "tag": "column_set",
            "columns": [
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "🔄 刷新"},
                            "type": "primary_filled",
                            "behaviors": [{"type": "callback", "value": {"a": "wallet", "v": "refresh"}}],
                        }
                    ],
                },
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "← 回控制台"},
                            "type": "default",
                            "behaviors": [{"type": "callback", "value": {"a": "panel"}}],
                        }
                    ],
                },
            ],
        },
    ]
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": {"template": "red", "title": {"tag": "plain_text", "content": "💰 充值 / 余额"}},
        "body": {"elements": elements},
    }


def one_line(chat_id: str) -> str:
    """按钮点了就回这一句，不再甩一张卡：问"还有多少"只想要个数字。"""
    d = summary(chat_id)
    got = 0
    for _name, bal, _n in d["channels"]:
        if str(bal).startswith(("¥", "$")):
            got += 1
    tail = "" if got else "（都查不到，可能在后台换过 key）"
    _zp = imgquota.summary()
    return (
        f"💰 余量：{d.get('headline') or '查询失败'}{tail}\n"
        f"博查（联网）今天 {next((n for name, b, n in d['channels'] if name.startswith('博查')), 0)} 次　"
        f"智谱 记账约剩 {_zp['zp_left']:.2f} 元（后台看真值，发「校准 8.64」对账）\n"
        f"火山 Agent Plan 约剩 {_zp['afp_left']:.0f} AFP（≈{_zp['afp_img_left']} 张 1536 图）\n"
        f"要看明细和充值入口：发 /wallet"
    )


def fresh_card(chat_id: str) -> dict:
    """刷新：先清缓存再出卡。"""
    _cache.clear()
    return card(chat_id)
