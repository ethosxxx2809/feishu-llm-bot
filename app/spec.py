# -*- coding: utf-8 -*-
"""出图参数的唯一数据结构。

以前提示词是字符串一路加：`prompt = _ref_prompt(ask, ...)`、`ask + "，画风：" + sty`、
`instr + "；整体画风改成…"`。每加一个维度（画风、参考图、禁止项）就互相覆盖，权重
只能靠"谁放前面"的默契。这里把一次出图拆成结构化字段，再由 render() 统一拼：

    ImageSpec(subject=用户原话, style=画风关键词, ref_desc=参考图现状, constraints=禁止项)

好处是画风不会覆盖参考图、参考图不会覆盖用户要求，谁在哪一段是确定的。
"""

from dataclasses import dataclass, field
from typing import List

# 所有出图都要带的禁止项：水印来自萌娘立绘、纯色背景是图生图糊掉的主因
DEFAULT_CONSTRAINTS: List[str] = [
    "不要出现文字、水印、logo",
]


@dataclass
class ImageSpec:
    subject: str = ""                 # 用户原话（不加任何修饰）
    style: str = ""                   # 画风关键词（/画风 预设）
    ref_desc: str = ""                # 参考图长什么样（视觉档案）
    constraints: List[str] = field(default_factory=lambda: list(DEFAULT_CONSTRAINTS))
    extras: List[str] = field(default_factory=list)

    def text2img(self) -> str:
        """文生图提示词：主体 → 画风 → 约束。"""
        parts = [self.subject.strip()]
        if self.style:
            parts.append("画风：" + self.style.strip())
        parts.extend(x.strip() for x in self.extras if x and x.strip())
        parts.extend(self.constraints)
        return "，".join(p for p in parts if p)

    def edit(self, instruction: str) -> str:
        """图生图指令：编辑动作 → 画风 → 身份锁定 → 约束。

        人物锁定必须写在画风后面：先说要改什么，再说不许动什么，模型才不会把脸一起改掉。
        """
        body = instruction.strip().rstrip("。")
        if self.style:
            body += f"；整体画风改成{self.style}"
        if self.ref_desc:
            body += "；人物的脸型、发型、瞳色保持参考图不变"
        for c in self.constraints:
            if c and c not in body:
                body += "；" + c
        return body + "。"


def build(subject: str, style: str = "", ref_desc: str = "",
          constraints=None) -> ImageSpec:
    """快捷构造：老代码一行就能换上。"""
    return ImageSpec(
        subject=subject or "",
        style=style or "",
        ref_desc=ref_desc or "",
        constraints=list(constraints) if constraints else list(DEFAULT_CONSTRAINTS),
    )
