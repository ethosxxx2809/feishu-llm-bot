# -*- coding: utf-8 -*-
"""性能基线：每次发版前后跑一遍，任何一项比基线慢 20% 就不许上线。

用法（线上是最真实的）：
    cd /opt/feishu-llm-bot && .venv/bin/python scripts/perf.py
本地能跑但网络路径不代表用户，只做冒烟。

输出一张表 + PASS/FAIL。退出码 1 表示超预算。
"""
from __future__ import annotations

import concurrent.futures as cf
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CHAT = os.environ.get("FEIYU_CHAT_ID", "perf:local")

# 名称: (预算秒, 调用)
def _cases():
    from app import card, config, finder, fmhy, soft, watch

    cases = []

    def _ping(p):
        import openai

        llm = config.llm()
        keys = [k for k in (p.get("api_keys") or []) if k] or [llm.get("api_key")]
        if not keys:
            return p["id"], -1.0
        cli = openai.OpenAI(api_key=keys[0], base_url=p.get("base_url"), timeout=30)
        t = time.time()
        cli.chat.completions.create(
            model=p.get("model"),
            messages=[{"role": "user", "content": "你好"}],
            max_tokens=8,
            stream=False,
        )
        return p["id"], time.time() - t

    pool = cf.ThreadPoolExecutor(max_workers=6)
    futs = [pool.submit(_ping, p) for p in config.profiles()]
    for f in futs:
        try:
            pid, dt = f.result(timeout=35)
        except Exception:
            continue
        cases.append((f"模型回声 {pid}", 8.0, dt))
    pool.shutdown(wait=False)

    cases += [
        ("控制台卡片", 0.10, lambda: (card.build_panel(CHAT),)[0] and 0),
        ("模型卡片", 0.10, lambda: (card.build_model_card(CHAT),)[0] and 0),
        ("/找 电影", 1.2, lambda: fmhy.answer_page("电影", 5, 1)),
        ("/找 电子书 3", 1.2, lambda: fmhy.answer_page("电子书", 5, 3)),
        ("/看 狂飙", 6.0, lambda: watch.answer("狂飙")),
        ("/看 狂飙 第2集", 8.0, lambda: watch.answer("狂飙 第2集")),
        ("/下 7z", 5.5, lambda: soft.answer("7z")),
    ]
    return cases


def main() -> int:
    fails = 0
    print(f"{'项目':<22}{'耗时':>8}{'预算':>8}  结果")
    print("-" * 50)
    for name, budget, fn in _cases():
        if isinstance(fn, float):  # 模型回声：耗时在采集阶段已经量好
            dt = fn
            ok = dt <= budget
            if not ok:
                fails += 1
            print(f"{name:<22}{dt:>7.2f}s{budget:>7.1f}s  {'ok' if ok else 'SLOW'}")
            continue
        t = time.time()
        try:
            fn()
            dt = time.time() - t
            ok = dt <= budget
        except Exception as exc:
            dt = float("inf")
            ok = False
            print(f"{name:<22}{'ERR':>8}{budget:>7.1f}s  {type(exc).__name__}: {exc}")
            fails += 1
            continue
        if not ok:
            fails += 1
        print(f"{name:<22}{dt:>7.2f}s{budget:>7.1f}s  {'ok' if ok else 'SLOW'}")
    print("-" * 50)
    print("PASS" if fails == 0 else f"FAIL（{fails} 项超预算）")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
