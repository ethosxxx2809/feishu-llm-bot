# -*- coding: utf-8 -*-
"""图像额度记账：今天画了几张、大概还剩多少额度。

为什么是「记账」而不是「查询」：
- 魔搭的余额接口 /api/v1/users/magic_cube 要登录 cookie，Bearer token 打不开
  （实测 400 获取用户信息失败），所以拿不到实时余额。
- 火山方舟 Agent Plan 的 AFP 余额要控制台 SSO，CLI 的 API Key 查不了订阅；
  但控制台能看到月用量，所以按公开 AFP 规则本地记账，再用控制台数值校准。

于是按公开规则自己记：
- 魔搭：每日登录 200 魔粒 + 绑阿里云实名 50 魔粒 = 250；Qwen-Image 一次 2 魔粒
- 火山 Seedream 5.5：文生图 65 AFP/张（≤2.61M 像素），图生图 25 AFP/输入图 + 65 AFP/输出图
- 火山 Seedream 5.5：>2.61M 且 ≤4.63M 像素，输出 115 AFP/张
数字是估算，精确值以 Agent Plan 控制台为准。
"""

import json
import logging
import os
import threading
import time

log = logging.getLogger("feiyu.imgquota")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(BASE_DIR, "data", "imgquota.json")

_LOCK = threading.Lock()

# 一次调用扣多少（按各平台公开价换算）
COST = {
    "modelscope": 2.0,     # 魔粒/张（Qwen-Image）
    "ark": 0.0,            # Agent Plan 套餐内，不再按现金记账
    "relay": 5.0,          # 点/张（中转站 1K 图）
    "zhipu4": 0.06,        # 元/张（CogView-4，快档）
    "siliconflow": 0.30,   # 元/张（硅基 Qwen-Image-Edit）
    "arkedit": 0.0,        # Agent Plan 套餐内，按 AFP 记账
}
# Seedream 5.5 的 AFP 抵扣规则（官方 2026-12-15 文档）
# 输入图 25 AFP/张；输出图 ≤2.61M 像素 65 AFP，2.61M~4.63M 像素 115 AFP
AFP_COST = {
    "ark": 65,
    "arkedit": 90,         # 1 张输入 25 + 输出 65
}
DAILY_MC = 250.0           # 魔搭每天能领到的魔粒上限


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _afp_period() -> str:
    """Agent Plan 订阅月从 15 号起算；返回当前订阅周期的起始日。"""
    now = time.localtime()
    y, m, d = now.tm_year, now.tm_mon, now.tm_mday
    if d < 15:
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return f"{y:04d}-{m:02d}-15"


def _budget() -> float:
    """智谱现金余额里还剩多少要能算：以充值总额为基线，减去累计花费。

    智谱没有公开的余额查询接口（只能登录后台看），所以这里自己记账。
    """
    try:
        from . import config

        sub = (config.load().get("image") or {}).get("zhipu") or {}
        return float(sub.get("budget") or 10.0)
    except Exception:
        return 10.0


