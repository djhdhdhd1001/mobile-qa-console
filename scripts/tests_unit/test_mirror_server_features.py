#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mirror_server 核心新增逻辑离线单测（日志解析、Deep Link、双端同步、Bug 打包）。"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[2]
SERVER_PATH = SKILL_DIR / "assets" / "mirror" / "mirror_server.py"


def _load_mirror_server():
    spec = importlib.util.spec_from_file_location("mirror_server_under_test", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMirrorServerFeatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mirror-server-test-"))
        cls.mod = _load_mirror_server()
        # Isolate state files into temp dir so tests never touch ~/.mirror
        cls.mod.SYNC_FILE = cls.tmp / "sync.json"
        cls.mod.BUGPACK_DIR = cls.tmp / "bugpacks"

    def test_classify_android_and_continuation(self):
        lv, pid, proc = self.mod._classify(
            "android",
            "11-25 09:00:01.123  1234  5678 E AndroidRuntime: FATAL EXCEPTION: main",
            None,
        )
        self.assertEqual((lv, pid, proc), ("E", 1234, ""))
        # Stack trace continuation line inherits previous level
        lv2, pid2, _ = self.mod._classify("android", "\tat com.example.Main.run(Main.java:10)", lv)
        self.assertEqual((lv2, pid2), ("E", None))

    def test_classify_ios_syslog_variants(self):
        lv, pid, proc = self.mod._classify(
            "ios",
            "Nov 25 09:00:01 iPhone ExampleApp[4321] <Warning>: slow network",
            None,
        )
        self.assertEqual((lv, pid, proc), ("W", None, "ExampleApp"))

        lv2, _, proc2 = self.mod._classify(
            "ios",
            "Nov 25 09:00:02 ExampleApp[4321] <Error>: crash",
            None,
        )
        self.assertEqual((lv2, proc2), ("E", "ExampleApp"))

    def test_log_pump_ring_buffer_and_tail(self):
        pump = self.mod._LogPump("android")
        pump.lines = self.mod.collections.deque(maxlen=3)
        for i in range(5):
            pump.add(f"11-25 09:00:0{i}.000  100  100 I Tag: msg-{i}")
        res = pump.tail(after=1, limit=10)
        # seq 1 was evicted when maxlen=3 (kept 3,4,5); first=3 -> lost = 3-1-1 = 1
        self.assertEqual([r["seq"] for r in res["lines"]], [3, 4, 5])
        self.assertEqual(res["skipped"], 1)

    def test_sync_set_and_fanout(self):
        st = self.mod.sync_set(False, delay=5000)
        self.assertFalse(st["on"])
        self.assertEqual(st["delay"], 3000)  # clamped to [0, 3000]
        self.assertIsNone(self.mod.sync_fanout("ios", "tap", {"fx": 0.5, "fy": 0.5}))

        self.mod.sync_set(True, delay=0)
        with mock.patch.object(self.mod, "read_sid", return_value=""):
            out = self.mod.sync_fanout("ios", "tap", {"fx": 0.5, "fy": 0.5})
            self.assertEqual(out["side"], "android")
            self.assertFalse(out["scheduled"])
            self.assertFalse(self.mod.sync_state()["last"]["ok"])

        called = []
        with mock.patch.object(self.mod, "read_sid", return_value="sid-and"), \
             mock.patch.object(self.mod, "tap", side_effect=lambda *a: called.append(a)):
            out = self.mod.sync_fanout("ios", "tap", {"fx": 0.25, "fy": 0.75})
            self.assertTrue(out["scheduled"])
            for _ in range(20):
                if called:
                    break
                time.sleep(0.02)
            self.assertEqual(called, [("android", 0.25, 0.75)])

    def test_deeplink_validation_and_dispatch(self):
        with self.assertRaises(ValueError):
            self.mod.deeplink("android", "")
        with self.assertRaises(ValueError):
            self.mod.deeplink("android", "no-scheme-here")
        with mock.patch.object(self.mod, "_adb", return_value="Starting: Intent { dat=example://home }"):
            r = self.mod.deeplink("android", "example://home")
            self.assertTrue(r["ok"])
        with mock.patch.object(self.mod, "_adb", return_value="Error: Activity not started, unable to resolve Intent"):
            r = self.mod.deeplink("android", "example://bad")
            self.assertFalse(r["ok"])
        with mock.patch.object(self.mod, "read_sid", return_value=""):
            with self.assertRaises(RuntimeError):
                self.mod.deeplink("ios", "example://home")

    def test_make_bugpack_writes_bundle(self):
        with mock.patch.object(self.mod, "shot_png", return_value=b"\x89PNG\r\n\x1a\n"), \
             mock.patch.object(self.mod, "device_info", side_effect=lambda s: {
                 "model": f"{s}-model", "os_version": "17", "app_id": "com.example.app", "app_version": "1.0(1)"}), \
             mock.patch.object(self.mod, "collect_logs_text", return_value="log-line-1\nlog-line-2"), \
             mock.patch.object(self.mod, "read_flows", return_value=[{"off": 0}]), \
             mock.patch.object(self.mod, "flow_at", return_value={"url": "/api/test", "status": 200}), \
             mock.patch.object(self.mod, "read_sid", return_value="sid-1"):
            res = self.mod.make_bugpack({
                "title": "Login crash",
                "steps": "Tap login",
                "expected": "Home",
                "actual": "Crash",
                "minutes": 5,
            })
        pack_dir = Path(res["path"])
        self.assertTrue(pack_dir.is_dir())
        for fname in ("ios.png", "android.png", "logs-ios.txt", "logs-android.txt",
                      "flows-ios.json", "flows-android.json", "manifest.json", "claude-prompt.md"):
            self.assertTrue((pack_dir / fname).exists(), f"missing {fname}")
        manifest = json.loads((pack_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["notes"]["title"], "Login crash")
        self.assertEqual(manifest["minutes"], 5)
        self.assertIn("Login crash", res["prompt"])


if __name__ == "__main__":
    unittest.main()
