#!/usr/bin/env bash
# 容器重建 / 重启后一键拉起肥鱼机器人（主版 + 轻量版）。
# 用法： bash deploy/recover.sh
# 背景：/opt/gem/supervisord/ 是临时目录，容器一重启里面的自定义 conf 就没了，
#       进程随之消失（表现：飞书发消息没人回）。
#
# 本脚本做两件事：
#   1. 把守护配置放进仓库里的 deploy/conf.d/（持久目录，重启不丢）；
#   2. 把 supervisord 的 include 永久指过去。
#      这样以后重启，supervisord 自己就会带起两个机器人，不用再手动跑。

set -e
cd "$(dirname "$0")/.."

CONF_DIR="$(pwd)/deploy/conf.d"

echo "1/4 安装守护配置到持久目录"
mkdir -p "$CONF_DIR"
cp deploy/supervisord.feishu-bot.v12.conf "$CONF_DIR/feishu-bot.conf"
cp deploy/supervisord.feishu-lite.conf "$CONF_DIR/feishu-lite.conf"

echo "2/4 检查 supervisord 的 include"
sudo python3 - "$CONF_DIR" <<'PY'
import sys

conf_dir = sys.argv[1]
path = "/opt/gem/supervisord.conf"
text = open(path).read()
entry = conf_dir + "/*.conf"

if entry in text:
    print("    include 已就位，跳过")
else:
    anchor = "files=/opt/gem/supervisord/*.conf"
    if anchor not in text:
        raise SystemExit("✗ 找不到 include 锚点，请手动检查 " + path)
    open(path, "w").write(text.replace(anchor, anchor + " " + entry, 1))
    print("    include 已指向持久目录：" + entry)
PY

# 老位置若还留着同名 conf，会和持久目录里的重复，supervisor 会报 duplicate
sudo rm -f /opt/gem/supervisord/feishu-bot.conf \
          /opt/gem/supervisord/feishu-lite.conf 2>/dev/null || true

echo "3/4 让 supervisor 重新加载"
sudo supervisorctl -c /opt/gem/supervisord.conf reread
sudo supervisorctl -c /opt/gem/supervisord.conf update

echo "4/4 当前状态"
sudo supervisorctl -c /opt/gem/supervisord.conf status feishu-bot feishu-lite || true
echo
echo "启动约需 40 秒到 2 分钟（冷启动时磁盘 IO 慢，会卡一会儿）。"
echo "确认连上： grep 'connected to wss' bot.log | tail -1"
echo "          grep 'connected to wss' bot_lite.log | tail -1"
