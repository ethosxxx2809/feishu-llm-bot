# -*- coding: utf-8 -*-
"""生成 config.json：问 5 个值，写进模板，顺手检查格式。

为什么单独一个脚本：装机时最烦的是"打开 JSON 手动改 3 个地方还怕改坏"。
这里只问必要的，其余字段保持模板默认。

用法：
    python3 scripts/setup_config.py                 # 交互问
    python3 scripts/setup_config.py --app-id cli_xxx --app-secret xxx \
        --api-key sk-xxx --base-url https://api.deepseek.com --model deepseek-chat
    python3 scripts/setup_config.py --force         # 覆盖已有 config.json
"""

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL = os.path.join(ROOT, "config.example.json")
OUT = os.path.join(ROOT, "config.json")

PLACEHOLDER_APP = "cli_xxxxxxxxxxxxxxxx"
PLACEHOLDER_KEY = "sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def ask(label: str, default: str = "", secret: bool = False) -> str:
    if not sys.stdin.isatty():
        return default
    tip = f"（回车用默认值 {default}）" if default else ""
    while True:
        if secret:
            import getpass

            val = getpass.getpass(f"{label}{tip}: ").strip()
        else:
            val = input(f"{label}{tip}: ").strip()
        if val:
            return val
        if default:
            return default
        print("  这个必填。")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-id")
    ap.add_argument("--app-secret")
    ap.add_argument("--api-key")
    ap.add_argument("--base-url")
    ap.add_argument("--model")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的 config.json")
    a = ap.parse_args()

    if os.path.exists(OUT) and not a.force:
        print("config.json 已存在，没有覆盖。要重来加 --force（原文件不会被删，先备份更好）。")
        return 0
    if not os.path.exists(TPL):
        print("找不到 config.example.json，请在项目根目录运行。")
        return 1

    with open(TPL, encoding="utf-8") as f:
        cfg = json.load(f)

    print("=== 飞书应用凭证（开放平台 → 你的应用 → 凭证与基础信息）===")
    app_id = a.app_id or ask("App ID", os.environ.get("FEISHU_APP_ID", ""))
    app_secret = a.app_secret or ask("App Secret", os.environ.get("FEISHU_APP_SECRET", ""), secret=True)

    print("\n=== 模型 API（任意 OpenAI 兼容接口）===")
    print("DeepSeek：https://api.deepseek.com        模型 deepseek-chat")
    print("Kimi   ：https://api.moonshot.cn/v1       模型 kimi-k3")
    base_url = a.base_url or ask("base_url", os.environ.get("LLM_BASE_URL", "https://api.deepseek.com"))
    model = a.model or ask("model", os.environ.get("LLM_MODEL", "deepseek-chat"))
    api_key = a.api_key or ask("api_key", os.environ.get("LLM_API_KEY", ""), secret=True)

    cfg["feishu"]["app_id"] = app_id
    cfg["feishu"]["app_secret"] = app_secret

    cfg["llm"]["base_url"] = base_url
    cfg["llm"]["model"] = model
    cfg["llm"]["api_key"] = api_key
    cfg["llm"]["provider"] = model.split("-")[0] if "-" in model else model

    profiles = cfg.get("llm_profiles") or []
    if profiles:
        profiles[0]["base_url"] = base_url
        profiles[0]["model"] = model
        profiles[0]["api_keys"] = [api_key]
        profiles[0]["label"] = model
    # 只留刚填的这一档，别让新装用户一打开就看到一堆占位符档案
    first_id = profiles[0]["id"] if profiles else None
    cfg["llm_profiles"] = [p for p in profiles if p.get("id") == first_id]

    bad = []
    if not app_id or app_id == PLACEHOLDER_APP:
        bad.append("App ID 还是占位符")
    if not app_secret or set(app_secret) == {"x"}:
        bad.append("App Secret 还是占位符")
    if not api_key or api_key == PLACEHOLDER_KEY:
        bad.append("模型 api_key 还是占位符")
    if bad:
        print("\n还不能用：" + "；".join(bad))
        print("重新运行：python3 scripts/setup_config.py --force")
        return 1

    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(OUT, 0o600)
    except OSError:
        pass

    print(f"\n已写入 {OUT}（权限 600）")
    print("下一步：bash install.sh   或   python3 main.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
