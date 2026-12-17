# -*- coding: utf-8 -*-
"""ffmpeg 小工具箱：转 GIF、压缩、拼图、抽封面。全部本地跑，不花钱。"""
import os
import subprocess
import tempfile

import requests

_TMP = os.path.join(tempfile.gettempdir(), "feiyu_media")
os.makedirs(_TMP, exist_ok=True)


def _ff(args, timeout=240):
    p = subprocess.run(["ffmpeg", "-y", "-loglevel", "error"] + args, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "ffmpeg 失败").strip()[:300])


def grab(src: str) -> str:
    """本地路径直接用；http 地址先下到临时目录。"""
    if not src.startswith("http"):
        if not os.path.exists(src):
            raise FileNotFoundError(src)
        return src
    dst = os.path.join(_TMP, "src_" + str(abs(hash(src)))[:10] + ".bin")
    r = requests.get(src, timeout=120, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    with open(dst, "wb") as f:
        f.write(r.content)
    return dst


def to_gif(src: str, fps: int = 12, width: int = 480) -> str:
    s = grab(src)
    out = os.path.join(_TMP, "out_" + str(abs(hash(src + str(fps))))[:10] + ".gif")
    _ff(["-i", s, "-vf", f"fps={fps},scale={width}:-1:flags=lanczos", "-loop", "0", out])
    return out


def compress(src: str, crf: int = 28) -> str:
    s = grab(src)
    out = os.path.join(_TMP, "out_" + str(abs(hash(src)))[:10] + "_c.mp4")
    _ff(["-i", s, "-vcodec", "libx264", "-crf", str(crf), "-preset", "veryfast", "-acodec", "aac", "-b:a", "96k",
         "-movflags", "+faststart", out])
    return out


def cover(src: str, at: str = "00:00:01") -> str:
    s = grab(src)
    out = os.path.join(_TMP, "out_" + str(abs(hash(src)))[:10] + "_cover.jpg")
    _ff(["-ss", at, "-i", s, "-frames:v", "1", "-q:v", "2", out])
    return out


def grid(srcs, cols: int = 2) -> str:
    """把多张图拼成一张九宫格/四宫格，缺的格子留白。"""
    paths = [grab(s) for s in srcs[:4]]
    if len(paths) < 2:
        raise ValueError("至少要两张图")
    w = 768
    args, pads = [], []
    for i, p in enumerate(paths):
        args += ["-i", p]
        pads.append(f"[{i}:v]scale={w}:{w}:force_original_aspect_ratio=decrease,"
                    f"pad={w}:{w}:(ow-iw)/2:(oh-ih)/2:color=white[v{i}]")
    while len(pads) < 4:
        i = len(pads)
        pads.append(f"color=white:s={w}x{w}[v{i}]")
    layout = "|".join(f"{(i % 2) * w}_{(i // 2) * w}" for i in range(4))
    fil = ";".join(pads) + f";[v0][v1][v2][v3]xstack=inputs=4:layout={layout}[out]"
    out = os.path.join(_TMP, "out_grid_" + str(abs(hash(tuple(srcs))))[:10] + ".jpg")
    _ff([*args, "-filter_complex", fil, "-map", "[out]", "-frames:v", "1", out])
    return out
