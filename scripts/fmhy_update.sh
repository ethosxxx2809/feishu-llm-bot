#!/bin/sh
# 每周把 FMHY 目录换成最新的一份；失败就保留旧的，不影响机器人。
set -u
APP=/opt/feishu-llm-bot
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

URL=$("$APP/.venv/bin/python" - <<'PY'
import json, urllib.request
print(json.load(urllib.request.urlopen("https://registry.npmjs.org/fmhy-mcp/latest", timeout=25))["dist"]["tarball"])
PY
) || exit 0

[ -n "${URL:-}" ] || exit 0
curl -fsSL --max-time 90 -o "$TMP/p.tgz" "$URL" || exit 0
tar xzf "$TMP/p.tgz" -C "$TMP" package/data/index.json.gz 2>/dev/null || exit 0
[ -s "$TMP/package/data/index.json.gz" ] || exit 0

OLD=$(md5sum "$APP/data/fmhy.json.gz" | cut -d' ' -f1)
NEW=$(md5sum "$TMP/package/data/index.json.gz" | cut -d' ' -f1)
if [ "$OLD" != "$NEW" ]; then
  cp "$TMP/package/data/index.json.gz" "$APP/data/fmhy.json.gz"
  echo "fmhy index updated at $(date -Is)"
else
  echo "fmhy index unchanged at $(date -Is)"
fi
