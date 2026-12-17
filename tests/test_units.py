# -*- coding: utf-8 -*-
"""离线单测：不联网、不出图、不花钱，跑完 <1 秒。

    python -m unittest discover -s tests -v
"""

import os
import sys
import os
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import cli_bridge, intent, media, monitor, refs, spec, styles  # noqa: E402
from app import state  # noqa: E402


class TestIntent(unittest.TestCase):
    def test_video_beats_image(self):
        # 「把这张图做成视频」最终产物是片子，不能被画图吃掉
        self.assertEqual(intent.classify("把这张图做成视频，镜头绕人物转一圈"), "video")
        self.assertEqual(intent.classify("生成一段视频：雨夜霓虹街头"), "video")

    def test_plain_draw(self):
        self.assertEqual(intent.classify("画一张八重神子站在霓虹街头"), "image")
        self.assertEqual(intent.classify("把背景换成樱花庭院"), "image")

    def test_image_message(self):
        self.assertEqual(intent.classify("", has_image=True), "image")

    def test_chat(self):
        self.assertEqual(intent.classify("明天天气怎么样"), "chat")
        self.assertEqual(intent.classify("帮我看看这段代码哪里错了"), "chat")

    def test_talking_about_video_feature_is_chat(self):
        # 问功能怎么用，不该直接触发出片
        self.assertEqual(intent.classify("视频功能怎么用"), "chat")


class TestSpec(unittest.TestCase):
    def test_style_does_not_eat_subject(self):
        s = spec.build("八重神子站在神社台阶上", style="厚涂数字绘画，明显笔触")
        out = s.text2img()
        self.assertIn("八重神子", out)
        self.assertIn("厚涂数字绘画", out)
        self.assertLess(out.index("八重神子"), out.index("厚涂"), "主体必须在画风前面")

    def test_constraints_once(self):
        s = spec.build("一只橘猫", style="水彩")
        out = s.text2img()
        self.assertEqual(out.count("不要出现文字、水印、logo"), 1)

    def test_edit_keeps_identity_clause(self):
        s = spec.build("换成白裙子", style="厚涂", ref_desc="粉发紫瞳")
        out = s.edit("把黑色皮衣换成白裙子。不要出现文字、水印、logo。")
        self.assertIn("白裙子", out)
        self.assertIn("厚涂", out)
        self.assertIn("脸型、发型、瞳色保持参考图不变", out)
        # 原句已带禁止项，不能重复两遍
        self.assertEqual(out.count("不要出现文字、水印、logo"), 1)
        self.assertTrue(out.endswith("。"))


class TestStyles(unittest.TestCase):
    def test_alias_and_lookup(self):
        self.assertEqual(styles.label_of("厚涂"), "厚涂")
        self.assertEqual(styles.label_of("cyberpunk"), "赛博朋克")
        self.assertEqual(styles.label_of("水墨"), "国风")
        self.assertEqual(styles.label_of("不存在的东西"), "")
        self.assertEqual(styles.prompt_of(""), "")

    def test_every_style_has_prompt(self):
        for name, (kw, _alias) in styles.STYLES.items():
            self.assertTrue(kw.strip(), f"{name} 没有关键词")


class TestCollectRefs(unittest.TestCase):
    """参考图收集：用户图优先、失败不连坐（这几条以前只能靠出图才试出来）。"""

    def setUp(self):
        from app import cli_bridge, imagegen

        self.ig = imagegen
        self.cfg = {"ref": {"enabled": True, "slow": True}}

    def test_disabled(self):
        refs, desc, note = self.ig._collect_refs("画只猫", b"x", {"ref": {"enabled": False}})
        self.assertEqual((refs, desc, note), ([], "", ""))

    def test_user_image_wins(self):
        called = []

        def picker(raw):
            called.append(raw)
            return [{"bytes": b"web", "src": "moegirl"}]

        refs, desc, note = self.ig._collect_refs(
            "换白裙子", b"user-bytes", self.cfg, pick=picker, describe=lambda b: "粉发紫瞳")
        self.assertEqual(refs[0]["src"], "user")
        self.assertEqual(called, [], "有用户图时不该联网找图")
        self.assertIn("user", note)

    def test_picker_failure_does_not_raise(self):
        def boom(raw):
            raise RuntimeError("网络超时")

        refs, desc, note = self.ig._collect_refs("画只猫", None, self.cfg, pick=boom)
        self.assertEqual((refs, desc, note), ([], "", ""))

    def test_describe_failure_keeps_refs(self):
        def boom(_b):
            raise RuntimeError("视觉模型超时")

        refs, desc, note = self.ig._collect_refs(
            "画只猫", b"u", self.cfg, pick=lambda r: [], describe=boom)
        self.assertEqual(refs[0]["src"], "user")
        self.assertEqual(desc, "")
        self.assertTrue(note)


