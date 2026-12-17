#!/usr/bin/env bash
# 飞书大模型机器人 · 一键安装 / 启动 / 停止
#
#   bash install.sh     安装依赖 + 生成配置 + 后台启动（默认动作）
#   bash install.sh stop     停止
#   bash install.sh restart  重启（改了代码用这个）
#   bash install.sh status   看是否在跑
#   bash install.sh logs     跟踪日志
#
# 前提：Python 3.9+；Debian/Ubuntu 还需要 python3-venv（脚本会提示怎么装）
# 换 pip 源：PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple bash install.sh

set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
VENV_DIR=".venv"
VENV_PY="$VENV_DIR/bin/python3"
PID_FILE="data/bot.pid"
LOG_FILE="bot.log"

say() { printf '%s\n' "$*"; }
die() { printf '✗ %s\n' "$*" >&2; exit 1; }

running_pid() {
  [ -f "$PID_FILE" ] || return 1
  local pid
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [ -n "${pid:-}" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  printf '%s' "$pid"
}

cmd_stop() {
  local pid
  if pid="$(running_pid)"; then
    say "停止 pid $pid ..."
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do
      running_pid >/dev/null || break
      sleep 0.5
    done
    if running_pid >/dev/null; then
      say "还在跑，强制结束"
      kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
    say "已停止"
  else
    rm -f "$PID_FILE"
    say "没在跑"
  fi
}

cmd_status() {
  local pid
  if pid="$(running_pid)"; then
    say "● 运行中  pid $pid  日志 $LOG_FILE"
  else
    say "○ 未运行"
    return 1
  fi
}

cmd_logs() {
  [ -f "$LOG_FILE" ] || die "还没有日志（从没启动过）"
  tail -f "$LOG_FILE"
}

cmd_start() {
  mkdir -p data

  # 1. Python
  command -v "$PY" >/dev/null 2>&1 || die "找不到 $PY，先装 Python 3.9+"
  "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
    || die "Python 版本太低：$("$PY" -V 2>&1)，需要 3.9+"

  # 2. 虚拟环境
  if [ ! -x "$VENV_PY" ]; then
    say "创建虚拟环境 $VENV_DIR ..."
    if ! "$PY" -m venv "$VENV_DIR" 2>/dev/null; then
      die "venv 创建失败。Debian/Ubuntu 先执行： sudo apt install -y python3-venv"
    fi
  fi

  # 3. 依赖
  say "安装依赖 ..."
  "$VENV_PY" -m pip install -q --upgrade pip
  "$VENV_PY" -m pip install -q -r requirements.txt

  # 3.5 扩展接入（链接直读 + 运行时自检）
  # 仓库里的 router.py 是原版内核，这两项能力靠补丁脚本接进去；幂等，接过的会跳过
  if [ -f scripts/apply_extensions.py ]; then
    say "接入扩展（链接直读 / 运行时自检）..."
    "$VENV_PY" scripts/apply_extensions.py || die "扩展接入失败，把上面几行报错发我"
  fi

  # 4. 配置
  if [ ! -f config.json ]; then
    say ""
    say "还没有 config.json，先填几个值（飞书 App ID/Secret + 模型 key）"
    say ""
    "$VENV_PY" scripts/setup_config.py || die "配置没填完，重新执行 bash install.sh"
  else
    say "已有 config.json，跳过配置生成（要重填：先删掉它再跑）"
  fi

  # 5. 启动
  local pid
  if pid="$(running_pid)"; then
    say "已经在跑（pid $pid）。改了代码用： bash install.sh restart"
    return 0
  fi

  say "启动 ..."
  nohup "$VENV_PY" -u main.py >> "$LOG_FILE" 2>&1 &
  echo $! > "$PID_FILE"
  sleep 3

  if pid="$(running_pid)"; then
    say ""
    say "✓ 已启动（pid $pid），日志：$LOG_FILE"
    if grep -q "connected to wss" "$LOG_FILE" 2>/dev/null; then
      say "✓ 长连接已建立"
    else
      say "… 还在连飞书，看日志确认为止： bash install.sh logs"
    fi
    say ""
    say "现在去飞书：搜索这个机器人 → 单聊发「你好」；群里 @ 它也行。"
    say "第一条回复能出来，就装完了。"
  else
    say "✗ 启动失败，最后 20 行日志："
    tail -20 "$LOG_FILE" 2>/dev/null || true
    rm -f "$PID_FILE"
    exit 1
  fi
}

case "${1:-start}" in
  start|install) cmd_start ;;
  stop)    cmd_stop ;;
  restart) cmd_stop; cmd_start ;;
  status)  cmd_status ;;
  logs)    cmd_logs ;;
  *) die "用法：bash install.sh [start|stop|restart|status|logs]" ;;
esac
