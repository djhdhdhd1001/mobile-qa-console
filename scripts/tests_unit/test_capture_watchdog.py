#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""capture_watchdog.py 离线单测（plist 渲染、配置读取、Android 自愈）。"""
import importlib.util
import json
import re
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[2]
WATCHDOG_PATH = SKILL_DIR / "scripts" / "capture_watchdog.py"


def _load_watchdog():
    spec = importlib.util.spec_from_file_location("capture_watchdog_under_test", WATCHDOG_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCaptureWatchdog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="capture-wd-test-"))
        cls.mod = _load_watchdog()
        cls.mod.BASE = cls.tmp
        cls.mod.CONF = cls.tmp / "capture-watch.json"
        cls.mod.PAUSED = cls.tmp / "capture-watch.paused"
        cls.mod.LOG = cls.tmp / "capture-watchdog.log"

    def test_render_plist_is_valid_xml_without_personal_hardcode(self):
        with mock.patch("getpass.getuser", return_value="alice"), \
             mock.patch("pathlib.Path.home", return_value=Path("/Users/alice")):
            xml_text = self.mod.render_plist()
        # 回归防护：渲染结果必须只含当前用户的标识，不得出现任何写死的他人标识。
        self.assertEqual(sorted(set(re.findall(r"com\.[a-z]+\.capture", xml_text))), ["com.alice.capture"])
        self.assertEqual(sorted(set(re.findall(r"/Users/[^/]+", xml_text))), ["/Users/alice"])
        self.assertIn("com.alice.capture.watchdog", xml_text)
        self.assertIn("/Users/alice/.mirror/capture-watchdog.out.log", xml_text)
        root = ET.fromstring(xml_text)
        self.assertEqual(root.tag, "plist")

    def test_desired_defaults_and_reads_json(self):
        if self.mod.CONF.exists():
            self.mod.CONF.unlink()
        self.assertEqual(self.mod.desired(), {"android": True, "ios": True})
        self.mod.CONF.write_text("{bad json", encoding="utf-8")
        self.assertEqual(self.mod.desired(), {"android": True, "ios": True})
        self.mod.CONF.write_text(json.dumps({"android": True, "ios": False}), encoding="utf-8")
        self.assertEqual(self.mod.desired(), {"android": True, "ios": False})

    def test_heal_android_restores_mitm_reverse_and_proxy(self):
        adb_calls = []

        def fake_adb(args, serial):
            adb_calls.append((args, serial))
            if args == ["reverse", "--list"]:
                return types.SimpleNamespace(stdout="")
            if args == ["shell", "settings", "get", "global", "http_proxy"]:
                return types.SimpleNamespace(stdout="null\n")
            return types.SimpleNamespace(stdout="")

        with mock.patch.object(self.mod.ac, "port_open", return_value=False), \
             mock.patch.object(self.mod, "spawn", return_value=True) as spawn_mock, \
             mock.patch.object(self.mod.ac, "devices", return_value=["SER001"]), \
             mock.patch.object(self.mod.ac, "adb", side_effect=fake_adb):
            self.mod.heal_android()

        spawn_mock.assert_called_once_with(8081, "127.0.0.1", "android")
        self.assertIn((["reverse", "tcp:8081", "tcp:8081"], "SER001"), adb_calls)
        self.assertIn((["shell", "settings", "put", "global", "http_proxy", "127.0.0.1:8081"], "SER001"), adb_calls)


if __name__ == "__main__":
    unittest.main()
