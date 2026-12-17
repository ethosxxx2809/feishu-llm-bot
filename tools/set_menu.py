# -*- coding: utf-8 -*-
"""机器人「千人千面菜单」的读写工具（飞书 bot/v3/bot_menu）。

为什么不用控制台点：控制台菜单编辑器是只读预览，铅笔点不进编辑态；改一次还要重新发版。
这个接口（2026-10 上线）能直接按用户写菜单，5 个一级 × 30 个二级，立刻生效。

用法（在 VPS /opt/feishu-llm-bot 下）：
    .venv/bin/python tools/set_menu.py dump     # 导出当前菜单到 data/menu_personal.json
    .venv/bin/python tools/set_menu.py apply    # 按本文件的 MENU 写入
    .venv/bin/python tools/set_menu.py apply data/menu_personal.json  # 回滚到备份
"""

import json
import os
import sys

import requests

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = os.path.join(BASE, "config.json")
BACKUP = os.path.join(BASE, "data", "menu_personal.json")
API = "https://open.feishu.cn/open-apis/bot/v3/bot_menu"


def _cred(name):
    def walk(d):
        if isinstance(d, dict):
            for k, v in d.items():
                if k == name:
                    return v
                hit = walk(v)
                if hit:
                    return hit
        return None

    return walk(json.load(open(CFG, encoding="utf-8")))


def _token():
    r = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": _cred("app_id"), "app_secret": _cred("app_secret")},
        timeout=15,
    )
    return r.json()["tenant_access_token"]


def _open_id():
    """单聊 chat_id 里的第一个成员就是使用者本人。"""
    token = _token()
    h = {"Authorization": "Bearer " + token}
    cid = (os.environ.get("FEIYU_CHAT_ID") or "").strip()
    if not cid:
        raise SystemExit("请先设置环境变量 FEIYU_CHAT_ID（机器人所在会话的 chat_id）")
    r = requests.get(
        f"https://open.feishu.cn/open-apis/im/v1/chats/{cid}/members",
        headers=h,
        params={"member_id_type": "open_id", "page_size": 10},
        timeout=10,
    ).json()
    return r["data"]["items"][0]["member_id"]


def sm(text):
    """菜单项行为：发送一条文字消息（就是用户在输入框里打出来的那句话）。"""
    return [{"type": "send_message", "send_message": {"text": text}}]


def leaf(name, tag, text):
    return {"name": name, "tag": tag, "i18n_name": {"zh_cn": name}, "behaviors": sm(text)}


def group(name, tag, icon, children):
    return {
        "name": name,
        "tag": tag,
        "i18n_name": {"zh_cn": name},
        "icon": {"ud_icon": {"token": icon, "color": "blue"}},
        "children": children,
    }


MENU = {
    "bot_menu_items": [
        group("控制台", "console", "grid_outlined", [
            leaf("状态面板", "m_panel", "/panel"),
            leaf("当前状态", "m_status", "/status"),
            leaf("余额", "m_wallet", "/余额"),
            leaf("清空对话", "m_clear", "/clear"),
        ]),
        group("画图", "draw", "image_outlined", [
            leaf("怎么画图", "m_draw", "/画图"),
            leaf("换画风", "m_style", "/style"),
            leaf("参考图规则", "m_ref", "/参考图"),
        ]),
        group("视频", "video", "video_outlined", [
            leaf("怎么出视频", "m_video", "/视频"),
        ]),
        group("模型", "model", "robot_outlined", [
            leaf("换模型", "m_model", "/model"),
            leaf("开联网", "m_on", "/search on"),
            leaf("关联网", "m_off", "/search off"),
            leaf("思考模式", "m_think", "/mode think"),
        ]),
        {
            "name": "状态",
            "tag": "status",
            "i18n_name": {"zh_cn": "状态"},
            "icon": {"ud_icon": {"token": "chart_outlined", "color": "blue"}},
            "behaviors": sm("/status"),
        },
    ]
}


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "dump"
    token = _token()
    h = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    uid = _open_id()
    if mode == "apply":
        menu = MENU
        if len(sys.argv) > 2:
            menu = json.load(open(sys.argv[2], encoding="utf-8"))
        r = requests.post(API, headers=h, params={"user_id_type": "open_id"},
                          json={"user_id": uid, "bot_menu": menu}, timeout=15).json()
        print("apply:", r.get("code"), r.get("msg") or "ok")
        # 写完立刻回读，确认服务端收下了
        g = requests.get(API, headers=h, params={"user_id": uid}, timeout=10).json()
        items = ((g.get("data") or {}).get("bot_menu") or {}).get("bot_menu_items") or []
        print("回读:", len(items), "个一级菜单：",
              "、".join(i.get("name", "?") for i in items))
        return
    g = requests.get(API, headers=h, params={"user_id": uid}, timeout=10).json()
    items = ((g.get("data") or {}).get("bot_menu") or {}).get("bot_menu_items") or []
    os.makedirs(os.path.dirname(BACKUP), exist_ok=True)
    json.dump({"bot_menu_items": items}, open(BACKUP, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print("dump:", len(items), "个一级菜单 ->", BACKUP)


if __name__ == "__main__":
    main()
