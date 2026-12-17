# -*- coding: utf-8 -*-
"""一条消息看全机状态：云机 + 余额。

菜单点「状态」就回这个。以前只有 /status 那种长报告，五六百字，人不爱看；
这里压成三行，第一眼就是"机器活着、钱还剩多少"。

余额要查三家外部接口，慢的时候 6~8 秒。现在拆开：
云机数据每次现算（毫秒级），余额用 120 秒缓存；过期先回旧值、后台刷新。
缓存落盘，重启后第一句也有余额可看。
"""

import json
import os
import threading
import time

from . import config, imgquota, store, wallet

_START = time.time()
_CACHE: dict = {}          # chat_id -> {"t": 刷新时间, "wallet": 余额段文本}
_CACHE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".stat_cache.json")
_REFRESHING: set = set()
_LOCK = threading.Lock()


def _load_disk() -> None:
    try:
        with open(_CACHE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        now = time.time()
        for k, v in (data or {}).items():
            if isinstance(v, dict) and now - float(v.get("t") or 0) < 6 * 3600:
                _CACHE[k] = v
    except Exception:
        pass


def _save_disk() -> None:
    try:
        tmp = _CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_CACHE, fh, ensure_ascii=False)
        os.replace(tmp, _CACHE_FILE)
    except Exception:
        pass


def _mem() -> str:
    try:
        info = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                info[k.strip()] = int(v.split()[0]) // 1024  # MB
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        return f"{total - avail}M/{total}M"
    except Exception:
        return "读不到"


def _disk() -> str:
    try:
        s = os.statvfs("/")
        total = s.f_blocks * s.f_frsize / 1024**3
        free = s.f_bavail * s.f_frsize / 1024**3
        return f"剩 {free:.0f}G/{total:.0f}G"
    except Exception:
        return "读不到"


def _uptime() -> str:
    try:
        with open("/proc/uptime", encoding="utf-8") as fh:
            sec = int(float(fh.read().split()[0]))
    except Exception:
        sec = int(time.time() - _START)
    if sec < 3600:
        return f"{sec // 60} 分钟"
    if sec < 86400:
        return f"{sec // 3600} 小时 {sec % 3600 // 60} 分"
    return f"{sec // 86400} 天 {sec % 86400 // 3600} 小时"


def _version() -> str:
    try:
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        return "-"


def _machine(chat_id: str) -> list:
    try:
        load = os.getloadavg()
        load_s = f"{load[0]:.2f} {load[1]:.2f}"
    except Exception:
        load_s = "-"
    lines = [
        f"🖥 云机 v{_version()}｜已跑 {_uptime()}｜负载 {load_s}",
        f"内存 {_mem()}｜磁盘 {_disk()}｜飞书长连接正常",
    ]
    try:
        rows = store.usage_summary(chat_id, days=1)
        calls = sum(r[1] for r in rows)
        searched = sum(r[1] for r in rows if str(r[0]).startswith("bocha"))
        net_on = bool(store.get(chat_id)["search"]) if chat_id else False
        net = "🟢 开" if net_on else "⚪ 关"
        lines.append(f"今天：对话 {calls - searched} 次｜联网 {net}·搜 {searched} 次")
    except Exception:
        pass
    try:
        q = imgquota.quiet_line()
        if q:
            lines.append(q)
    except Exception:
        pass
    return lines


def _wallet_text(chat_id: str) -> str:
    parts = []
    try:
        rb = wallet.relay_balance()
        if rb and rb not in ("未配置", "查不到", "已停用"):
            parts.append(f"🔁 中转站：{rb}")
    except Exception:
        pass
    try:
        parts.append(wallet.one_line(chat_id).split("\n要看明细")[0])
    except Exception:
        parts.append("💰 余额这轮没查到，过会儿再发「状态」试试")
    parts.append("明细/充值：发 /wallet")
    return "\n".join(parts)


def _refresh(chat_id: str) -> None:
    with _LOCK:
        if chat_id in _REFRESHING:
            return
        _REFRESHING.add(chat_id)

    def run():
        try:
            text = _wallet_text(chat_id)
            _CACHE[chat_id] = {"t": time.time(), "wallet": text}
            _save_disk()
        except Exception:
            pass
        finally:
            with _LOCK:
                _REFRESHING.discard(chat_id)

    threading.Thread(target=run, daemon=True).start()


def brief(chat_id: str) -> str:
    if not _CACHE:
        _load_disk()
    lines = _machine(chat_id)          # 云机数据永远现算，不吃旧值
    c = _CACHE.get(chat_id)
    if c and time.time() - float(c.get("t") or 0) < 120:
        lines.append("")
        lines.append(c.get("wallet") or "")
        return "\n".join(lines)
    if c:
        _refresh(chat_id)              # 有旧余额：先回旧值
        lines.append("")
        lines.append(c.get("wallet") or "")
        return "\n".join(lines)
    _refresh(chat_id)
    lines.append("")
    lines.append("💰 余额后台刷新中，3~5 秒后再发一次「状态」就是最新")
    return "\n".join(lines)
