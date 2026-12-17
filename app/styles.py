# -*- coding: utf-8 -*-
"""画风预设。

来源：按 lllyasviel/Fooocus（约 4.4 万星）的 sdxl_styles/{sai,fooocus,mre}.json
的分类清单自己改写成中文关键词——那套文件是英文 SDXL 用的，句式（"{prompt} . anime
style, key visual"）直接搬到 Qwen-Image 上不灵，所以只借「有哪些画风」和每种画风
该抓的特征，句子重写。

用法：
    styles.label_of("厚涂")   -> "厚涂"        （容错：大小写、别名）
    styles.prompt_of("厚涂")  -> 中文关键词串
    styles.list_text()        -> 给用户看的清单
"""

# 名字 -> (中文关键词, 别名)
STYLES = {
    "动漫": ("日系动漫画风，赛璐璐上色，干净的线稿，鲜明配色，主视觉插画质感", ("动画", "二次元", "anime")),
    "厚涂": ("厚涂数字绘画，明显笔触，强光影体积感，电影级细节", ("厚涂风", "digital", "digital art")),
    "赛博朋克": ("赛博朋克风格，霓虹灯高对比，冷蓝紫与洋红色调，夜晚潮湿街道反光", ("cyberpunk", "霓虹")),
    "写实": ("写实摄影质感，自然柔光，真实皮肤纹理，浅景深", ("真实", "photo", "photographic")),
    "电影感": ("电影剧照质感，宽画幅构图，戏剧性打光，胶片色调分级", ("cinematic", "电影")),
    "3D": ("精致3D渲染，PBR材质，柔光棚拍，高细节", ("3d", "三维")),
    "水彩": ("水彩手绘，纸纹质感，淡雅晕染，适当留白", ("watercolor",)),
    "国风": ("中国水墨国风，淡墨晕染，写意留白，绢本质感", ("水墨", "古风", "国潮")),
    "像素": ("像素画风，16-bit复古游戏配色，硬边像素块", ("pixel", "像素风")),
    "漫画": ("美式漫画，粗描边，网点阴影，高饱和配色", ("comic", "条漫")),
    "黏土": ("黏土定格动画质感，捏塑痕迹，柔光棚拍", ("clay", "泥塑")),
    "胶片": ("胶片摄影，低饱和褪色，35mm颗粒感", ("film", "复古")),
}

_ALIAS = {}
for _name, (_kw, _alias) in STYLES.items():
    _ALIAS[_name.lower()] = _name
    for _a in _alias:
        _ALIAS[_a.lower()] = _name


def label_of(text: str) -> str:
    """把用户写的画风名/别名归一到预设名；不认识返回空串。"""
    t = (text or "").strip().strip("。.!！")
    if not t:
        return ""
    return _ALIAS.get(t.lower(), "")


def prompt_of(label: str) -> str:
    """预设名 -> 中文关键词；空/未知返回空串。"""
    name = label_of(label) or (label if label in STYLES else "")
    return STYLES.get(name, ("",))[0]


def list_text() -> str:
    names = "、".join(STYLES.keys())
    return (
        "🎨 画风预设（发「/画风 名称」切换，发「/画风 关」恢复跟提示词走）\n"
        f"{names}\n"
        "换画风只改笔触/配色/质感，人物的脸、发型、瞳色仍然以参考图为准。"
    )
