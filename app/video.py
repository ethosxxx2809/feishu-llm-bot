# -*- coding: utf-8 -*-
"""图生视频：飞书图片 → 智谱 CogVideoX-Flash（免费）→ 回一段 mp4。

用法：先在群里发一张图，再发一句「把这张图做成视频：海浪翻滚」；也可以直接
「/video 让画面里的旗子飘起来」。

实现要点：
- 图片消息本身不带文字，所以这里记「这个会话最后一张图」的 message_id + image_key，
  等下一句文字来认领，真正要用时再下载，避免每条图片消息都多下一次。
- 智谱视频是异步任务：提交拿到 id，再轮询 /async-result/{id}，一般 1~4 分钟。
- 生成放在后台线程里跑，别把消息主线程堵住，否则同一时间别的消息全排队。
- 免费模型，一次出 6 秒左右、带平台水印；不出片不扣钱。
"""

import base64
import json
import logging
import os
import re
import tempfile
import threading
import time

from . import config, state

log = logging.getLogger("feiyu.video")

_DEFAULT_PROMPT = "镜头缓慢推进，画面自然流动，光影细腻"
_MAX_SECONDS = 300  # 轮询上限，超过就放弃（免费模型偶发排队）
_IMG_TTL = 30 * 60  # 记 30 分钟内的那张图
_SIZE_LIMIT = 5 * 1024 * 1024  # 智谱要求 image_url 不超过 5M
_MAX_SIDE = 1280  # 超过就先缩一版，省上传时间

_LAST = {}  # chat_id -> {"message_id":…, "image_key":…, "ts":…}
_PENDING = {}  # chat_id -> {"prompt":…, "ts":…} 先说了动作、图还没到
_PENDING_TTL = 10 * 60  # 这句话等图的有效期
_LOCK = threading.Lock()  # 保护 _BUSY 字典本身
_BUSY = {}  # chat_id -> True，按会话占位；一个会话出片不该卡住别的会话

_MOTION = (
    r"(?:动起来|动一动|动一下|跳舞|跳起舞来|跳起来|跳起舞|舞动起来|舞动|飞起来|飘起来|转起来|摇起来|"
    r"走起来|跑起来|眨眨眼|笑起来|挥挥?手|点点头|摇摇头|挥动|转身)"
)
_RE_T2V = re.compile(
    r"(?:文生视频|(?:生成|做|来|拍|整|弄)[^，。,.!?！？]{0,12}视频)"
    r"|(?:(?:生成|做|来)(?:一段|一个)?\s*(?:小|短)?片)"
)
_RE_VIDEO = re.compile(
    r"(?:图?生视频|视频化|做成动图|变成视频)"
    r"|(?:(?:让|把|给)[^，。,.!?！？]{0,12}" + _MOTION + r")"
    r"|(?:" + _MOTION + r"(?:来|吧|呢|看看|试试))"
)
_RE_DEIXIS = re.compile(r"(这张|这幅|这个图|这幅图|这张图|刚才那|刚才的|上面那|它|这只|这个画面)")
# 疑问句不是指令：「你可以吗？」「能生成视频吗？」是在问能力，不是让我出片。
# 只检查冒号前的指令段，避免把画面描述里的问号（"一个女孩在问：我可以吗？"）误杀。
_RE_ASK = re.compile(r"(可以吗|可不可以|行不行|行吗|能吗|能不能|会不会|会吗|支持吗|是否|什么样|怎么|如何|为什么|啥|什么)")
_RE_CMD = re.compile(r"^/(?:video|视频|t2v)\s*([\s\S]*)$")
# 快档：/视频 快 画面描述；不写描述就是用法提示
_FAST_CMD = re.compile(r"^/?(?:视频|video|生成视频)\s*(?:快|快速|快点|flash)(?:[：:，,\s]+([\s\S]+))?$", re.I)


def _cfg() -> dict:
    try:
        return dict((config.load() or {}).get("video") or {})
    except Exception:
        return {}


