"""图表：模型输出 ```chart JSON``` 代码块 → 本地画 PNG → 飞书回复图片。

只依赖 matplotlib + 飞书应用凭证，不需要 lark-cli 或浏览器。
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading

log = logging.getLogger("feiyu.charts")

_BLOCK = re.compile(r"```chart\s*([\s\S]*?)```", re.I)
_DRAFT = re.compile(r"```chart[\s\S]*?(`{0,3})$", re.I)

_PALETTE = ["#3370FF", "#14C0A5", "#FF8A00", "#F54A45", "#8F5CF5", "#00B4D8"]
_RENDER_LOCK = threading.Lock()  # pyplot 有全局状态，多线程同时画会串图


def strip_partial(text: str) -> str:
    """流式显示用：图表代码块一律藏掉，只留一句占位，别让用户看到裸 JSON。"""
    s = _BLOCK.sub("\n（📊 图表已生成，答完一起发）\n", str(text or ""))
    m = _DRAFT.search(s)
    if m:
        s = s[: m.start()] + "\n（📊 图表生成中…）"
    return s


def extract(text: str):
    """切出图表块，返回（去掉图表块的正文, 图表 spec 列表）。"""
    charts = []

    def _take(m):
        try:
            spec = _loads_loose(m.group(1))
            if spec is None:
                raise ValueError("JSON 解析失败")
            labels = [str(x) for x in (spec.get("labels") or [])][:20]
            values = [float(x) for x in (spec.get("values") or [])][:20]
            if labels and len(labels) == len(values):
                spec["labels"], spec["values"] = labels, values
                charts.append(spec)
                return ""
        except Exception as exc:
            log.warning("图表数据解析失败: %s", exc)
            return "（📊 图表数据没解析出来，这次没画成）\n"
        return ""

    clean = _BLOCK.sub(_take, str(text or ""))
    return clean.strip(), charts


def _loads_loose(raw: str):
    """图表 JSON 容错：中文引号、尾逗号、单引号。"""
    try:
        return json.loads(raw)
    except Exception:
        pass
    s = str(raw).strip()
    s = s.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    s = re.sub(r",\s*}", "}", s)
    s = re.sub(r",\s*\]", "]", s)
    s = re.sub(r"'([^'\n]{1,40})'", r'"\1"', s)
    try:
        return json.loads(s)
    except Exception:
        return None


def _pick_font():
    from matplotlib import font_manager

    for name in (
        "Noto Sans CJK SC",
        "Noto Sans CJK JP",
        "Noto Sans CJK TC",
        "WenQuanYi Zen Hei",
        "AR PL UMing CN",
    ):
        try:
            font_manager.findfont(name, fallback_to_default=False)
            return name
        except Exception:
            continue
    return None


def render(spec: dict, path: str) -> str:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import rcParams

    font = _pick_font()
    if font:
        rcParams["font.family"] = font
    rcParams["axes.unicode_minus"] = False

    title = str(spec.get("title") or "")[:40]
    unit = str(spec.get("unit") or "")
    labels = spec["labels"]
    values = spec["values"]
    kind = str(spec.get("type") or "bar").lower()

    fig, ax = plt.subplots(figsize=(8, 4.6), dpi=150)
    fig.patch.set_facecolor("#FFFFFF")
    fig.subplots_adjust(left=0.09, right=0.97, top=0.86, bottom=0.20)

    if kind == "pie":
        colors = [_PALETTE[i % len(_PALETTE)] for i in range(len(values))]
        ax.pie(
            values,
            labels=labels,
            autopct="%1.1f%%",
            colors=colors,
            startangle=90,
            counterclock=False,
            wedgeprops={"linewidth": 1.2, "edgecolor": "#FFFFFF"},
            textprops={"fontsize": 10},
        )
        ax.axis("equal")
        if title:
            ax.set_title(title, fontsize=14, fontweight="bold", color="#1F2329", pad=16)
    else:
        xs = list(range(len(labels)))
        if kind == "line":
            ax.plot(
                xs,
                values,
                color=_PALETTE[0],
                linewidth=2.4,
                marker="o",
                markersize=5,
                markerfacecolor="#FFFFFF",
                markeredgewidth=2,
            )
            ax.fill_between(xs, values, min(values) - (max(values) - min(values) or 1) * 0.15,
                            color=_PALETTE[0], alpha=0.07)
            for x, v in zip(xs, values):
                ax.annotate(f"{v:g}{unit}", (x, v), textcoords="offset points",
                            xytext=(0, 9), ha="center", fontsize=9, color="#1F2329")
        else:
            colors = [_PALETTE[0]] * len(values)
            if max(values) - min(values) > 0:
                top = max(values)
                colors = [_PALETTE[0] if v == top else "#7EA3FF" for v in values]
            bars = ax.bar(xs, values, width=0.58, color=colors, edgecolor="none")
            for b, v in zip(bars, values):
                ax.annotate(f"{v:g}{unit}", (b.get_x() + b.get_width() / 2, v),
                            textcoords="offset points", xytext=(0, 4),
                            ha="center", fontsize=9, color="#1F2329")
        ax.set_xticks(xs)
        ax.set_xticklabels(labels, fontsize=10, color="#646A73", rotation=0 if max(map(len, labels)) <= 6 else 25,
                           ha="center" if max(map(len, labels)) <= 6 else "right")
        ax.grid(axis="y", color="#EFF0F1", linewidth=1)
        ax.set_axisbelow(True)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color("#DEE0E3")
        ax.tick_params(axis="y", colors="#8F959E", labelsize=9, length=0)
        ax.tick_params(axis="x", length=0)
        if title:
            ax.set_title(title, fontsize=14, fontweight="bold", color="#1F2329", loc="left", pad=16)

    fig.savefig(path, facecolor="#FFFFFF")
    plt.close(fig)
    return path


def _upload(path: str):
    import bot
    from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody

    # 注意：multipart 是在 create() 里才组装的，文件句柄必须活到那一刻，
    # 用 with 包住 create 之前的构建会拿到已关闭的文件（ValueError: I/O operation on closed file）。
    f = open(path, "rb")
    try:
        body = CreateImageRequestBody.builder().image_type("message").image(f).build()
        req = CreateImageRequest.builder().request_body(body).build()
        resp = bot.feishu_client.im.v1.image.create(req)
    finally:
        f.close()
    if not resp.success():
        log.warning("图片上传失败 code=%s msg=%s", resp.code, resp.msg)
        return None
    return resp.data.image_key


def _reply_image(message_id: str, image_key: str) -> bool:
    import bot
    from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

    body = (
        ReplyMessageRequestBody.builder()
        .msg_type("image")
        .content(json.dumps({"image_key": image_key}))
        .build()
    )
    req = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
    resp = bot.feishu_client.im.v1.message.reply(req)
    if not resp.success():
        log.warning("图片回复失败 code=%s msg=%s", resp.code, resp.msg)
        return False
    return True


def send_all(message_id: str, specs) -> int:
    """逐张画图并回复，失败只记日志，返回成功张数。"""
    ok = 0
    for spec in list(specs)[:3]:
        path = None
        try:
            fd, path = tempfile.mkstemp(suffix=".png", prefix="feiyu_chart_")
            os.close(fd)
            with _RENDER_LOCK:
                render(spec, path)
            key = _upload(path)
            if key and _reply_image(message_id, key):
                ok += 1
                log.info("图表已发送 type=%s items=%d", spec.get("type"), len(spec.get("values") or []))
        except Exception as exc:
            log.warning("图表发送失败: %s", exc)
        finally:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
    return ok
