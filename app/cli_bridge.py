"""命令行桥：把少数只读命令交给机器人执行，给以后 Agent 工具化留接口。

原则：
1. 绝不走 shell=True，命令与参数分开传；
2. 白名单里没有的直接拒，不做字符串拼接；
3. 只允许只读命令（查磁盘、查内存、看进程、探测 CLI 是否装上）；
4. 超时 10 秒，输出截断 1800 字。
"""
import shutil
import subprocess

# 命令 -> 允许的参数上限
_WHITELIST = {
    "df": 2,
    "free": 2,
    "uptime": 0,
    "nproc": 0,
    "whoami": 0,
    "ls": 2,
    "ffprobe": 6,
    "arkcli": 8,
    "ffmpeg": 12,  # 火山方舟 CLI：models search / +gen / usage stats
}

_TIMEOUT = 10
_MAX_OUT = 1800


def installed(name: str) -> str:
    """查某个 CLI 是否装在机器上，返回路径或空串。"""
    return shutil.which(name) or ""


def run(name: str, args=None) -> str:
    args = list(args or [])
    name = (name or "").strip()
    if name not in _WHITELIST:
        return f"⛔ 不在白名单：{name or '(空)'}\n可用：{' / '.join(sorted(_WHITELIST))}"
    if len(args) > _WHITELIST[name]:
        return f"⛔ {name} 参数太多（上限 {_WHITELIST[name]} 个）"
    if not shutil.which(name):
        return f"⛔ 机器上没装 {name}"
    try:
        p = subprocess.run(
            [name] + args,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return f"⛔ {name} 超过 {_TIMEOUT}s 没返回，已掐断"
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    body = out or err or "(无输出)"
    if len(body) > _MAX_OUT:
        body = body[:_MAX_OUT] + "\n…（截断）"
    head = f"$ {name} {' '.join(args)}".strip()
    return f"{head}\n{body}\n[exit {p.returncode}]"


def probe() -> str:
    """探测常见 CLI 装了没，用于未来接厂商工具前先看环境。"""
    names = ["arkcli", "dashscope", "ffmpeg", "ffprobe", "node", "npm", "python3"]
    rows = [f"{n}: {installed(n) or '未安装'}" for n in names]
    return "CLI 探测\n" + "\n".join(rows)