class TestState(unittest.TestCase):
    def test_line_has_version_and_db(self):
        line = state.line()
        self.assertIn("v" + state.version(), line)
        self.assertIn("库:", line)
        self.assertIn("画风预设", line)

    def test_snapshot_shape(self):
        snap = state.snapshot()
        for key in ("version", "image", "styles", "db_ok", "quota", "warnings"):
            self.assertIn(key, snap)
        self.assertIn("edit_model", snap["image"])


class TestEditChain(unittest.TestCase):
    """图生图通道：付费优先、免费兜底，没 key 不能把自己卡死。"""

    def setUp(self):
        from app import imagegen

        self.ig = imagegen
        self.ms = {"modelscope": {"api_key": "ms-x"}}

    def test_paid_first_when_key_present(self):
        cfg = dict(self.ms, siliconflow={"api_key": "sf-x"})
        self.assertEqual(self.ig._edit_chain(cfg), ["siliconflow", "modelscope"])

    def test_ark_before_siliconflow(self):
        cfg = dict(self.ms, siliconflow={"api_key": "sf-x"}, ark={"api_key": "ark-x"})
        self.assertEqual(self.ig._edit_chain(cfg), ["ark", "siliconflow", "modelscope"])

    def test_ark_ip_skip(self):
        cfg = dict(self.ms, ark={"api_key": "k", "ip_skip": ["八重神子", "原神"]})
        self.assertFalse(self.ig._ark_allowed("八重神子穿白裙", cfg))
        self.assertTrue(self.ig._ark_allowed("一只橘猫晒太阳", cfg))

    def test_ark_without_key_skipped(self):
        cfg = dict(self.ms, ark={"api_key": ""})
        self.assertEqual(self.ig._edit_chain(cfg), ["modelscope"])

    def test_free_only_without_paid_key(self):
        self.assertEqual(self.ig._edit_chain(self.ms), ["modelscope"])

    def test_paid_disabled(self):
        cfg = dict(self.ms, siliconflow={"api_key": "sf-x", "enabled": False})
        self.assertEqual(self.ig._edit_chain(cfg), ["modelscope"])

    def test_falls_back_when_paid_fails(self):
        from unittest import mock

        cfg = dict(self.ms, siliconflow={"api_key": "sf-x"})
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 2048

        def boom(*a, **k):
            raise RuntimeError("402 余额不足")

        with mock.patch.object(self.ig, "_gen_sf_edit", boom), \
             mock.patch.object(self.ig, "_gen_ms_edit", lambda *a, **k: png):
            data, provider = self.ig._gen_edit("指令", b"ref", cfg)
        self.assertEqual(provider, "msedit")
        self.assertTrue(data.startswith(b"\x89PNG"))


class TestCliBridge(unittest.TestCase):
    def test_reject_unknown(self):
        self.assertIn("白名单", cli_bridge.run("rm", ["-rf", "/"]))

    def test_reject_too_many_args(self):
        self.assertIn("参数太多", cli_bridge.run("df", ["a", "b", "c"]))

    def test_nproc_ok(self):
        out = cli_bridge.run("nproc")
        self.assertIn("exit 0", out)

    def test_probe_lists(self):
        self.assertIn("ffmpeg", cli_bridge.probe())


class TestRefsMediaCheck(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(refs.slug("yae 神子/1"), "yae_神子_1")

    def test_names_in(self):
        old = refs._load
        refs._load = lambda: {"yae": {"file": "a.png", "bytes": 1}}
        try:
            self.assertEqual(refs.names_in("让她穿白裙 @yae"), ["yae"])
            self.assertEqual(refs.names_in("用参考图 yae 换背景"), ["yae"])
        finally:
            refs._load = old

    def test_grid(self):
        from PIL import Image
        import tempfile
        d = tempfile.mkdtemp()
        ps = []
        for i, c in enumerate([(255, 0, 0), (0, 0, 255)]):
            pth = os.path.join(d, f"{i}.png")
            Image.new("RGB", (64, 64), c).save(pth)
            ps.append(pth)
        out = media.grid(ps)
        self.assertTrue(os.path.getsize(out) > 1000)

    def test_check_text(self):
        self.assertIn("内存", monitor.snapshot())


if __name__ == "__main__":
    unittest.main(verbosity=2)
