#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""capture_addon 规则级 mock / delay 单测（构造接口异常态的底层能力）。

覆盖：mock 规则直接回包、不请求上游；delay 规则延迟放行；flows.jsonl 的
rewritten 带 `mock<500>` / `delay=...`，供证据引用。
"""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[2]
ADDON = SKILL_DIR / "assets" / "capture" / "capture_addon.py"


class Headers(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class Message:
    def __init__(self, method="GET", url="https://qa.example/p", path="/p",
                 host="qa.example", body=b""):
        self.method = method
        self.url = url
        self.path = path
        self.pretty_host = host
        self.headers = Headers()
        self._body = body
        self.timestamp_start = time.time()
        self.timestamp_end = None

    @property
    def content(self):
        return self._body

    @property
    def raw_content(self):
        return self._body

    def get_text(self, strict=False):
        return self._body.decode()

    def set_text(self, text):
        self._body = text.encode()


class Response(Message):
    def __init__(self, status_code=200, content=b"", headers=None):
        super().__init__(body=content)
        self.status_code = status_code
        self.headers = Headers(headers or {})
        self.timestamp_end = time.time()


class Flow:
    def __init__(self, path):
        self.id = "f-" + path.strip("/")
        self.request = Message(path=path, url="https://qa.example" + path)
        self.response = None
        self.error = None


def _install_mitmproxy_stub():
    http_stub = types.ModuleType("mitmproxy.http")
    http_stub.Response = Response
    http_stub.Response.make = staticmethod(
        lambda status, body, headers: Response(status_code=status, content=body, headers=headers))
    mitmproxy_stub = types.ModuleType("mitmproxy")
    mitmproxy_stub.http = http_stub
    sys.modules["mitmproxy"] = mitmproxy_stub
    sys.modules["mitmproxy.http"] = http_stub


class TestCaptureRuleMockDelay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="capture-mock-test-")
        os.environ["CAPTURE_DIR"] = cls.tmp
        with open(os.path.join(cls.tmp, "rules.json"), "w", encoding="utf-8") as f:
            json.dump({"rules": [
                {"id": "rmock", "enabled": True, "path": "/mock-me", "method": "GET",
                 "mock": {"status": 500, "body": '{"code":500}'}},
                {"id": "rdelay", "enabled": True, "path": "/delay-me", "method": "GET",
                 "delay": 0.2},
            ]}, f)
        _install_mitmproxy_stub()
        spec = importlib.util.spec_from_file_location("capture_addon_under_test", ADDON)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)
        cls.cap = cls.mod.Capture()

    def test_mock_short_circuits_with_injected_status_and_body(self):
        flow = Flow("/mock-me")
        asyncio.run(self.cap.request(flow))
        self.assertIsNotNone(flow.response)
        self.assertEqual(flow.response.status_code, 500)
        self.assertEqual(flow.response.get_text(), '{"code":500}')
        flow.response.timestamp_end = time.time()
        asyncio.run(self.cap.response(flow))
        self.assertIn("mock<500>", self._record(flow)["rewritten"])

    def test_delay_waits_before_passthrough(self):
        flow = Flow("/delay-me")
        t0 = time.time()
        asyncio.run(self.cap.request(flow))
        elapsed = time.time() - t0
        self.assertIsNone(flow.response)  # 放行，不合成响应
        self.assertGreaterEqual(elapsed, 0.18)
        flow.response = Response(status_code=200)
        flow.response.timestamp_end = time.time()
        asyncio.run(self.cap.response(flow))
        self.assertTrue(any(x.startswith("delay=0.2s") for x in self._record(flow)["rewritten"]))

    def _record(self, flow):
        with open(os.path.join(self.tmp, "flows.jsonl"), encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        return next(r for r in rows if r["id"] == flow.id)


if __name__ == "__main__":
    unittest.main()