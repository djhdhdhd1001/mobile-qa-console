#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mirror_ctl.py doctor / wifi 离线单测。"""
import contextlib
import importlib.util
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[2]
CTL_PATH = SKILL_DIR / "scripts" / "mirror_ctl.py"


def _load_mirror_ctl():
    spec = importlib.util.spec_from_file_location("mirror_ctl_under_test", CTL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMirrorCtl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mirror-ctl-test-"))
        cls.mod = _load_mirror_ctl()
        cls.mod.ENV_FILE = cls.tmp / "mirror.env"

    def test_doctor_reports_healthy_and_issues(self):
        def fake_get_json(url, *_a, **_kw):
            if "42314" in url:
                return (True, {"metadata": {"activeTunnels": 1}})
            return (True, {"ok": True, "value": {}})

        buf = io.StringIO()
        with mock.patch.object(self.mod, "token", return_value="tok"), \
             mock.patch.object(self.mod, "get_json", side_effect=fake_get_json), \
             mock.patch.object(self.mod, "tcp_open", return_value=True), \
             mock.patch.object(self.mod, "adb_snapshot", return_value=(["SER123"], ["tcp:8081"])), \
             mock.patch.object(self.mod, "wifi_snapshot", return_value=("192.168.1.10", "OfficeWiFi")), \
             mock.patch.object(self.mod, "port_listening", return_value=True), \
             mock.patch.object(self.mod, "session_snapshot", return_value={
                 "ios": ("sid-ios-1234", True),
                 "android": ("sid-and-5678", True),
             }), \
             contextlib.redirect_stdout(buf):
            rc = self.mod.cmd_doctor(types.SimpleNamespace())
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("结论：投屏栈正常，不用重启。", out)

        buf2 = io.StringIO()
        with mock.patch.object(self.mod, "token", return_value="tok"), \
             mock.patch.object(self.mod, "get_json", return_value=(False, "refused")), \
             mock.patch.object(self.mod, "tcp_open", return_value=False), \
             mock.patch.object(self.mod, "adb_snapshot", return_value=([], [])), \
             mock.patch.object(self.mod, "wifi_snapshot", return_value=("172.20.10.2", "iPhone")), \
             mock.patch.object(self.mod, "port_listening", return_value=False), \
             mock.patch.object(self.mod, "session_snapshot", return_value={}), \
             contextlib.redirect_stdout(buf2):
            rc2 = self.mod.cmd_doctor(types.SimpleNamespace())
        self.assertEqual(rc2, 1)
        out2 = buf2.getvalue()
        self.assertIn("restart-mirror --ios", out2)
        self.assertIn("restart-mirror --android", out2)
        self.assertIn("172.20.10.2", out2)

    def test_wifi_status_and_off(self):
        self.mod._env_set("MIRROR_UDID_AND", "192.168.1.50:5555")
        buf = io.StringIO()
        with mock.patch.object(self.mod, "_adb_devices", return_value=[("192.168.1.50:5555", "device")]), \
             contextlib.redirect_stdout(buf):
            rc = self.mod.cmd_wifi(types.SimpleNamespace(action="status", port=5555))
        self.assertEqual(rc, 0)
        self.assertIn("无线", buf.getvalue())

        buf_off = io.StringIO()
        with mock.patch.object(self.mod, "_adb_devices", return_value=[("192.168.1.50:5555", "device")]), \
             mock.patch.object(self.mod, "adb", return_value="") as adb_mock, \
             contextlib.redirect_stdout(buf_off):
            rc_off = self.mod.cmd_wifi(types.SimpleNamespace(action="off", port=5555))
        self.assertEqual(rc_off, 0)
        self.assertEqual(self.mod._env_get("MIRROR_UDID_AND"), "")
        self.assertGreaterEqual(adb_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
