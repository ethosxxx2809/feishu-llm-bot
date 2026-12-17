#!/usr/bin/env bash
# 肥鱼机器人 · VPS 一键部署（Ubuntu 22.04 / 24.04 / Debian 12）
#
# 用法（root 或有 sudo 的账号）：
#   tar xzf feiyu-bot-vps.tar.gz
#   cd feishu-llm-bot
#   sudo bash deploy/vps-bootstrap.sh
#
# 做四件事：
#   1. 装依赖（python3-venv、pip、matplotlib 所需字体库），建 .venv
#   2. 内存 <= 2G 时自动加 swap，防止画图时 OOM
#   3. 写 systemd 两个服务 feishu-bot / feishu-lite，开机自启 + 崩溃 5 秒重启
#   4. 设时区 Asia/Shanghai、限日志占用，最后把两个服务拉起来
#
# 之后日常：
#   systemctl status feishu-bot      看状态
#   journalctl -u feishu-bot -f      看日志
#   systemctl restart feishu-bot     改代码后重启

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
PY_BIN="$APP_DIR/.venv/bin/python"

say() { printf '\033[1;32m%s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }
die() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "请用 sudo 运行：sudo bash deploy/vps-bootstrap.sh"

say "① 装系统依赖"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip tzdata fonts-wqy-zenhei \
  fontconfig curl ca-certificates >/dev/null

say "② 建虚拟环境并装 Python 依赖"
[ -d "$APP_DIR/.venv" ] || python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
"$PY_BIN" -c "import lark_oapi, openai, requests, matplotlib, PIL; print('  依赖 OK')"

say "③ 内存不足时加 swap"
MEM_MB=$(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo)
SWAP_MB=$(awk '/SwapTotal/{printf "%d", $2/1024}' /proc/meminfo)
if [ "$SWAP_MB" -lt 1024 ] && [ "$MEM_MB" -lt 3500 ]; then
  if [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
  fi
  swapon /swapfile 2>/dev/null || true
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  sysctl -qw vm.swappiness=20
  say "  已启用 2G swap（内存 ${MEM_MB}MB）"
else
  say "  内存 ${MEM_MB}MB / swap ${SWAP_MB}MB，不需要加"
fi

say "④ 时区与日志上限"
timedatectl set-timezone Asia/Shanghai 2>/dev/null || ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/feiyu.conf <<'EOF'
[Journal]
SystemMaxUse=200M
SystemMaxFileSize=50M
EOF
systemctl restart systemd-journald 2>/dev/null || true

say "⑤ 写 systemd 服务"
write_unit() {
  local name="$1" entry="$2" cfg="$3" desc="$4"
  cat > "/etc/systemd/system/${name}.service" <<EOF
[Unit]
Description=${desc}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONIOENCODING=utf-8
Environment=LANG=C.UTF-8
Environment=TZ=Asia/Shanghai
Environment=BOT_CONFIG=${APP_DIR}/${cfg}
ExecStart=${PY_BIN} -u ${entry}
Restart=always
RestartSec=5
StartLimitIntervalSec=0
MemoryMax=1200M
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
}

write_unit feishu-bot  main.py      config.json      "肥鱼机器人（主版）"
write_unit feishu-lite main_lite.py config_lite.json "肥鱼机器人（轻量版）"

chown -R "$RUN_USER":"$RUN_USER" "$APP_DIR" 2>/dev/null || true
chmod 600 "$APP_DIR"/config*.json 2>/dev/null || true
systemctl daemon-reload

say "⑥ 启动"
systemctl enable --now feishu-bot >/dev/null 2>&1 || systemctl restart feishu-bot
if [ "${WITH_LITE:-0}" = "1" ]; then
  systemctl enable --now feishu-lite >/dev/null 2>&1 || systemctl restart feishu-lite
  say "  轻量版已一起启动"
else
  systemctl disable feishu-lite >/dev/null 2>&1 || true
  say "  只启主版（2G 内存别双开；要两个都跑加 WITH_LITE=1 重跑本脚本）"
fi

sleep 8
systemctl --no-pager --lines=0 status feishu-bot || true
journalctl -u feishu-bot -n 8 --no-pager || true

say "完成。等 60–120 秒看日志里出现 connected to wss 就说明连上飞书了："
say "  journalctl -u feishu-bot -f"
warn "提醒：config*.json 里有密钥，权限已设 600；不要把整目录放到网站可访问的位置。"