def _zhipu_cfg() -> dict:
    try:
        return dict(((config.load() or {}).get("image") or {}).get("zhipu") or {})
    except Exception:
        return {}


def _enabled() -> bool:
    return _cfg().get("enabled", True) is not False


def _key() -> str:
    return str(_zhipu_cfg().get("api_key") or "")


def _base() -> str:
    return str(_zhipu_cfg().get("base") or "https://open.bigmodel.cn/api/paas/v4").rstrip("/")


def _send_tip(chat_id: str, text: str):
    """发一条占位卡片，返回它的 message_id。

    必须是卡片：飞书只有 interactive 消息能被 patch 改写，普通文本改不了
    （改文本会报 230001 This message is NOT a card），那就只能另发一条，界面就刷屏了。
    """
    import bot
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    from app import progress

    payload = progress._card(text, "肥鱼 · 视频")
    body = (
        CreateMessageRequestBody.builder()
        .receive_id(chat_id)
        .msg_type("interactive")
        .content(json.dumps(payload, ensure_ascii=False))
        .build()
    )
    req = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    resp = bot.feishu_client.im.v1.message.create(req)
    if not resp.success():
        log.warning("占位卡发送失败 code=%s msg=%s", resp.code, resp.msg)
        return None
    return getattr(resp.data, "message_id", None)


def _patch_tip(message_id: str, text: str) -> bool:
    """把占位卡原地改成结果（耗时/大小/失败原因），不再多发一条。"""
    if not message_id:
        return False
    import bot
    from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

    from app import progress

    payload = progress._card(text, "肥鱼 · 视频")
    body = (
        PatchMessageRequestBody.builder()
        .content(json.dumps(payload, ensure_ascii=False))
        .build()
    )
    req = PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
    resp = bot.feishu_client.im.v1.message.patch(req)
    if not resp.success():
        log.warning("占位卡更新失败 code=%s msg=%s", resp.code, resp.msg)
        return False
    return True


def remember(data) -> bool:
    """图片/图文消息入口。

    - 一条消息里既有图又有字（富文本），字是「让它跳起来」就直接出片，不用来回两条；
    - 只发图的，记下「这个会话最后一张图」，等后续文字来认领；
    - 如果前面刚说过动作但图还没到，图一到就直接开工（返回 True，跳过图片理解）。
    """
    if not _enabled():
        return False
    msg = getattr(getattr(data, "event", None), "message", None)
    if msg is None:
        return False
    mt = getattr(msg, "message_type", "")
    text = ""
    if mt == "image":
        try:
            info = json.loads(getattr(msg, "content", "") or "{}")
        except Exception:
            return False
        image_key = str((info or {}).get("image_key") or "")
    elif mt == "post":
        from app import vision

        keys, text = vision._post_parts(getattr(msg, "content", "") or "")
        image_key = keys[0] if keys else ""
    else:
        return False
    if not image_key:
        return False
    chat_id = getattr(msg, "chat_id", "") or ""
    mid = getattr(msg, "message_id", "") or ""
    ref = {"message_id": mid, "image_key": image_key}
    _LAST[chat_id] = dict(ref, ts=time.time())

    # ① 图 + 字一条搞定的情况（不管说成文生还是图生，有图就以这张图为首帧）
    res = parse(text) if text else None
    if res and res[1]:
        return _begin(mid, chat_id, ref, res[1])
    # ② 先说动作、图才到
    pend = _PENDING.pop(chat_id, None)
    if pend and time.time() - pend["ts"] <= _PENDING_TTL:
        return _begin(mid, chat_id, ref, pend["prompt"])
    return False


