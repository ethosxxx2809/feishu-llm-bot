#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署自检：飞书应用凭证、权限、长连接，一次查完缺什么。

用法：
    python3 scripts/check_deploy.py                  # 读 config.json
    python3 scripts/check_deploy.py -c config_lite.json
    python3 scripts/check_deploy.py --app-id cli_xxx --app-secret yyy
    python3 scripts/check_deploy.py --send-to ou_xxx # 真发一条测试消息
    python3 scripts/check_deploy.py --no-log         # 跳过本地日志检查

退出码：0 全部通过；1 有阻塞项；2 配置读不到。
"""

import argparse
import json
import os
import re
import sys

try:
    import requests
except ImportError:
    print("缺少 requests，先跑 pip install -r requirements.txt")
    sys.exit(2)

BASE = "https://open.feishu.cn/open-apis"
OK, BAD, INFO = "✓", "✗", "·"

AUTH_HINT = {
    10003: "App ID 格式不对，检查是不是抄漏了 cli_ 前缀",
    10014: "App Secret 不对，去「凭证与基础信息」重新复制",
    10012: "应用不存在，确认 App ID 属于当前企业",
}
NO_PERM = 99991672


def placeholder(value):
    return not value or bool(re.match(r"^(x{6,}|sk-x+|cli_x)", str(value), re.I))


class Check:
    def __init__(self):
        self.fail = 0
        self.unknown = 0

    def ok(self, msg):
        print(f"{OK} {msg}")

    def bad(self, msg, fix=""):
        self.fail += 1
        print(f"{BAD} {msg}")
        if fix:
            print(f"    → {fix}")

    def note(self, msg):
        self.unknown += 1
        print(f"{INFO} {msg}")


def load_from_file(path):
    if not os.path.exists(path):
        print(f"{BAD} 找不到 {path}")
        print("    → 先跑 python3 scripts/setup_config.py 生成配置")
        sys.exit(2)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"{BAD} {path} 不是合法 JSON：{exc}")
        sys.exit(2)


def get_token(app_id, app_secret):
    resp = requests.post(
        f"{BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=15,
    )
    data = resp.json()
    if data.get("code") == 0:
        return data.get("tenant_access_token"), None
    return None, data


def check_token(c, app_id, app_secret):
    if placeholder(app_id):
        c.bad("App ID 还是占位符", "填 config.json 的 feishu.app_id")
        return None
    if placeholder(app_secret):
        c.bad("App Secret 还是占位符", "填 config.json 的 feishu.app_secret")
        return None

    try:
        token, err = get_token(app_id, app_secret)
    except Exception as exc:
        c.bad(f"连不上 open.feishu.cn：{exc}", "检查服务器能不能出网、DNS 是否正常")
        return None

    if err:
        code = err.get("code")
        c.bad(
            f"拿不到 tenant_access_token（code={code} {err.get('msg')}）",
            AUTH_HINT.get(code, "多半是 App ID / Secret 抄错，或应用还没发布"),
        )
        return None

    c.ok("凭证有效，换到了 tenant_access_token")
    return token


def check_chat_permission(c, token):
    try:
        resp = requests.get(
            f"{BASE}/im/v1/chats",
            headers={"Authorization": f"Bearer {token}"},
            params={"page_size": 1},
            timeout=15,
        )
        data = resp.json()
    except Exception as exc:
        c.bad(f"读群列表失败：{exc}")
        return

    if data.get("code") == 0:
        c.ok("读群列表通过（im:chat:readonly 已开）")
    elif data.get("code") == NO_PERM:
        c.bad(
            "没有读群权限",
            "开放平台 → 权限管理 → 开通 im:chat:readonly，然后重新发布版本",
        )
    else:
        c.bad(f"读群列表返回 code={data.get('code')} {data.get('msg')}")


def check_upload(c, token):
    try:
        resp = requests.post(
            f"{BASE}/im/v1/files",
            headers={"Authorization": f"Bearer {token}"},
            data={"file_type": "stream", "file_name": "deploy-check.txt"},
            files={"file": ("deploy-check.txt", b"deploy check\n", "text/plain")},
            timeout=20,
        )
        data = resp.json()
    except Exception as exc:
        c.bad(f"上传测试文件失败：{exc}")
        return

    if data.get("code") == 0:
        c.ok("收发文件通过（im:resource 已开）")
    elif data.get("code") == NO_PERM:
        c.bad(
            "没有文件收发权限",
            "权限管理 → 开通 im:resource，然后重新发布版本",
        )
    else:
        c.bad(f"上传测试文件返回 code={data.get('code')} {data.get('msg')}")


def check_send(c, token, send_to):
    target = send_to or "ou_00000000000000000000000000000000"
    try:
        resp = requests.post(
            f"{BASE}/im/v1/messages",
            headers={"Authorization": f"Bearer {token}"},
            params={"receive_id_type": "open_id"},
            json={
                "receive_id": target,
                "msg_type": "text",
                "content": json.dumps({"text": "自检消息，收到即说明发送权限正常"}, ensure_ascii=False),
            },
            timeout=15,
        )
        data = resp.json()
    except Exception as exc:
        c.bad(f"发消息接口失败：{exc}")
        return

    if data.get("code") == 0:
        c.ok("发消息通过（im:message:send_as_bot 已开）")
    elif data.get("code") == NO_PERM:
        c.bad(
            "没有发消息权限",
            "权限管理 → 开通 im:message:send_as_bot，然后重新发布版本",
        )
    elif send_to:
        c.bad(f"发消息失败 code={data.get('code')} {data.get('msg')}")
    else:
        c.note(
            "发送权限没做离线探测（用假 open_id 试会返回「接收者无效」）"
            "，要确认就加 --send-to 你的 open_id 真发一条"
        )


def check_log(c, log_path):
    if not os.path.exists(log_path):
        c.note(f"没找到 {log_path}，可能还没用 install.sh 起过")
        return
    try:
        with open(log_path, encoding="utf-8", errors="ignore") as f:
            tail = f.readlines()[-400:]
    except Exception as exc:
        c.note(f"读日志失败：{exc}")
        return

    if any("connected to wss" in line for line in tail):
        c.ok("长连接已建立（日志里有 connected to wss）")
    else:
        c.note("日志里没看到 connected to wss，进程可能没起或事件订阅没配")


def main():
    ap = argparse.ArgumentParser(description="飞书机器人部署自检")
    ap.add_argument("-c", "--config", default="config.json")
    ap.add_argument("--app-id")
    ap.add_argument("--app-secret")
    ap.add_argument("--send-to", help="用这个 open_id 真发一条测试消息")
    ap.add_argument("--no-log", action="store_true", help="跳过本地日志检查")
    args = ap.parse_args()

    if args.app_id and args.app_secret:
        app_id, app_secret = args.app_id, args.app_secret
        log_path = "bot.log"
    else:
        cfg = load_from_file(args.config)
        feishu = cfg.get("feishu") or {}
        app_id = feishu.get("app_id", "")
        app_secret = feishu.get("app_secret", "")
        base = os.path.splitext(args.config)[0]
        log_path = "bot_lite.log" if base.endswith("_lite") else "bot.log"

    print(f"检查对象：{app_id or '(空)'}\n")

    c = Check()
    token = check_token(c, app_id, app_secret)

    if token:
        check_chat_permission(c, token)
        check_upload(c, token)
        check_send(c, token, args.send_to)

    if not args.no_log:
        check_log(c, log_path)

    print()
    if c.fail:
        print(f"结果：{c.fail} 项阻塞。按上面的 → 改完，重启进程再跑一次。")
        print("注意：改权限之后必须在「版本管理与发布」里重新发布一次，否则不生效。")
        sys.exit(1)

    print("结果：没有阻塞项。")
    if c.unknown:
        print(f"还有 {c.unknown} 项没自动验证（事件订阅、接收消息）——去飞书给机器人发一句「你好」就能确认。")
    sys.exit(0)


if __name__ == "__main__":
    main()
