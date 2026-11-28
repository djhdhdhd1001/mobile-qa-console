#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mirror_server 核心路径离线单测：tap 坐标换算、token 鉴权、录制状态机、断点决策。"""
import importlib.util
import json
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[2]
SERVER_PATH = SKILL_DIR / "assets" / "mirror" / "mirror_server.py"


def _load_mirror_server():
    spec = importlib.util.spec_from_file_location("mirror_server_core_paths", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestTapCoordinates(unittest.TestCase):
    """tap()：画面比例 → 设备像素的换算（iOS 用点、Android 用像素）。"""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_mirror_server()

    def setUp(self):
        # 预置屏幕尺寸缓存，tap() 就不走 Appium 会话
        self.mod._rect["ios"] = (time.time(), 390, 844)
        self.mod._rect["android"] = (time.time(), 1080, 2400)

    def test_tap_fraction_to_pixels(self):
        seen = []
        with mock.patch.object(self.mod, "_actions", side_effect=lambda *a: seen.append(a)):
            r = self.mod.tap("ios", 0.5, 0.25)
        self.assertEqual(r, {"x": 195, "y": 211})
        steps = seen[0][1][0]["actions"]
        move = steps[0]
        self.assertEqual((move["x"], move["y"]), (195, 211))
        self.assertEqual(move["type"], "pointerMove")

    def test_tap_corners(self):
        with mock.patch.object(self.mod, "_actions"):
            self.assertEqual(self.mod.tap("ios", 0, 0), {"x": 0, "y": 0})
            self.assertEqual(self.mod.tap("ios", 1.0, 1.0), {"x": 390, "y": 844})
            self.assertEqual(self.mod.tap("android", 0.5, 0.5), {"x": 540, "y": 1200})


class TestTokenAuth(unittest.TestCase):
    """Handler._authed()：请求头 X-K 优先，其次 ?k=；错 token 拒绝。"""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_mirror_server()
        cls._token = cls.mod.TOKEN
        cls.mod.TOKEN = "tok-test-123"

    @classmethod
    def tearDownClass(cls):
        cls.mod.TOKEN = cls._token

    def _handler(self, headers, path="/api/ios/shot"):
        h = object.__new__(self.mod.Handler)
        h.headers = headers
        h.path = path
        return h

    def test_header_token_ok(self):
        self.assertTrue(self._handler({"X-K": "tok-test-123"})._authed())

    def test_header_token_wrong(self):
        self.assertFalse(self._handler({"X-K": "nope"})._authed())

    def test_query_token_ok(self):
        self.assertTrue(self._handler({}, "/api/ios/shot?k=tok-test-123")._authed())

    def test_no_token_denied(self):
        self.assertFalse(self._handler({}, "/api/ios/shot")._authed())

    def test_header_beats_query(self):
        # 请求头优先：头对了就放行，query 错了也不影响
        self.assertTrue(self._handler({"X-K": "tok-test-123"}, "/api/ios/shot?k=nope")._authed())


class TestRecordingStateMachine(unittest.TestCase):
    """rec_start/rec_stop：没会话、adb 不可用、没在录制时都明确报错，不静默成功。"""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_mirror_server()

    def test_rec_start_without_session(self):
        with mock.patch.object(self.mod, "read_sid", return_value=None):
            r = self.mod.rec_start("ios")
        self.assertFalse(r["ok"])
        self.assertIn("没有会话", r["error"])

    def test_rec_start_android_adb_missing(self):
        with mock.patch.object(self.mod, "_adb", side_effect=RuntimeError("adb 不在 PATH")):
            r = self.mod.rec_start("android")
        self.assertFalse(r["ok"])
        self.assertIn("adb 不可用", r["error"])

    def test_rec_stop_when_idle(self):
        self.mod._rec.pop("ios", None)
        r = self.mod.rec_stop("ios")
        self.assertFalse(r["ok"])
        self.assertIn("没有在录制", r["error"])


class TestBreakDecision(unittest.TestCase):
    """decide_break()：操作台的断点决策写进 decisions/<id>.json，文件 0600。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mirror-break-test-"))
        cls.mod = _load_mirror_server()
        cls._cap = cls.mod.CAPTURE_DIR
        cls.mod.CAPTURE_DIR = cls.tmp

    @classmethod
    def tearDownClass(cls):
        cls.mod.CAPTURE_DIR = cls._cap

    def test_decide_break_writes_decision_file(self):
        p = self.mod.decide_break("android", "bid-1", {"action": "release"})
        self.assertTrue(p.is_file())
        self.assertEqual(json.loads(p.read_text()), {"action": "release"})
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_decide_break_mock_roundtrip(self):
        decision = {"action": "mock", "mock_status": 500, "mock_body": '{"code":500}'}
        p = self.mod.decide_break("ios", "bid-2", decision)
        self.assertEqual(json.loads(p.read_text()), decision)


if __name__ == "__main__":
    unittest.main()
