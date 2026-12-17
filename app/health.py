# -*- coding: utf-8 -*-
"""自检：机器人报自己的状态。

用户问"你现在什么状态 / 你会什么 / 是不是缺了什么"时，把真实的运行时数据
交给模型，让它照着念，而不是凭印象编。

只读：不写配置、不动会话、不发外部请求。
开关：无（常开），配置坏了也要能报出来。
"""

import importlib
import os
import re
import time

from . import config, store

_START = time.time()
_NAME = "feiyu.health"

# 主版该有的能力；缺了就是真缺（轻量版不检查这些）
_EXPECTED = ("search", "memory", "self_check")

_ASK = re.compile(
    r"(你(现在)?(是)?(什么|啥|怎么样|怎么)?(的)?状态|你状态(怎么样|如何)|"
    r"自检|体检|"
    r"你会(什么|啥|哪些|点啥)|你能(干|做)(什么|啥)|"
    r"你(有|支持)(什么|啥|哪些)(功能|能力)|"
    r"你是不是(坏|挂|少|缺|傻)|你缺(什么|啥|东西)|少了(什么|啥)|缺(什么|啥)|"
    r"部署在|跑在|装在哪|放在哪|在哪个(服务器|机器|云|地方)|你的?(服务器|机器|主机|云|IP)|"
    r"你现在在(哪|哪儿)|你在哪(里|儿)?|"
    r"你(现在)?(卡不卡|卡吗|慢不慢|反应(快|慢)|是不是(卡|慢))|"
    r"报(一下)?(状态|配置)|你的?(配置|设置)|你是什么(模型|版本)|用的(是)?什么(模型|版本))",
    re.I,
)


def looks_like_ask(text: str) -> bool:
    """判断是不是在问"你自己怎么样"。"""
    t = (text or "").strip()
    return bool(t) and len(t) <= 60 and bool(_ASK.search(t))


def _where() -> str:
    """机器人自己跑在哪。必答项：以前问"你部署在哪"，模型只能瞎猜或说"我看不到"。"""
    import socket

    host = ""
    try:
        host = socket.gethostname()
    except Exception:
        pass
    ip = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))  # 只为拿出口网卡地址，不发包
            ip = s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        pass
    try:
        osr = open("/etc/os-release", encoding="utf-8").read()
        name = next((l.split("=", 1)[1].strip('"') for l in osr.splitlines() if l.startswith("PRETTY_NAME=")), "")
    except Exception:
        name = ""
    disk = ""
    try:
        u = os.statvfs("/")
        total = u.f_blocks * u.f_frsize / 1024**3
        free = u.f_bavail * u.f_frsize / 1024**3
        disk = f"，磁盘 {total:.0f}G 剩 {free:.0f}G"
    except Exception:
        pass
    return (
        f"这台云服务器（Ubuntu{(' ' + name.split(' ', 1)[1]) if ' ' in name else ''}，"
        f"主机名 {host or '-'}，内网 {ip or '-'}{disk}）；"
        f"代码在 /opt/feishu-llm-bot，systemd 服务名 feishu-bot，"
        f"通过飞书长连接收发消息，不在你的电脑上跑"
    )


def _uptime(sec: float) -> str:
    sec = int(max(0, sec))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    if m:
        return f"{m}分{s}秒"
    return f"{s}秒"


def _rss_mb() -> float:
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def _dep_ver(name: str) -> str:
    try:
        mod = importlib.import_module(name)
        return str(getattr(mod, "__version__", "") or "已装")
    except Exception:
        return ""


def _turns(chat_id: str) -> int:
    try:
        import bot  # 延迟导入，避免循环引用

        with bot.HISTORY_LOCK:
            return len(bot.HISTORY.get(chat_id) or []) // 2
    except Exception:
        return -1


def _log_tail(kb: int = 200) -> tuple:
    """只读日志尾部，不扫全文件。返回（警告/错误条数, 最后一条摘要）。"""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot.log")
    cnt, last = 0, ""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - kb * 1024))
            lines = f.read().decode("utf-8", "ignore").splitlines()[-500:]
    except OSError:
        return 0, ""
    for ln in lines:
        if " ERROR " in ln or "Traceback" in ln or " WARNING " in ln:
            cnt += 1
            last = ln.strip()[-150:]
    return cnt, last


