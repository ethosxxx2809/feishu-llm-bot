# -*- coding: utf-8 -*-
"""机器人悬浮菜单事件：把二级菜单的点击接成下一步提示/模式。"""
import json
import logging
import threading
import time

log = logging.getLogger("feiyu.menu")

# open_id -> (mode, expire_ts)。只存内存：菜单点完 10 分钟内有效，重启就清。
_PENDING = {}
_RES_PENDING = {}
_TTL = 600
# 飞书事件可能重试推送：按 header.event_id 去重，避免同一次菜单点击回两遍
_SEEN_EVENTS = {}
_SEEN_LOCK = threading.Lock()


def _is_duplicate_event(event_id: str) -> bool:
    if not event_id:
        return False
    with _SEEN_LOCK:
        if event_id in _SEEN_EVENTS:
            return True
        _SEEN_EVENTS[event_id] = True
        if len(_SEEN_EVENTS) > 200:
            for old in list(_SEEN_EVENTS)[:100]:
                _SEEN_EVENTS.pop(old, None)
    return False


def _clear_pending(open_id: str) -> None:
    if open_id:
        _PENDING.pop(open_id, None)
        _RES_PENDING.pop(open_id, None)


def set_pending(open_id: str, mode: str) -> None:
    if open_id:
        # 后点的菜单覆盖前一个，避免「高相似」和「搜索资源」两个待用状态打架
        _RES_PENDING.pop(open_id, None)
        _PENDING[open_id] = (mode, time.time() + _TTL)


def pop_pending(open_id: str) -> str:
    item = _PENDING.pop(open_id or "", None)
    if not item:
        return ""
    mode, exp = item
    return mode if time.time() <= exp else ""


def peek_pending(open_id: str) -> str:
    """只看不取：让资源闸门知道用户刚点了出图菜单，别把裸片名抢去搜资源。"""
    item = _PENDING.get(open_id or "")
    if not item:
        return ""
    mode, exp = item
    if time.time() > exp:
        _PENDING.pop(open_id or "", None)
        return ""
    return mode


def set_res_pending(open_id: str) -> None:
    if open_id:
        # 后点的资源菜单覆盖「高相似」待用，防止下一条先被出图吃掉
        _PENDING.pop(open_id, None)
        _RES_PENDING[open_id] = time.time() + _TTL


def pop_res_pending(open_id: str) -> bool:
    exp = _RES_PENDING.pop(open_id or "", 0)
    return bool(exp and time.time() <= exp)


def _send_text(open_id: str, text: str) -> bool:
    if not open_id:
        return False
    try:
        import bot
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        body = (
            CreateMessageRequestBody.builder()
            .receive_id(open_id)
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        req = CreateMessageRequest.builder().receive_id_type("open_id").request_body(body).build()
        resp = bot.feishu_client.im.v1.message.create(req)
        if not resp.success():
            log.warning("菜单回复失败 code=%s msg=%s", resp.code, resp.msg)
        return bool(resp.success())
    except Exception as exc:
        log.warning("菜单回复异常: %s", exc)
        return False


_HELP = (
    "直接说要干嘛就行：\n"
    "• 画图：画一张…\n"
    "• 找片/找软件：找 沙丘 / 找 Photoshop\n"
    "• 办公：做一份…PPT / 表格\n"
    "• 看状态/换模式：发「状态」或「切快速」\n"
    "不用记指令，菜单只是快捷入口。"
)

_UNKNOWN_HINT = (
    "这个菜单入口还没接上。直接告诉我要干嘛就行，比如：\n"
    "画一张… / 找 沙丘 / 做一份…PPT"
)


def handle(data) -> None:
    """application.bot.menu_v6：按 event_key 回简短提示，高相似/资源会置一次待用模式。"""
    try:
        header = getattr(data, "header", None)
        eid = str(getattr(header, "event_id", "") or "")
        if _is_duplicate_event(eid):
            log.info("菜单事件重复投递，已忽略 event_id=%s", eid[:20])
            return
        ev = getattr(data, "event", None)
        raw_key = str(getattr(ev, "event_key", "") or "").strip()
        key = raw_key.lower()
        op = getattr(ev, "operator", None)
        oid = getattr(getattr(op, "operator_id", None), "open_id", "") or ""
        log.info("菜单点击 key=%s open_id=%s", raw_key[:60], oid[:12])
        if key in ("res_search", "search_resource", "resource_search", "res", "resource", "find", "search", "找资源", "搜索资源"):
            _clear_pending(oid)
            set_res_pending(oid)
            _send_text(
                oid,
                "🔍 下一条直接发片名或软件名就行，比如：\n"
                "沙丘 / Photoshop\n"
                "只查这一条，不切聊天模式。",
            )
        elif key in ("img_highsim", "highsim", "img_high", "high_similarity", "高相似", "高相似出图"):
            _clear_pending(oid)
            set_pending(oid, "high")
            _send_text(oid, "🖼 高相似模式已开，下一条直接写描述就行（带不带「画一张」都行）：\n八重神子站在海边\n会尽量按官方立绘来。")
        elif key in ("img_default", "default", "img_draw", "draw", "默认出图", "画图"):
            _clear_pending(oid)
            set_pending(oid, "draw")
            _send_text(oid, "🎨 默认出图：下一条直接写描述就行，比如：\n八重神子穿白色泳装站在海边\n我会先问你要不要用免费。")
        elif key in ("img_edit", "edit", "img_edit_or_change", "改图", "换装", "改图换装"):
            _clear_pending(oid)
            _send_text(oid, "🖌 改图/换装：把图片发我，再附一句怎么改：\n换成白色泳装 / 换背景")
        elif key in ("img_style", "style", "画风"):
            _clear_pending(oid)
            _send_text(oid, "🎨 画风：发「/画风 厚涂」这类口令。\n可选：厚涂、赛璐璐、水彩、水墨、像素、写实、二次元。")
        elif key in ("help", "menu_help", "img_help", "使用帮助", "帮助"):
            _send_text(oid, _HELP)
        else:
            # 未识别的菜单项不再兜底吐 253 字大段帮助，也不清掉用户刚选的待用模式
            log.warning("菜单事件未识别 key=%s", raw_key[:60])
            _send_text(oid, _UNKNOWN_HINT)
    except Exception as exc:
        log.warning("菜单事件处理失败: %s", exc)
