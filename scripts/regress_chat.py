# -*- coding: utf-8 -*-
"""对话质量回归：逻辑、连贯、指令遵循、速度。

用法（在项目根目录）：
    PYTHONPATH=/home/user/.local/lib/python3.12/site-packages python3 scripts/regress_chat.py [profile_id ...]

不经过飞书，直接走 app.router（与线上同一条链路，但关掉联网搜索，避免干扰）。
结果只打印，不改任何配置。
"""

import sys
import time

sys.path.insert(0, ".")

from app import router, store  # noqa: E402

CHAT = "regress:local"

CASES = [
    ("逻辑", "树上有 10 只鸟，开枪打死 1 只，树上还剩几只？用一句话回答并说明理由。"),
    ("指令", "只输出阿拉伯数字，不要任何解释：3 加 5 等于几？"),
    ("常识", "用两句话说明为什么早睡重要。"),
    ("中文", "把这句话改得更顺口，只输出改后的版本：我昨天去了医院看病，然后医生给我开了药，然后我就回家了。"),
]

FOLLOW_UP = ("连贯", "我叫老六，正在做一个飞书机器人。", "我叫什么？我在做什么？只回答这两件事。")


def run_round(profile_id: str):
    store.set_model(CHAT, profile_id)
    store.set_search(CHAT, False)
    router.bind_chat(CHAT)
    print(f"\n===== {profile_id} =====")
    total = 0.0
    for name, q in CASES:
        t = time.time()
        try:
            r = router.router.chat.completions.create(
                model="x",
                messages=[{"role": "system", "content": "你是肥鱼机器人，回答简洁准确。"},
                          {"role": "user", "content": q}],
                max_tokens=1200,
            )
            el = time.time() - t
            total += el
            out = (r.choices[0].message.content or "").strip().replace("\n", " ")
            print(f"[{name}] {el:5.1f}s  {out[:110]}")
        except Exception as e:
            el = time.time() - t
            total += el
            print(f"[{name}] {el:5.1f}s  FAIL {type(e).__name__}: {str(e)[:120]}")
    # 连贯性：两轮同上下文
    t = time.time()
    try:
        msgs = [{"role": "system", "content": "你是肥鱼机器人，回答简洁准确。"},
                {"role": "user", "content": FOLLOW_UP[1]}]
        r1 = router.router.chat.completions.create(model="x", messages=msgs, max_tokens=600)
        msgs.append({"role": "assistant", "content": r1.choices[0].message.content or ""})
        msgs.append({"role": "user", "content": FOLLOW_UP[2]})
        r2 = router.router.chat.completions.create(model="x", messages=msgs, max_tokens=600)
        el = time.time() - t
        total += el
        out = (r2.choices[0].message.content or "").strip().replace("\n", " ")
        print(f"[{FOLLOW_UP[0]}] {el:5.1f}s  {out[:110]}")
    except Exception as e:
        el = time.time() - t
        total += el
        print(f"[{FOLLOW_UP[0]}] {el:5.1f}s  FAIL {type(e).__name__}: {str(e)[:120]}")
    print(f"-- 合计 {total:.1f}s")


if __name__ == "__main__":
    ids = sys.argv[1:] or ["kimi", "kilo"]
    for pid in ids:
        run_round(pid)