def _prompt_of(t: str) -> str:
    """从一句话里抠出「想要什么画面」。有冒号就取冒号后面，没有就摘掉指令词。"""
    for sep in ("：", ":"):
        if sep in t:
            tail = t.split(sep, 1)[1].strip()
            if len(tail) >= 2:
                return tail
    rest = _RE_T2V.sub("", t)
    rest = _RE_VIDEO.sub("", rest)
    rest = re.sub(
        r"(帮我|麻烦)?(把|让|给)?(这张图|这幅图|这个图|这张|这幅|这个画面|它|这只)?(做成|变成|变成个|生成|做个)?",
        "",
        rest,
    )
    return rest.strip(" ：:，,。.、")


_VID_FOLLOW_CUE = re.compile(
    r"(?:再来一(?:个|段|条)|再生成一(?:个|段|条)|再做一个|重新生成|重做|改成|换成|改为|换一(?:个|种)|"
    r"把[^，。,.!?]{1,24}(?:改成|换成|改为)|换个(?:场景|背景|时间|天气|风格)|调整一下)"
)
_VID_CLARIFY = re.compile(r"^(?:(?:我的意思是|我是说|我说的是|准确地说|准确说|更正一下)\s*[，,：:]?\s*)+")
_VID_FOLLOW_STOP = re.compile(r"(?:代码|程序|python|excel|表格|ppt|word|文档|音频|音乐|mp3|wav|资源|电影|搜索)", re.I)


def _followup_prompt(chat_id: str, raw: str):
    """上一次出过片后，接住「再来一个，改成日出」「把海浪换成湖面」等追问。"""
    try:
        st = state.creation_get(chat_id, kind="video")
    except Exception:
        st = None
    if not st or not st.get("prompt"):
        return None
    t = str(raw or "").strip()
    if not t or len(t) > 180 or _VID_FOLLOW_STOP.search(t):
        return None
    if re.match(r"^(?:怎么|如何|为什么|为啥|什么是)", t):
        return None
    clarify = bool(_VID_CLARIFY.match(t))
    if not clarify and not _VID_FOLLOW_CUE.search(t):
        return None
    old = str(st.get("prompt") or "").strip()
    s = _VID_CLARIFY.sub("", t).strip() if clarify else t
    s = re.sub(r"^(?:那|嗯|哦|哎)[，,、\s]*", "", s)
    s = re.sub(r"^(?:再来一(?:个|段|条)|再生成一(?:个|段|条)|再做一个|重新生成)(?:视频|片子)?[，,、：:\s]*", "", s)
    s = s.strip(" 。！!？?")
    if not s:
        return None
    if clarify and len(s) >= 3 and not re.search(r"(?:改成|换成|改为|把)", s):
        return s
    m = re.search(r"把(.{1,24}?)(?:改成|换成|改为|换为)(.+)", s)
    if m and m.group(1).strip() in old:
        return old.replace(m.group(1).strip(), m.group(2).strip(" 。"), 1)
    m2 = re.match(r"^(?:改成|换成|改为|换为)(.+)$", s)
    if m2:
        return f"{old}；调整为：{m2.group(1).strip(' 。')}"
    return f"{old}；按追加要求调整：{s}"


def parse(text: str):
    """返回 (mode, prompt)：mode = t2v（纯文字出片）/ i2v（拿图出片）/ auto（有图用图）。

    prompt 为空串表示「听出来是要视频，但没说想要什么画面」，由调用方去追问。
    """
    t = (text or "").strip()
    if not t:
        return None
    m = _RE_CMD.match(t)
    if m:
        return ("auto", m.group(1).strip())
    # 疑问句先挡掉：问「你可以吗」不等于让我出片，交回模型正常回答
    head = re.split(r"[：:]", t, maxsplit=1)[0]
    h = head.strip(" 　。！!~～，,、")
    if h.endswith(("吗", "么", "嘛")) or _RE_ASK.search(head) or "？" in head or "?" in head:
        return None
    wants = bool(_RE_T2V.search(t) or _RE_VIDEO.search(t))
    if not wants:
        return None
    # 「把它/这张图 做成视频」——带指代的一律按图生视频，等图来认领
    if _RE_DEIXIS.search(t) and re.search(r"[把让给]", t):
        return ("i2v", _prompt_of(t) or _DEFAULT_PROMPT)
    if _RE_T2V.search(t):
        return ("t2v", _prompt_of(t))
    return ("i2v", _prompt_of(t) or _DEFAULT_PROMPT)