def report(chat_id: str = None) -> str:
    cfg = config.load()
    feats = cfg.get("features") or {}
    llm = cfg.get("llm") or {}
    fs = cfg.get("feishu") or {}
    try:
        st = store.get(chat_id) if chat_id else {}
    except Exception:
        st = {}
    is_lite = "lite" in os.path.basename(config.CONFIG_PATH).lower()
    who = "轻量版" if is_lite else "正常版"

    out = [f"【机器自检 · {who} · 实测数据，不是估计】"]
    out.append(f"部署：{_where()}")
    out.append(
        f"进程：pid {os.getpid()}，本次启动以来 {_uptime(time.time() - _START)}，"
        f"内存 {_rss_mb():.0f}MB"
    )

    mode = (st.get("mode") or "normal").lower()
    mode_name = {
        "normal": "关闭（正常跑）",
        "think": "思考",
        "collab": "多模型协同",
        "fast": "速度",
    }.get(mode, mode)
    picked = st.get("model")
    prof = next((x for x in config.profiles() if x.get("id") == picked), None)
    if prof:
        model = f"{prof.get('label') or prof.get('id')}（{prof.get('model')}）"
    else:
        model = llm.get("model") or picked or "-"
    out.append(f"档位：{mode_name}｜模型：{model}")

    flags = [
        "联网 " + ("开" if feats.get("search") else "关"),
        "链接直读 " + ("开" if feats.get("webfetch") else "关"),
        "记忆 " + ("开" if feats.get("memory", True) else "关"),
        "复杂题自查 " + ("开" if feats.get("self_check") else "关"),
        "多模型协同 " + ("开" if feats.get("models") else "关"),
    ]
    if chat_id:
        flags.insert(1, "本会话联网 " + ("开" if st.get("search") else "关"))
    out.append("功能：" + "｜".join(flags))

    cap = int(llm.get("max_history_rounds", 10) or 10)
    turns = _turns(chat_id) if chat_id else -1
    out.append(f"记忆：上限 {cap} 轮" + (f"，本会话已存 {turns} 轮" if turns >= 0 else ""))

    profiles = config.profiles()
    gaps = []
    if not str(fs.get("app_id") or "").strip() or not str(fs.get("app_secret") or "").strip():
        gaps.append("飞书凭证没配全（连得上只是运气，尽早补）")
    if not str(llm.get("api_key") or "").strip():
        gaps.append("主模型 api_key 为空")
    if not profiles:
        gaps.append("没有可用模型档案（llm_profiles 全关或没填 base_url）")
    if not is_lite:
        for k in _EXPECTED:
            if k not in feats:
                gaps.append(f"features 缺 {k}")
    no_key = [p.get("id") or "?" for p in profiles if not (p.get("api_keys") or [])]
    if no_key:
        gaps.append("这些档案没 key：" + "、".join(no_key))
    try:
        perm = oct(os.stat(config.CONFIG_PATH).st_mode & 0o777)
        if perm != "0o600":
            gaps.append(f"config.json 权限是 {perm}，建议 600")
    except OSError:
        gaps.append("config.json 读不到")

    deps = []
    for name in ("requests", "openai", "lark_oapi"):
        v = _dep_ver(name)
        deps.append(f"{name} {v}" if v else f"{name} ❌未装")
    out.append("依赖：" + "｜".join(deps))

    cnt, last = _log_tail()
    out.append(f"日志：最近约 500 行里 {cnt} 条警告/错误" + (f"；最后一条：{last}" if cnt and last else ""))

    if gaps:
        out.append("⚠ 确实缺东西：" + "；".join(gaps))
    else:
        out.append("✅ 该有的都在，没查出缺件")
    out.append("（以上是程序实测值；被问到就照这个说，别自己加戏）")
    return "\n".join(out)
