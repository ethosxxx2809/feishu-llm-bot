#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""轻量版入口：DeepSeek + Kimi，联网搜索 + 办公三件套（Word/Excel/PPT）。

和主机器人共用全部扩展层（app/ 包），只是换了配置文件与飞书应用凭证。
启动：BOT_CONFIG=config_lite.json python3 main_lite.py
"""
import os

BASE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("BOT_CONFIG", os.path.join(BASE, "config_lite.json"))

import main  # noqa: F401  应用全部猴子补丁
import bot   # noqa: E402

if __name__ == "__main__":
    bot.main()