def _shrink(raw: bytes) -> bytes:
    """智谱限 5M 且长边太大耗时，超过就缩一版成 JPEG。"""
    if len(raw) <= _SIZE_LIMIT // 2:
        try:
            from PIL import Image

            img = Image.open(__import__("io").BytesIO(raw))
            if max(img.size) <= _MAX_SIDE:
                return raw
        except Exception:
            return raw
    try:
        from PIL import Image
        import io

        img = Image.open(io.BytesIO(raw)).convert("RGB")
        img.thumbnail((_MAX_SIDE, _MAX_SIDE))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=88)
        return out.getvalue()
    except Exception:
        return raw


def _generate(raw, prompt: str, cfg: dict) -> str:
    """提交异步任务并轮询，返回视频下载地址。

    raw 为 None 就是文生视频（只给文字），给了图就是图生视频（以图为首帧）。
    """
    import requests

    key = _key()
    if not key:
        raise RuntimeError("没配智谱 api_key")
    model = str(cfg.get("model") or "cogvideox-flash")
    body = {"model": model, "prompt": prompt or _DEFAULT_PROMPT}
    if raw:
        body["image_url"] = base64.b64encode(_shrink(raw)).decode()
    size = str(cfg.get("size") or "").strip()
    if size and not raw:
        body["size"] = size
    hdr = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    r = requests.post(_base() + "/videos/generations", headers=hdr, json=body, timeout=90)
    if r.status_code != 200:
        raise RuntimeError(f"提交失败 HTTP {r.status_code}: {r.text[:160]}")
    j = r.json() or {}
    tid = j.get("id") or ""
    if not tid:
        raise RuntimeError(f"没有拿到任务 id: {str(j)[:160]}")
    log.info("视频任务已提交 id=%s model=%s 带图=%s", tid, model, bool(raw))

    deadline = time.time() + float(cfg.get("timeout") or _MAX_SECONDS)
    while time.time() < deadline:
        time.sleep(5)
        s = requests.get(_base() + "/async-result/" + tid, headers=hdr, timeout=60)
        if s.status_code != 200:
            continue
        sj = s.json() or {}
        st = sj.get("task_status")
        if st == "SUCCESS":
            for item in sj.get("video_result") or []:
                url = (item or {}).get("url") or ""
                if url:
                    return url
            raise RuntimeError("任务成功但没给视频地址")
        if st == "FAIL":
            raise RuntimeError("生成失败：" + str(sj)[:160])
    raise RuntimeError(f"等了 {int(float(cfg.get('timeout') or _MAX_SECONDS))} 秒还没出片")


def _upload(path: str):
    """上传 mp4 到飞书，拿 file_key。句柄要活到 create() 那一刻。"""
    import bot
    from lark_oapi.api.im.v1 import CreateFileRequest, CreateFileRequestBody

    f = open(path, "rb")
    try:
        body = (
            CreateFileRequestBody.builder()
            .file_type("mp4")
            .file_name("feiyu.mp4")
            .file(f)
            .build()
        )
        req = CreateFileRequest.builder().request_body(body).build()
        resp = bot.feishu_client.im.v1.file.create(req)
    finally:
        f.close()
    if not resp.success():
        log.warning("视频上传失败 code=%s msg=%s", resp.code, resp.msg)
        return None
    return getattr(resp.data, "file_key", None)


def _reply_media(message_id: str, file_key: str) -> bool:
    import bot
    from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

    body = (
        ReplyMessageRequestBody.builder()
        .msg_type("media")
        .content(json.dumps({"file_key": file_key}))
        .build()
    )
    req = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
    resp = bot.feishu_client.im.v1.message.reply(req)
    if not resp.success():
        log.warning("视频回复失败 code=%s msg=%s", resp.code, resp.msg)
        return False
    return True


