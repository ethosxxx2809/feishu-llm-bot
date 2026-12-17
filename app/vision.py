# -*- coding: utf-8 -*-
"""图片理解：飞书图片消息 -> 下载原图 -> 视觉模型 -> 文本回复。

设计原则：
- 只在扩展层加，不动 bot.py；失败就把消息交回原逻辑（原逻辑会回"仅支持文字"）。
- 不写入对话历史：历史里没有图片，写进去会让后续纯文本对话串味。
- 视觉模型优先 Kimi（实测 kimi-k3.1-pro 能看图，138 token 级别），GINKA 作备用。

单独开关：config.json -> features.vision（默认 true）。
"""

import base64
import json
import logging
import queue
import threading
import time

from . import config

log = logging.getLogger("feiyu.vision")

MAX_BYTES = 8 * 1024 * 1024  # 飞书图片上限 10MB，留点余量

DEFAULT_PROMPT = (
    "先给一两句结论：这张图是什么、有没有文字。"
    "图里有文字就按原样念出来（OCR，保留换行和题号）并回答它问的问题；"
    "只是普通照片就再说两三个关键点（主体、场景、值得注意的细节），不要长篇描述。"
)

if False:  # 让静态检查知道这个模块会用到 bot，实际在函数里才 import，避免循环依赖
    import bot  # noqa: F401


def _mime(raw: bytes) -> str:
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _image_key(content: str) -> str:
    try:
        data = json.loads(content or "{}")
    except Exception:
        return ""
    return str((data or {}).get("image_key") or "")


def _download(message_id: str, image_key: str):
    """按 message_id + image_key 下载图片二进制。"""
    import bot
    from lark_oapi.api.im.v1 import GetMessageResourceRequest

    req = (
        GetMessageResourceRequest.builder()
        .message_id(message_id)
        .file_key(image_key)
        .type("image")
        .build()
    )
    resp = bot.feishu_client.im.v1.message_resource.get(req)
    if not resp.success():
        log.warning("图片下载失败 code=%s msg=%s", resp.code, resp.msg)
        return None
    f = getattr(resp, "file", None)
    if not f:
        return None
    try:
        return f.read()
    finally:
        try:
            f.close()
        except Exception:
            pass


def _candidates():
    """能看图的档案：只认 config 里显式写了 vision: true 的。

    Kimi 实测能看图，但它是思考型模型：max_tokens 给小了，思考会把预算吃光、
    正文返回空（看起来就像"不支持图片"）。所以这里保证给够输出额度。
    """
    order = {"kimi": 0, "ginka": 1}
    ps = [p for p in config.profiles() if p.get("vision") and p.get("api_keys")]
    return sorted(ps, key=lambda p: order.get(p.get("id"), 9))


def _ask_one(profile: dict, raw: bytes, prompt: str, boost: int = 1, trust_env: bool = False) -> str:
    import requests

    b64 = base64.b64encode(raw).decode()
    url = str(profile.get("base_url") or "").rstrip("/") + "/chat/completions"
    body = {
        "model": profile.get("model"),
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{_mime(raw)};base64,{b64}"},
                    },
                ],
            }
        ],
        "max_tokens": min(max(int(profile.get("vision_max_tokens") or 16000), 1200) * boost, 16000),
    }
    # kimi-k3 只接受 temperature=1，写别的直接 400；按档案来，没配就不传
    if "temperature" in profile:
        body["temperature"] = float(profile["temperature"])
    last = None
    # 云主机上有 HTTP(S)_PROXY，代理会偶发 RemoteDisconnected；
    # 实测 api.moonshot.cn 直连也能通，所以先直连两次，再退回代理一次。
    for key in profile["api_keys"]:
        s = requests.Session()
        s.trust_env = trust_env
        try:
            r = s.post(url, headers={"Authorization": "Bearer " + key}, json=body, timeout=float(profile.get("vision_timeout") or 28))
            if r.status_code == 200:
                j = r.json()
                return ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            last = f"HTTP {r.status_code}: {r.text[:160]}"
            if r.status_code in (400, 401, 403, 404):
                break  # 参数或鉴权问题，重试没意义
        except Exception as exc:
            last = repr(exc)[:160]
            log.warning("视觉调用失败（%s, trust_env=%s）: %s", profile.get("id"), trust_env, last)
        finally:
            s.close()
    raise RuntimeError(last or "视觉模型无可用密钥")