def _load() -> dict:
    try:
        with open(PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        if d.get("date") != _today():
            # 跨天只清当天计数；月累计 AFP 和智谱累计花费要留住
            keep = {k: d[k] for k in ("zp_spent_total", "afp_used", "afp_period") if k in d}
            d = {"date": _today(), **keep}
    except Exception:
        d = {"date": _today()}
    return d


def _save(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False)
        os.replace(tmp, PATH)
    except Exception as exc:
        log.warning("额度记账写盘失败: %s", exc)


def ark_afp_cost(size: str = "1536x1536", inputs: int = 0) -> int:
    """Seedream 5.5 一次请求的 AFP：输入图 25/张 + 输出图 65 或 115。"""
    px = 0
    try:
        w, h = str(size or "1536x1536").lower().replace("×", "x").split("x", 1)
        px = int(float(w) * float(h))
    except Exception:
        px = 1536 * 1536
    output = 65 if px <= 2_610_000 else 115
    return int(inputs) * 25 + output


def afp_left() -> int:
    """当前套餐剩余 AFP（本地记账 + 控制台基线）。"""
    try:
        return int(summary().get("afp_left") or 0)
    except Exception:
        return 0


def charge(provider: str, n: int = 1) -> None:
    """画成一张记一笔。失败不影响出图。"""
    cost = COST.get(provider)
    if not cost and provider not in AFP_COST:
        return
    with _LOCK:
        d = _load()
        key = provider
        period = _afp_period()
        if d.get("afp_period") != period:
            d["afp_used"] = 0
            d["afp_period"] = period
        if cost:
            d[key] = float(d.get(key) or 0) + cost * n
        d[key + "_imgs"] = int(d.get(key + "_imgs") or 0) + n
        if provider == "zhipu4":
            d["zp_spent_total"] = float(d.get("zp_spent_total") or 0) + cost * n
        afp = AFP_COST.get(provider)
        if afp:
            d["afp_used"] = float(d.get("afp_used") or 0) + afp * n
        _save(d)


def calibrate_zp(real_left: float) -> dict:
    """拿后台看到的真实余额对账，把累计花费反推回去。

    智谱没有余额接口，只能「记账 + 人对账」；对账后越用越准。
    """
    with _LOCK:
        d = _load()
        d["zp_spent_total"] = max(0.0, _budget() - float(real_left))
        d["zp_calibrated_at"] = time.strftime("%Y-%m-%d %H:%M")
        _save(d)
    log.info("智谱余额已对账：剩余 %.2f 元", real_left)
    return summary()


def summary() -> dict:
    d = _load()
    ms_used = float(d.get("modelscope") or 0)
    afp_month = 20000
    afp_base = 0
    afp_base_period = "2026-12-15"
    try:
        from . import config as _cfg

        _ark = ((_cfg.load().get("image") or {}).get("ark") or {})
        afp_month = int(_ark.get("afp_month") or 20000)
        afp_base = int(_ark.get("afp_used0") or 0)
        afp_base_period = str(_ark.get("afp_base_period") or afp_base_period)
    except Exception:
        pass
    period = _afp_period()
    if period != afp_base_period:
        afp_base = 0
    afp_tracked = float(d.get("afp_used") or 0)
    same_period = (not d.get("afp_period")) or d.get("afp_period") == period
    if not same_period:
        afp_tracked = 0
    afp_total = max(0, min(afp_month, afp_base + afp_tracked))
    afp_remain = max(0, afp_month - afp_total)
    return {
        "date": d.get("date"),
        "ms_used": ms_used,
        "ms_imgs": int(d.get("modelscope_imgs") or 0),
        "ms_left": max(0.0, DAILY_MC - ms_used),
        "ark_cost": float(d.get("ark") or 0),
        "ark_imgs": int(d.get("ark_imgs") or 0),
        "relay_pts": float(d.get("relay") or 0),
        "relay_imgs": int(d.get("relay_imgs") or 0),
        "ark_edit_cost": float(d.get("arkedit") or 0),
        "ark_edit_imgs": int(d.get("arkedit_imgs") or 0),
        "sf_cost": float(d.get("siliconflow") or 0),
        "sf_imgs": int(d.get("siliconflow_imgs") or 0),
        "zp4_cost": float(d.get("zhipu4") or 0),
        "zp4_imgs": int(d.get("zhipu4_imgs") or 0),
        "zp_spent": float(d.get("zp_spent_total") or 0),
        "zp_left": max(0.0, _budget() - float(d.get("zp_spent_total") or 0)),
        "zp_calibrated_at": str(d.get("zp_calibrated_at") or ""),
        "afp_month": afp_month,
        "afp_base": afp_base,
        "afp_period": period,
        "afp_tracked": afp_tracked,
        "afp_used_total": afp_total,
        "afp_left": afp_remain,
        "afp_img_left": int(afp_remain // 65),
    }


def line() -> str:
    """状态卡里的一行：够看就行。"""
    s = summary()
    txt = (
        f"🖼 图像额度：魔搭 约剩 {s['ms_left']:.0f}/{DAILY_MC:.0f} 魔粒"
        f"（今天 {s['ms_imgs']} 张）"
    )
    txt += f"；智谱约剩 {s['zp_left']:.2f} 元"
    cal = s.get("zp_calibrated_at") or ""
    if cal:
        txt += f"（{cal[5:10]} 对账）"
    if s["zp4_imgs"]:
        txt += f"（今天快档 {s['zp4_imgs']} 张 {s['zp4_cost']:.2f} 元）"
    if s.get("ark_edit_imgs"):
        txt += f"；方舟编辑今天 {s['ark_edit_imgs']} 张（约 {s['ark_edit_imgs'] * 90} AFP）"
    if s["sf_imgs"]:
        txt += f"；硅基付费今天 {s['sf_imgs']} 张 {s['sf_cost']:.2f} 元"
    try:
        txt += (
            f"；方舟 Agent Plan Small 约剩 {s['afp_left']:.0f} AFP"
            f"（≈{s['afp_img_left']} 张 1536 图，本月已用 {s['afp_used_total']:.0f}/{s['afp_month']}）"
        )
    except Exception:
        txt += "；方舟 Agent Plan 额度未知"
    return txt


def quiet_line() -> str:
    """一直显示：余额是随时想看的信息，不该等画过图才出现。"""
    return line()
