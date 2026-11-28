"""mitmproxy addon：记录 App 流量、按规则改请求/响应、按断点暂停等操作台编辑。

由 scripts/app_capture.py 拉起（不要手工跑），路径与上限通过环境变量传入：
  CAPTURE_DIR       记录目录（按端分开：~/.mirror/capture/android|ios）
  CAPTURE_MAX_BODY  单条 body 最多记录多少字节（默认 16384）
  CAPTURE_MAX_FILE  flows.jsonl 超过多少字节就轮转（默认 50MB，保留一份 .1）
  CAPTURE_BREAK_TIMEOUT  断点默认等待秒数（默认 120）

规则（rules.json）每次请求前按 mtime 热加载，改规则不用重启代理：
  {"id":"r1","method":"POST","path":"/biz-api/...","where":"json",
   "set":{"amount":"1"},"remove":["fee"],"headers":{"x-debug":"1"},"body":"...",   # 改请求
   "response":{"where":"json","set":{"status":1},"remove":[],"body":"..."},        # 改响应
   "mock":{"status":500,"body":"{\"code\":500}","content_type":"application/json"}, # 直接回，不请求上游
   "delay":8,                                                                      # 8 秒后再放行/mock
   "break":"request"|"response","break_timeout":120}                               # 断点

断点协议（操作台 mirror_server 与这里用文件通信）：
  breaks/<id>.json      命中断点时写：请求/响应快照，操作台轮询展示
  decisions/<id>.json   操作台写：{"action":"release"|"mock", set/remove/headers/body,
                                  "mock_status":200,"mock_body":"..."}
  超时没决策就按 release 原样放行，避免把 App 挂死。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid

from mitmproxy import http

DIR = os.environ.get("CAPTURE_DIR") or os.path.expanduser("~/.mirror/capture")
FLOWS = os.path.join(DIR, "flows.jsonl")
RULES = os.path.join(DIR, "rules.json")
BREAKS = os.path.join(DIR, "breaks")
DECISIONS = os.path.join(DIR, "decisions")
MAX_BODY = int(os.environ.get("CAPTURE_MAX_BODY", "16384"))
MAX_FILE = int(os.environ.get("CAPTURE_MAX_FILE", str(50 * 1024 * 1024)))
BREAK_TIMEOUT = float(os.environ.get("CAPTURE_BREAK_TIMEOUT", "120"))

_state = {"rules_mtime": -1.0, "rules": [], "pending": {}, "seen": 0}


def _rules() -> list[dict]:
    try:
        mt = os.path.getmtime(RULES)
    except OSError:
        _state["rules"], _state["rules_mtime"] = [], -1.0
        return _state["rules"]
    if mt != _state["rules_mtime"]:
        try:
            with open(RULES, encoding="utf-8") as f:
                data = json.load(f)
            _state["rules"] = [r for r in data.get("rules", []) if r.get("enabled", True)]
        except Exception:  # noqa: BLE001 - 规则文件损坏时保持抓包可用
            _state["rules"] = []
        _state["rules_mtime"] = mt
    return _state["rules"]


def _match(rule: dict, flow: http.HTTPFlow) -> bool:
    req = flow.request
    if rule.get("method") and rule["method"].upper() != req.method.upper():
        return False
    if rule.get("host") and str(rule["host"]) not in req.pretty_host:
        return False
    want = rule.get("path") or ""
    if want:
        path = req.path.split("?")[0]
        if want.startswith("re:"):
            if not re.search(want[3:], path):
                return False
        elif want not in path:
            return False
    return True


def _set_len(msg) -> None:
    """body 改过后同步 Content-Length，长度必须按编码后的 raw_content 算。

    set_text/set_content 写的是编码后的字节长度；若这里用解码后的 msg.content 覆盖，
    遇到 br/gzip/zstd 压缩响应会写出偏小的 Content-Length，客户端直接协议错误
    （HTTP/2 PROTOCOL_ERROR / 页面打不开）。
    """
    if "content-length" in msg.headers:
        msg.headers["content-length"] = str(len(msg.raw_content or b""))


def _apply_spec(msg, spec: dict, changed: list[str]) -> None:
    """按 {where,set,remove,headers,body} 就地改一条请求或响应。"""
    sets = spec.get("set") or {}
    removes = spec.get("remove") or []
    headers = spec.get("headers") or {}
    if sets or removes:
        ctype = (msg.headers.get("content-type") or "").lower()
        where = (spec.get("where") or "").lower()
        if not where:
            where = "form" if "application/x-www-form-urlencoded" in ctype else "json"
        if where == "query" and hasattr(msg, "query"):
            for k, v in sets.items():
                msg.query[k] = str(v)
                changed.append(f"query.{k}={v}")
            for k in removes:
                try:
                    del msg.query[k]
                    changed.append(f"-query.{k}")
                except KeyError:
                    pass
        elif where == "form" and hasattr(msg, "urlencoded_form"):
            form = msg.urlencoded_form
            for k, v in sets.items():
                form[k] = str(v)
                changed.append(f"form.{k}={v}")
            for k in removes:
                try:
                    del form[k]
                    changed.append(f"-form.{k}")
                except KeyError:
                    pass
        else:
            text = msg.get_text(strict=False)
            try:
                obj = json.loads(text) if text else {}
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                for k, v in sets.items():
                    obj[k] = v
                    changed.append(f"json.{k}={v}")
                for k in removes:
                    if k in obj:
                        obj.pop(k)
                        changed.append(f"-json.{k}")
                msg.set_text(json.dumps(obj, ensure_ascii=False))
    if spec.get("body") is not None:
        msg.set_text(str(spec["body"]))
        changed.append("body=<raw>")
    for k, v in headers.items():
        msg.headers[k] = str(v)
        changed.append(f"header.{k}={v}")
    _set_len(msg)


def _body_text(message) -> tuple[str | None, bool]:
    """取可读 body；二进制给占位，超限截断并标记。"""
    raw = message.content or b""
    ctype = (message.headers.get("content-type") or "").lower()
    if any(x in ctype for x in ("image/", "video/", "audio/", "octet-stream", "application/zip", "font/")):
        return f"<binary {len(raw)} bytes>", False
    try:
        text = message.get_text(strict=False)
    except Exception:  # noqa: BLE001
        text = None
    if text is None:
        return f"<binary {len(raw)} bytes>", False
    # 非法 UTF-8 会被 surrogateescape 解成孤立代理字符（\udcXX），写文件时
    # 抛 UnicodeEncodeError 会让整条记录丢失——先还原原始字节，再把坏字节换成 U+FFFD
    text = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    if len(text) > MAX_BODY:
        return text[:MAX_BODY], True
    return text, False


def _write_json(path: str, obj: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", errors="backslashreplace") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


async def _wait_decision(bid: str, timeout: float) -> dict:
    """等操作台写 decisions/<id>.json；超时按原样放行。"""
    p = os.path.join(DECISIONS, bid + ".json")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                pass
        await asyncio.sleep(0.15)
    return {"action": "release", "timeout": True}


async def _hold(flow: http.HTTPFlow, rule: dict, stage: str) -> dict:
    """命中断点：写快照 → 挂起等操作台决策 → 应用编辑。"""
    bid = uuid.uuid4().hex[:12]
    tmo = float(rule.get("break_timeout") or BREAK_TIMEOUT)
    msg = flow.request if stage == "request" else flow.response
    snap = {
        "id": bid, "stage": stage, "ts": round(time.time(), 3), "timeout": tmo,
        "method": flow.request.method, "url": flow.request.url,
        "path": flow.request.path, "rule": rule.get("id") or rule.get("path"),
        "headers": dict(msg.headers), "body": _body_text(msg)[0],
    }
    _write_json(os.path.join(BREAKS, bid + ".json"), snap)
    d = await _wait_decision(bid, tmo)
    _unlink(os.path.join(BREAKS, bid + ".json"))
    _unlink(os.path.join(DECISIONS, bid + ".json"))

    changed: list[str] = []
    meta = {"rule": snap["rule"],
            "break": {"id": bid, "stage": stage, "action": d.get("action", "release"),
                      "timeout": bool(d.get("timeout"))}}
    if d.get("action") == "mock":
        status = int(d.get("mock_status") or 200)
        body = str(d.get("mock_body") or "")
        if stage == "request":
            flow.response = http.Response.make(
                status, body.encode(),
                {"content-type": d.get("mock_content_type") or "application/json"})
        else:
            flow.response.status_code = status
            flow.response.set_text(body)
        meta["break"]["action"] = "mock"
        meta["break"]["changed"] = ["mock<response>"]
    else:
        spec = {k: d.get(k) for k in ("where", "set", "remove", "headers") if d.get(k) is not None}
        if d.get("body") is not None:
            spec["body"] = d["body"]
        _apply_spec(msg, spec, changed)
        meta["break"]["changed"] = changed
    meta["changed"] = changed          # 断点里的编辑也进 flows 的 rewritten，便于回看
    _state["pending"][flow.id] = meta
    return meta


def _append(rec: dict) -> None:
    os.makedirs(DIR, mode=0o700, exist_ok=True)
    fd = os.open(FLOWS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    # backslashreplace 兜底：即使还有孤立代理字符，也写成 \udcXX 而不是抛异常丢记录
    with os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _maybe_rotate() -> None:
    _state["seen"] += 1
    if _state["seen"] % 200:
        return
    try:
        if os.path.getsize(FLOWS) > MAX_FILE:
            os.replace(FLOWS, FLOWS + ".1")
    except OSError:
        pass


def _record(flow: http.HTTPFlow) -> None:
    req = flow.request
    resp = flow.response
    meta = _state["pending"].pop(flow.id, {})
    req_body, req_trunc = _body_text(req)
    resp_body, resp_trunc = (None, False)
    status = None
    ms = None
    if resp is not None:
        resp_body, resp_trunc = _body_text(resp)
        status = resp.status_code
        try:
            ms = round((resp.timestamp_end - req.timestamp_start) * 1000)
        except Exception:  # noqa: BLE001
            ms = None
    rec = {
        "id": flow.id,
        "ts": round(req.timestamp_start or time.time(), 3),
        "method": req.method,
        "url": req.url,
        "host": req.pretty_host,
        "path": req.path,
        "status": status,
        "ms": ms,
        "req_headers": dict(req.headers),
        "req_body": req_body,
        "req_truncated": req_trunc,
        "resp_headers": dict(resp.headers) if resp is not None else None,
        "resp_body": resp_body,
        "resp_truncated": resp_trunc,
        "error": None if resp is not None else (flow.error.msg if flow.error else "no response"),
        "rule": meta.get("rule"),
        "rewritten": meta.get("changed") or [],
        "break": meta.get("break"),
    }
    try:
        _append(rec)
    except (OSError, UnicodeError):
        pass


class Capture:
    async def request(self, flow: http.HTTPFlow) -> None:
        _maybe_rotate()
        for rule in _rules():
            if not _match(rule, flow):
                continue
            if rule.get("break") == "request":
                await _hold(flow, rule, "request")
            else:
                changed: list[str] = []
                delay = float(rule.get("delay") or 0)
                if delay > 0:
                    await asyncio.sleep(delay)
                    changed.append(f"delay={delay:g}s")
                _apply_spec(flow.request, rule, changed)
                mock = rule.get("mock")
                if isinstance(mock, dict):
                    status = int(mock.get("status") or 200)
                    body = str(mock.get("body") or "")
                    flow.response = http.Response.make(
                        status, body.encode(),
                        {"content-type": mock.get("content_type") or "application/json"})
                    changed.append(f"mock<{status}>")
                if changed:
                    _state["pending"][flow.id] = {
                        "rule": rule.get("id") or rule.get("path"), "changed": changed}
            break  # 一条请求只应用第一条命中的规则

    async def response(self, flow: http.HTTPFlow) -> None:
        did_break = False
        for rule in _rules():
            if rule.get("break") != "response" or not _match(rule, flow):
                continue
            await _hold(flow, rule, "response")
            did_break = True
            break
        if not did_break:
            for rule in _rules():
                spec = rule.get("response")
                if not spec or rule.get("break") == "response" or not _match(rule, flow):
                    continue
                changed: list[str] = []
                _apply_spec(flow.response, dict(spec), changed)
                if changed:
                    _state["pending"][flow.id] = {
                        "rule": rule.get("id") or rule.get("path"), "changed": changed}
                break
        _record(flow)

    def error(self, flow: http.HTTPFlow) -> None:
        _record(flow)


addons = [Capture()]