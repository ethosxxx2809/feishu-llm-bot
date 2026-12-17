#!/usr/bin/env bash
# 肥鱼机器人 · VPS 定期清理（临时文件 / pip 缓存 / 旧日志 / 旧部署包）
#
# 用法：
#   sudo bash deploy/vps-gc.sh          # 只清理一次
#   sudo bash deploy/vps-gc.sh --install  # 装成每天自动跑（systemd timer）
#
# 清理规则：
#   /tmp/feiyu_*      超过 1 天 → 删（机器人画图/表格的临时文件，正常退出会自己删，这里兜底）
#   /tmp 其它普通文件  超过 3 天 → 删
#   /tmp 空目录       超过 3 天 → 删
#   pip 缓存          超过 15 天 → 清
#   journal 日志      压到 100M 以内
#   /root/*.tar.gz    超过 14 天 → 删（历次部署包）
#   apt 缓存          清掉

set -uo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

say() { printf '\033[1;32m%s\033[0m\n' "$*"; }

gc_once() {
  local before after
  before=$(df --output=used -k / | tail -1)
  say "① 清 /tmp 里机器人的临时文件（>1 天）"
  find /tmp -maxdepth 1 -name 'feiyu_*' -mtime +1 -delete 2>/dev/null || true

  say "② 清 /tmp 其余普通文件与空目录（>3 天）"
  find /tmp -maxdepth 1 -type f -mtime +3 -delete 2>/dev/null || true
  find /tmp -maxdepth 1 -type d -empty -mtime +3 -delete 2>/dev/null || true

  say "③ 清 pip 缓存（>15 天）"
  if [ -d "$HOME/.cache/pip" ]; then
    find "$HOME/.cache/pip" -type f -mtime +15 -delete 2>/dev/null || true
    find "$HOME/.cache/pip" -type d -empty -delete 2>/dev/null || true
  fi

  say "④ journal 日志压到 100M 以内"
  journalctl --vacuum-size=100M >/dev/null 2>&1 || true

  say "⑤ 清 /root 下超过 14 天的部署包"
  find /root -maxdepth 1 -name '*.tar.gz' -mtime +14 -delete 2>/dev/null || true

  say "⑥ 清 apt 缓存"
  apt-get clean >/dev/null 2>&1 || true

  after=$(df --output=used -k / | tail -1)
  say "完成：释放 $(( (before - after) / 1024 )) MB，当前可用 $(df -h / | awk 'NR==2{print $4}')"
}

install_timer() {
  cat > /etc/systemd/system/feiyu-gc.service <<EOF
[Unit]
Description=肥鱼机器人 · 临时文件定期清理
After=network.target

[Service]
Type=oneshot
ExecStart=/usr/bin/env bash ${APP_DIR}/deploy/vps-gc.sh
Nice=10
IOSchedulingClass=idle
EOF

  cat > /etc/systemd/system/feiyu-gc.timer <<'EOF'
[Unit]
Description=每天清理肥鱼机器人的临时文件

[Timer]
OnCalendar=*-*-* 04:20:00
RandomizedDelaySec=600
Persistent=true

[Install]
WantedBy=timers.target
EOF

  systemctl daemon-reload
  systemctl enable --now feiyu-gc.timer >/dev/null 2>&1
  say "已装定时清理：每天 04:20 左右执行（开机错过会补跑）"
  systemctl list-timers feiyu-gc.timer --no-pager || true
}

gc_once
[ "${1:-}" = "--install" ] && install_timer
exit 0
