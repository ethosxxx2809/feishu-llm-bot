#!/usr/bin/env bash
# 启动飞书 LLM 机器人。用法：./run.sh
set -euo pipefail
cd "$(dirname "$0")"

# 可选：指定其他配置文件 BOT_CONFIG=xxx ./run.sh
exec python3 bot.py