def _race(cands, raw: bytes, prompt: str, trust: bool, boost: int):
    """让所有视觉候选同时开跑，谁先给出非空答案用谁。

    以前是排队问：kimi 慢就干等 15 秒才轮到 ginka。看图这种"一次只要一个答案"的活，
    竞速最划算——多打两个请求的钱，换掉一半以上的等待时间。
    """
    box: "queue.Queue" = queue.Queue()
    started = 0
    for p in cands:
        pid = str(p.get("id"))

        def work(prof=p, name=pid):
            try:
                ans = _ask_one(prof, raw, prompt, boost=boost, trust_env=trust)
            except Exception as exc:
                box.put((name, None, f"{name}: {exc}"))
                return
            box.put((name, ans or None, None if ans else f"{name} 返回空内容"))

        threading.Thread(target=work, daemon=True).start()
        started += 1

    errs = []
    deadline = time.time() + 60
    left = started
    while left > 0:
        remain = deadline - time.time()
        if remain <= 0:
            break
        try:
            pid, ans, err = box.get(timeout=remain)
        except queue.Empty:
            break
        left -= 1
        if ans:
            log.info("图片识别成功，用 %s（竞速，trust_env=%s）", pid, trust)
            return ans, pid
        errs.append(err or pid)

    if errs:
        log.warning("视觉候选全部失败（trust_env=%s）: %s", trust, "; ".join(errs)[:300])
    return None


def _ask(raw: bytes, prompt: str):
    """两轮竞速：先直连，再走代理并加大预算兜底。"""
    cands = _candidates()[:3]
    if not cands:
        raise RuntimeError("没有配置能看图的模型（档案里需要 vision: true）")
    for trust, boost in ((False, 1), (True, 2)):
        got = _race(cands, raw, prompt, trust=trust, boost=boost)
        if got:
            return got
    raise RuntimeError("视觉模型这会儿都没答上来，稍等再发一次图")


def _post_parts(content: str):
    """从富文本 post 里取出图片 key 和文字（用户常常是图+一句话一起发）。"""
    try:
        data = json.loads(content or "{}")
    except Exception:
        return [], ""
    keys, texts = [], []
    for para in (data or {}).get("content") or []:
        if not isinstance(para, list):
            continue
        for item in para:
            if not isinstance(item, dict):
                continue
            if item.get("tag") in ("img", "image") and item.get("image_key"):
                keys.append(item["image_key"])
            elif item.get("tag") == "text":
                texts.append(str(item.get("text") or ""))
    return keys, "".join(texts).strip()


