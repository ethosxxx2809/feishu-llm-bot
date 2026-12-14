#!/usr/bin/env bash
# 容器重建后一键拉起肥鱼机器人（主版 + 轻量版）。
# 用法： bash deploy/recover.sh
# 场景：云主机被重置/重建时，/opt/gem/supervisord/ 下的 conf 会丢，
#       进程随之消失（表现：飞书发消息没反应）。本脚本把仓库里的配置装回去。
# 注意：先按实际路径改好两份 conf 里的 directory。

set -e
cd "$(dirname "$0")/.."

echo "1/3 安装守护配置"
sudo cp deploy/supervisord.feishu-bot.v12.conf /opt/gem/supervisord/feishu-bot.conf
sudo cp deploy/supervisord.feishu-lite.conf /opt/gem/supervisord/feishu-lite.conf

echo "2/3 让 supervisor 重新加载"
sudo supervisorctl -c /opt/gem/supervisord.conf reread
sudo supervisorctl -c /opt/gem/supervisord.conf update

echo "3/3 当前状态"
sudo supervisorctl -c /opt/gem/supervisord.conf status feishu-bot feishu-lite || true
echo
echo "看日志： tail -f bot.log（主版） / tail -f bot_lite.log（轻量版），出现 connected to wss:// 即为连上"