def _run(message_id: str, chat_id: str, raw: bytes, prompt: str, cfg: dict, tip: str = "") -> None:
    """后台出片。tip 是那条"正在生成"的占位消息，结束时原地改成结果，不再多发一条。"""
    import bot
    import requests

    path = None
    t0 = time.time()
    try:
        url = _generate(raw, prompt, cfg)
        data = requests.get(url, timeout=180).content
        if not data:
            raise RuntimeError("视频下载为空")
        fd, path = tempfile.mkstemp(suffix=".mp4", prefix="feiyu_vid_")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(data)
        key = _upload(path)
        if not key:
            raise RuntimeError("上传飞书失败（文件接口报错）")
        if not _reply_media(message_id, key):
            raise RuntimeError("发送视频失败")
        used = round(time.time() - t0, 1)
        size = round(len(data) / 1024 / 1024, 1)
        ok = _patch_tip(tip, f"🎬 智谱 CogVideoX-Flash · 用时 {used}s · {size}MB")
        if not ok:
            bot.reply_text(message_id, f"🎬 用时 {used}s · {size}MB")
        log.info("视频已发送 %.1fs %d bytes 带图=%s", used, len(data), bool(raw))
        try:
            from . import convlog as _convlog

            _convlog.note_assistant(chat_id, "视频已发送")
        except Exception:
            pass
    except Exception as exc:
        log.warning("视频生成失败: %s", exc)
        msg = f"视频没生成出来（{round(time.time() - t0, 1)}s）：{exc}"
        if not _patch_tip(tip, msg):
            try:
                bot.reply_text(message_id, msg)
            except Exception:
                pass
        try:
            from . import convlog as _convlog

            _convlog.note_assistant(chat_id, "视频生成失败：" + str(exc)[:120])
        except Exception:
            pass
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
        with _LOCK:
            _BUSY.pop(chat_id, None)


def _begin(message_id: str, chat_id: str, ref, prompt: str, cfg: dict = None) -> bool:
    """占住名额、先发一条占位、（有图就）下载那张图，再起后台线程出片。

    ref 为 None 就是文生视频。输出只有两屏：占位那条（最后原地改成"用时/大小"）+ 视频本身。
    """
    import bot

    cfg = cfg or _cfg()
    with _LOCK:
        if _BUSY.get(chat_id):
            bot.reply_text(message_id, "上一个还在出片，这个等它完了再发。")
            return True
        _BUSY[chat_id] = True
    raw = None
    if ref:
        from app import vision

        raw = vision._download(ref["message_id"], ref["image_key"])
        if not raw:
            with _LOCK:
                _BUSY.pop(chat_id, None)
            bot.reply_text(message_id, "那张图没取到（可能过期了），重发一张再试。")
            return True
    _flash = "flash" in str(cfg.get("model") or "")
    _wait = "约 60~90 秒" if _flash else "约 1~4 分钟（最慢 8 分钟）"
    tip = _send_tip(chat_id, f"🎬 正在生成视频，{_wait}，出完直接发回这个对话…")
    try:
        state.remember_creation(chat_id, "video", prompt=prompt)
    except Exception:
        pass
    try:
        from . import convlog as _convlog

        _convlog.note_turn(chat_id, f"生成视频：{prompt}", "已开始生成视频，出完直接发本对话")
    except Exception:
        pass
    threading.Thread(target=_run, args=(message_id, chat_id, raw, prompt, cfg, tip), daemon=True).start()
    log.info("出片开始 chat=%s 带图=%s prompt=%s", chat_id, bool(raw), prompt[:40])
    return True