def try_handle(data) -> bool:
    """是图片消息就自己处理并返回 True；不是则返回 False，交回原逻辑。"""
    if not config.features().get("vision", True):
        return False

    event = getattr(data, "event", None)
    message = getattr(event, "message", None)
    sender = getattr(event, "sender", None)
    if message is None:
        return False

    try:
        if getattr(sender, "sender_type", "") == "app":
            return True  # 别的机器人发的图片，直接忽略，也不交回原逻辑
    except Exception:
        pass

    mt = getattr(message, "message_type", "")
    if mt not in ("image", "post"):
        return False

    import bot

    message_id = getattr(message, "message_id", "")
    content = getattr(message, "content", "")
    if mt == "image":
        key = _image_key(content)
        prompt = DEFAULT_PROMPT
    else:
        keys, text = _post_parts(content)
        if not keys:
            return False  # 纯文字富文本，交回原逻辑
        key = keys[0]
        prompt = text or DEFAULT_PROMPT

    if not key:
        bot.reply_text(message_id, "这张图片我读不到，麻烦重发一次。")
        return True

    raw = _download(message_id, key)
    if not raw:
        bot.reply_text(message_id, "图片下载失败，可以重发一次，或者把内容打成文字发我。")
        return True
    if len(raw) > MAX_BYTES:
        bot.reply_text(message_id, f"图片有点大（{len(raw)//1024}KB），麻烦压缩一下再发。")
        return True

    cands = _candidates()
    if not cands:
        bot.reply_text(
            message_id,
            "现在没有能看图的模型（DeepSeek 这类纯文本模型看不了图，硬发给它只会"
            "拿旧对话瞎编，所以我不答）。要我看图，得在档案里配一个支持视觉的模型。",
        )
        _note_image(message, prompt, "[这张图没处理：没有可用的视觉模型]", bot)
        return True

    log.info("收到图片 msg=%s size=%dB 候选=%s", message_id, len(raw), [p.get("id") for p in cands])
    try:
        answer, used = _ask(raw, prompt)
    except Exception as exc:
        log.error("图片识别失败: %s", exc)
        bot.reply_text(
            message_id,
            "⚠️ 这张图没认出来。图片不会交给 DeepSeek（它看不了图），"
            "我也不会拿旧对话糊弄你。再发一次试试，或者直接把文字打给我。",
        )
        _note_image(message, prompt, "[图片识别失败，没读出内容]", bot)
        return True

    log.info("图片识别完成，用 %s，%d 字", used, len(answer))
    bot.reply_text(message_id, answer[:4000])
    _note_image(message, prompt, answer[:1500], bot)
    return True


def _note_image(message, prompt: str, answer: str, bot) -> None:
    """把"发过一张图 + 识别结果"写回对话历史。

    不写的话，用户接着问"第二段怎么读"时，模型根本不知道刚才那张图，
    只能拿更早的对话凑，看起来就是前言不搭后语。
    """
    try:
        chat_id = getattr(message, "chat_id", "") or ""
        note = "[用户发了一张图片]" if prompt == DEFAULT_PROMPT else f"[用户发了一张图片，并问：{prompt[:100]}]"
        with bot.HISTORY_LOCK:
            h = bot.HISTORY.setdefault(chat_id, [])
            h.append({"role": "user", "content": note})
            h.append({"role": "assistant", "content": answer[:1500]})
            del h[: max(0, len(h) - 40)]
    except Exception as exc:
        log.warning("图片问答写入历史失败（不影响识别）: %s", exc)

def _ask_two(raw_a: bytes, raw_b: bytes, prompt: str) -> str:
    """两张图一起问（左=参考，右=生成）。用来给生成结果当裁判。"""
    import requests

    def _part(raw):
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{_mime(raw)};base64,{base64.b64encode(raw).decode()}"},
        }

    last = None
    for prof in _candidates():
        body = {
            "model": prof.get("model"),
            "messages": [{
                "role": "user",
                "content": [{"type": "text", "text": prompt}, _part(raw_a), _part(raw_b)],
            }],
            "max_tokens": 600,
        }
        if "temperature" in prof:
            body["temperature"] = float(prof["temperature"])
        for key in prof["api_keys"]:
            s = requests.Session()
            s.trust_env = False
            try:
                r = s.post(str(prof.get("base_url") or "").rstrip("/") + "/chat/completions",
                           headers={"Authorization": "Bearer " + key}, json=body, timeout=40)
                if r.status_code == 200:
                    return ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                last = f"HTTP {r.status_code}: {r.text[:120]}"
            except Exception as exc:
                last = repr(exc)[:120]
            finally:
                s.close()
    raise RuntimeError(last or "两图对比无可用模型")
