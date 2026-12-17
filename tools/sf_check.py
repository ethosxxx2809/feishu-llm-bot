# -*- coding: utf-8 -*-
"""硅基流动（SiliconFlow）图生图通道自检：确认 key 能用、模型在、出一张真图。

用法（VPS /opt/feishu-llm-bot 下）：
    .venv/bin/python tools/sf_check.py            # 只列图片模型
    .venv/bin/python tools/sf_check.py --test     # 用一张参考图真跑一次编辑

key 读 config.json → image.siliconflow.api_key；也可以用环境变量 SF_KEY 临时覆盖。
"""

import base64
import json
import os
import sys
import time

import requests

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

CFG = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
SF = (CFG.get("image") or {}).get("siliconflow") or {}
KEY = os.environ.get("SF_KEY") or SF.get("api_key") or ""
HOST = str(SF.get("base") or "https://api.siliconflow.cn").rstrip("/")


def list_models():
    r = requests.get(f"{HOST}/v1/models", headers={"Authorization": "Bearer " + KEY},
                     params={"sub_type": "text-to-image"}, timeout=20)
    print("HTTP", r.status_code)
    if r.status_code != 200:
        print(r.text[:300])
        return []
    ids = [m.get("id") for m in (r.json().get("data") or [])]
    for i in ids:
        if "image" in i.lower() or "kolors" in i.lower():
            print(" -", i)
    return ids


def run_test():
    from app import refimg  # 复用现成的找图（萌娘立绘）

    ref = refimg.pick("八重神子", 1)[0]["bytes"]
    model = SF.get("model") or "Qwen/Qwen-Image-Edit-2509"
    body = {
        "model": model,
        "prompt": "把衣服换成白色针织长裙，背景换成春天的樱花庭院，人物保持不变，不要出现文字、水印、logo",
        "image": "data:image/jpeg;base64," + base64.b64encode(ref).decode(),
        "image_size": SF.get("size") or "1024x1024",
        "batch_size": 1,
        "num_inference_steps": int(SF.get("steps") or 30),
        "guidance_scale": float(SF.get("guidance") or 4.0),
    }
    t0 = time.time()
    r = requests.post(f"{HOST}/v1/images/generations",
                      headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"},
                      json=body, timeout=180)
    print("HTTP", r.status_code, "耗时", round(time.time() - t0, 1), "s")
    if r.status_code != 200:
        print(r.text[:400])
        return
    url = ((r.json().get("images") or [{}])[0] or {}).get("url")
    print("url:", (url or "")[:80])
    if url:
        d = requests.get(url, timeout=60)
        open("/tmp/sf_edit.png", "wb").write(d.content)
        print("saved /tmp/sf_edit.png", len(d.content), "bytes")


if __name__ == "__main__":
    if not KEY:
        raise SystemExit("config.json 里 image.siliconflow.api_key 为空")
    ids = list_models()
    if "--test" in sys.argv:
        run_test()
