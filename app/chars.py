# -*- coding: utf-8 -*-
"""角色特征词典：把「八重神子」翻成模型能懂的外观描述。

来源是公开的角色设定（发色/瞳色/服饰/配饰），只存客观特征，不存图片。
用途：没有参考图时，文生图带上这些特征，比只写名字准得多。
"""
import json
import os

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "chars.json")

_DEFAULT = {
    "八重神子": {"alias": ["yae", "神子", "狐狸"], "tags": "粉色长发、狐狸耳、紫色眼睛、巫女服、金色耳饰、优雅微笑"},
    "雷电将军": {"alias": ["雷神", "影"], "tags": "深紫色长发、紫色眼睛、日式铠甲、薙刀、威严"},
    "甘雨": {"alias": ["椰羊"], "tags": "浅蓝色长发、红色犄角、紫色眼睛、白色连衣短裙、铃铛"},
    "胡桃": {"alias": ["往生堂"], "tags": "深棕色双马尾、红色眼睛、黑色中式外套、红色内衬、帽子"},
    "芙宁娜": {"alias": ["水神"], "tags": "白色短发、蓝色眼睛、礼帽、蓝色礼服、异色挑染"},
    "初音未来": {"alias": ["miku", "初音"], "tags": "青绿色双马尾、蓝色眼睛、灰色无袖上衣、黑色短裙、领带"},
}


def _load():
    try:
        with open(_P, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return _DEFAULT


def find(name: str):
    name = (name or "").strip().lower()
    if not name:
        return None, None
    for k, v in _load().items():
        if name == k.lower() or name in [a.lower() for a in v.get("alias", [])]:
            return k, v.get("tags", "")
    return None, None


def tags_of(text: str) -> str:
    """从一句话里认出角色并返回特征串；认不出返回空。"""
    low = (text or "").lower()
    for k, v in _load().items():
        keys = [k.lower()] + [a.lower() for a in v.get("alias", [])]
        if any(x in low for x in keys):
            return v.get("tags", "")
    return ""


def list_all() -> str:
    rows = [f"{k}：{v.get('tags','')}" for k, v in _load().items()]
    return "角色词典（可写 /角色 名字 查）：\n" + "\n".join(rows)