def try_handle(data, text_override=None) -> bool:
    """文字消息分流：文生视频 / 图生视频都从这里走，处理掉返回 True。

    text_override: 分流 Agent 归一化后的请求（只在原句没命中时用于重试）。
    """
    try:
        if not _enabled():
            return False
        msg = data.event.message
        if getattr(msg, "message_type", "") not in ("text", "post"):
            return False
        import bot

        text = bot.clean_text(msg.content, msg.chat_type, msg.message_type)
        if text_override is not None and str(text_override).strip():
            text = str(text_override).strip()
        # /视频 快：免费 CogVideoX-Flash，约 60~90 秒，带水印
        _mf = _FAST_CMD.match((text or "").strip())
        if _mf:
            chat_id = getattr(msg, "chat_id", "") or ""
            mid = getattr(msg, "message_id", "") or ""
            prompt0 = (_mf.group(1) or "").strip()
            last0 = _LAST.get(chat_id)
            has0 = bool(last0) and (time.time() - last0["ts"] <= _IMG_TTL)
            fcfg = dict(_cfg())
            fcfg["model"] = "cogvideox-flash"
            fcfg["timeout"] = 240
            if not prompt0 and not has0:
                bot.reply_text(
                    mid,
                    "快档用法：/视频 快 傍晚的海边，浪一层层推上岸\n"
                    "（免费 CogVideoX-Flash，约 60~90 秒，带水印）",
                )
                return True
            if has0 and not prompt0:
                return _begin(mid, chat_id, last0, _DEFAULT_PROMPT, cfg=fcfg)
            return _begin(mid, chat_id, None, prompt0, cfg=fcfg)
        chat_id = getattr(msg, "chat_id", "") or ""
        mid = getattr(msg, "message_id", "") or ""
        res = parse(text)
        if not res:
            fp = _followup_prompt(chat_id, text)
            if fp:
                log.info("视频追问续上下文：%s -> %s", (text or "")[:40], fp[:50])
                return _begin(mid, chat_id, None, fp)
            return False
        mode, prompt = res
        log.info("视频命中 text=%r mode=%s prompt=%r", (text or "")[:60], mode, (prompt or "")[:40])
        # 指令是「生成视频」但后面跟的是问句（"生成视频：你可以吗？"）：先确认，别白等 1 分钟
        if prompt and (_RE_ASK.search(prompt) or "？" in prompt or "?" in prompt):
            bot.reply_text(
                mid,
                "你这是想让我出片，还是在问能不能？\n要出片就把画面对我说清楚，比如：生成视频：傍晚的海边，浪一层层推上岸",
            )
            return True
        last = _LAST.get(chat_id)
        has_img = bool(last) and (time.time() - last["ts"] <= _IMG_TTL)

        # 没有画面描述、也没有图：先问清楚再动手，别拿空提示词去烧一次生成
        if not prompt and not has_img:
            bot.reply_text(
                mid,
                "想让我出什么？给我一句画面（比如：傍晚的海边，浪一层层推上岸），或者先发一张图让我动起来。",
            )
            return True
        if mode == "t2v" and not prompt:
            bot.reply_text(mid, "行，想要什么画面？跟我说一句，比如：\n生成视频：傍晚的海边，浪一层层推上岸")
            return True
        if mode == "t2v" and not (has_img and _RE_DEIXIS.search(text)):
            return _begin(mid, chat_id, None, prompt)
        if mode == "auto" and not has_img:
            return _begin(mid, chat_id, None, prompt)
        # auto 模式下用户说了新画面（没说"这张/上图"）：按文字生成，别拿上一张图凑数
        if has_img and mode == "auto" and not _RE_DEIXIS.search(text):
            return _begin(mid, chat_id, None, prompt)
        if has_img:
            return _begin(mid, chat_id, last, prompt)
        # 说的是「让这张动」但还没有图：记下来，等图一到就开工
        _PENDING[chat_id] = {"prompt": prompt, "ts": time.time()}
        bot.reply_text(mid, "行，发一张图给我，图到了我就让它动起来（10 分钟内有效）。")
        return True
    except Exception as exc:
        log.warning("视频分流异常（交回原流程）: %s", exc)
        return False
