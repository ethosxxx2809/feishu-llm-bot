# -*- coding: utf-8 -*-
"""巡检：内存、磁盘、负载、额度，一条消息看完，防止 2G 小机器悄悄跑爆。"""
import os


def _mem():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0])
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", 0)
    return total, avail


def snapshot() -> str:
    total, avail = _mem()
    used_pct = (1 - avail / total) * 100 if total else 0
    st = os.statvfs("/")
    disk_total = st.f_blocks * st.f_frsize
    disk_free = st.f_bavail * st.f_frsize
    disk_pct = (1 - disk_free / disk_total) * 100
    load = os.getloadavg()
    rows = [
        f"内存 {used_pct:.0f}%（可用 {avail//1024}MB / 共 {total//1024}MB）",
        f"磁盘 {disk_pct:.0f}%（剩 {disk_free//1024**3}GB / 共 {disk_total//1024**3}GB）",
        f"负载 {load[0]:.2f} / {load[1]:.2f} / {load[2]:.2f}",
    ]
    try:
        from . import imgquota
        rows.append(imgquota.line())
    except Exception:
        pass
    warn = []
    if used_pct > 80:
        warn.append("内存超 80%，该清理或升配了")
    if disk_pct > 85:
        warn.append("磁盘超 85%")
    if load[0] > 3:
        warn.append("负载偏高，可能有任务堆积")
    return "巡检\n" + "\n".join(rows) + ("\n⚠ " + "；".join(warn) if warn else "\n一切正常")
