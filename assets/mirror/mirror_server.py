#!/usr/bin/env python3.14
"""mirror_server.py — 双端实机投屏 + 远程操作的单端口网桥

    python3 mirror_server.py [--port 8899] [--host 127.0.0.1]

默认只监听 127.0.0.1：这台机器上能操作手机，网络上的其他机器不能。
要跨机访问，先用 SSH 端口转发或组网工具进来（见 README-mirror.md），
不要直接把 --host 改成 0.0.0.0 暴露到不可信网络——手机里是登录态账号。

为什么要有这一层：Appium 仍只听 127.0.0.1（不对外暴露），浏览器只跟这一个
端口说话。页面把点击换算成「图上的百分比」，由本进程按各端 window/rect 转成
设备坐标——iOS 截图是 3x 像素、坐标是点，直接传像素会点偏。

鉴权：所有 /api/* 需要请求头 X-K: <token>。token 存在 ~/.mirror/token，
首次运行自动生成（0600）。页面地址 http://127.0.0.1:8899/?k=<token>。
"""
import argparse
import base64
import collections
import getpass
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
STASH = HOME / ".mirror"
RUNTIME = Path("/private/tmp")
TOKEN_FILE = STASH / "token"
HERE = Path(__file__).resolve().parent

SIDES = {
    "ios": {"port": 4723, "sid": RUNTIME / "sid.txt", "label": "iPhone"},
    "android": {"port": 4724, "sid": RUNTIME / "sid_and.txt", "label": "Android"},
}
_rect = {}
TOKEN = ""

# 抓包数据由 app_capture.py（mitmdump addon）按端分开写：
#   ~/.mirror/capture/<side>/{flows.jsonl, rules.json, state.json, breaks/, decisions/}
# state.json 只在抓包会话运行期间存在；操作台只读 flows，写 rules/decisions。
CAPTURE_DIR = STASH / "capture"
CAPTURE_SIDES = ("android", "ios")
FLOW_WINDOW = 2 * 1024 * 1024   # 列表只回看文件尾部；文件可能几十 MB
SHOT_DIR = STASH / "shots"      # 操作台「📷」手动截图落盘目录
REC_DIR = STASH / "recordings"  # 操作台「⏺ 录制」落盘目录（MP4 存在电脑上）
BUGPACK_DIR = STASH / "bugpacks"  # 操作台「🐞 打包 Bug」证据包目录
PRESETS_FILE = STASH / "presets.json"  # 操作台快捷填充的常用数据（0600：测试账号/钱包地址）
LOG_MAX = 4000                  # 每端端侧日志的环形缓冲行数（只在内存里）


def cap_dir(side):
    return CAPTURE_DIR / side


def token():
    if not TOKEN_FILE.exists():
        STASH.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(secrets.token_urlsafe(18))
        os.chmod(TOKEN_FILE, 0o600)
    return TOKEN_FILE.read_text().strip()


def read_sid(side):
    try:
        return (SIDES[side]["sid"]).read_text().strip() or None
    except OSError:
        return None


def call(side, path, method="GET", body=None, timeout=30):
    """向该端 Appium 发请求，返回 (bytes, content-type)。"""
    url = f"http://127.0.0.1:{SIDES[side]['port']}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers.get("Content-Type", "")


def rect(side, refresh=False):
    """设备坐标空间（iOS=点，Android=像素）。60s 缓存。

    iOS 上有悬浮窗的 App（如 DoKit）会让 window/rect 回成悬浮窗大小（58x349），
    按它换算点按就整体错位；优先用 WDA 的 deviceScreenInfo 拿真实屏幕点尺寸。
    """
    c = _rect.get(side)
    if c and not refresh and (time.time() - c[0]) < 60:
        return c[1], c[2]
    s = read_sid(side)
    if not s:
        raise RuntimeError(f"没有会话 id（{SIDES[side]['sid']}）")
    if side == "ios":
        try:
            raw, _ = call(side, f"/session/{s}/execute/sync", method="POST",
                          body={"script": "mobile: deviceScreenInfo", "args": []}, timeout=15)
            size = (json.loads(raw).get("value") or {}).get("screenSize") or {}
            w, h = size.get("width"), size.get("height")
            if w and h:
                _rect[side] = (time.time(), w, h)
                return w, h
        except Exception:  # noqa: BLE001 - 老版本 WDA 没有这个接口就退回 window/rect
            pass
    raw, _ = call(side, f"/session/{s}/window/rect", timeout=15)
    v = json.loads(raw)["value"]
    _rect[side] = (time.time(), v["width"], v["height"])
    return v["width"], v["height"]


def _adb_png(timeout=5):
    """用 adb 直接抓一帧 PNG。

    Appium 的 /screenshot 在安卓上一次要一两秒，无线 adb 下更慢，操作台看着就像
    卡住不动；adb screencap 只要几百毫秒，而且不占 Appium 会话。
    """
    for attempt in (0, 1):
        cmd = [_adb_bin()]
        serial = _adb_serial()
        if serial:
            cmd += ["-s", serial]
        out = subprocess.run(cmd + ["exec-out", "screencap", "-p"],
                             capture_output=True, timeout=timeout)
        if out.returncode == 0 and out.stdout.startswith(b"\x89PNG"):
            return out.stdout
        err = (out.stderr or b"").decode("utf-8", "replace").strip()[:200]
        if attempt == 0:
            # 刚拔线 / 刚切无线时缓存里那个 serial 已经不在了：清掉重新解析再试一次
            _ADB_SERIAL.update(serial="", at=0.0)
            continue
        if "no devices" in err or "no emulators" in err or "not found" in err:
            # adb 那头的原话是 error: no devices/emulators found，对着它排查不了任何事，
            # 直接说人话：要么线没插、要么手机把无线调试的端口关了
            raise RuntimeError("手机没连上（USB 未插 / 无线调试端口已关）。"
                               "插回 USB 后跑 mirror_ctl.py wifi on")
        raise RuntimeError(err or "adb screencap 没拿到 PNG")
    raise RuntimeError("adb screencap 没拿到 PNG")


_ADB_SHOT = {"n": 0}
# 安卓抓帧的节流：页面每 0.7 秒来要一帧，无线上抓一次就要接近 1 秒。不加节制时
# 请求会越堆越多，几个 adb 进程同时抢同一条链路，越抢越慢，最后全部超时退到
# Appium —— 画面反而彻底没了。所以同一时刻只放一帧进去抓，其它请求直接拿最近
# 这一帧；失败时也留缓存，至少页面不会整块变黑。
_AND_SHOT_LOCK = threading.Lock()
_AND_SHOT_LAST = {"b": b"", "at": 0.0, "epoch": -1}
_AND_SHOT_FAIL = {"n": 0}                 # 连续失败次数，成功清零
_AND_SHOT_TTL = 4.0                       # 缓存最多给页面看几秒前的画面
_AND_SHOT_EPOCH = {"n": 0}                # 设备被操作一次加一：操作前的缓存帧不能当新画面给页面


def mark_input(side):
    """设备马上要被操作：下一帧必须重新抓。

    安卓抓一帧要一秒多，操作发生时很可能有一帧正在路上。那一帧是操作前的画面，
    直接拿去给页面看就等于「点了没反应」；这里记一笔，抓帧和取缓存时据此判断新旧。
    """
    if side == "android":
        _AND_SHOT_EPOCH["n"] += 1


try:                                  # 可选依赖：装了就压成 JPEG，没装照样能跑
    import io as _io
    from PIL import Image as _Image
except Exception:  # noqa: BLE001
    _io = None
    _Image = None


def _wire_format(b):
    """把一帧 PNG 转成适合走网络的样子。

    720x1600 的 PNG 一帧三百多 KB，无线上光传就要接近一秒；同样的画面转成 JPEG
    只有三分之一大小，帧率能翻一倍多，观感从一开始的「一卡一卡」变得连贯。
    页面用 <img src=blob> 显示，换成 JPEG 不用改前端。
    """
    if _Image is None:
        return b, "image/png"
    try:
        im = _Image.open(_io.BytesIO(b)).convert("RGB")
        out = _io.BytesIO()
        im.save(out, "JPEG", quality=72, optimize=True)
        return out.getvalue(), "image/jpeg"
    except Exception:  # noqa: BLE001 - 转不动就原样给 PNG，不影响能看
        return b, "image/png"


_SHOT_HITS = {"ios": 0, "android": 0, "_at": 0.0}


def _hit_shot(side, ua):
    """统计浏览器端的取帧请求，定期打一行；curl 之类不算。"""
    if not any(k in ua for k in ("Chrome", "Safari", "Firefox", "Edg")):
        return
    _SHOT_HITS[side] = _SHOT_HITS.get(side, 0) + 1
    now = time.time()
    if now - _SHOT_HITS["_at"] < 20:
        return
    _SHOT_HITS["_at"] = now
    print(f"[shot] 近 20 秒页面请求数 ios={_SHOT_HITS['ios']} android={_SHOT_HITS['android']}", flush=True)
    _SHOT_HITS["ios"] = _SHOT_HITS["android"] = 0


def _android_frame(s):
    """安卓取帧：adb 优先、Appium 兜底，串行执行。"""
    held = _AND_SHOT_LOCK.acquire(blocking=False)
    if not held:
        b = _AND_SHOT_LAST["b"]
        if (b and time.time() - _AND_SHOT_LAST["at"] < _AND_SHOT_TTL
                and _AND_SHOT_LAST.get("epoch", -1) >= _AND_SHOT_EPOCH["n"]):
            return b                      # 上一帧还在路上，先给最近的（且是操作之后的）
        held = _AND_SHOT_LOCK.acquire(timeout=10)
        if not held:
            raise RuntimeError("抓帧排队超时")
    try:
        start_epoch = _AND_SHOT_EPOCH["n"]
        try:
            b = _adb_png()
        except Exception as e:  # noqa: BLE001 - adb 抽风就退回 Appium，别让画面整个断掉
            print(f"[shot] android adb 抓帧失败：{type(e).__name__}: {e}", flush=True)
            raw, _ = call("android", f"/session/{s}/screenshot", timeout=12)
            b = base64.b64decode(json.loads(raw)["value"])
        _shot_fails.pop("android", None)
        _heal_until.pop("android", None)
        _AND_SHOT_LAST.update(b=b, at=time.time(), epoch=start_epoch)
        _AND_SHOT_FAIL["n"] = 0
        _ADB_SHOT["n"] += 1
        # 画面改走 adb 之后，Appium 会话挂了从画面上看不出来（只有点击才会报错），
        # 隔一阵拿它自己的轻量接口探一次活，挂了照旧触发自动重连。
        if _ADB_SHOT["n"] % 15 == 0:
            try:
                call("android", f"/session/{s}/window/rect", timeout=10)
                _shot_fails.pop("android", None)
            except Exception as e:  # noqa: BLE001
                note_shot_fail("android", f"{type(e).__name__}: {e}")
        return b
    except Exception as e:
        _AND_SHOT_FAIL["n"] += 1
        note_shot_fail("android", f"{type(e).__name__}: {e}")
        b = _AND_SHOT_LAST["b"]
        # 偶尔掉一帧拿旧画面顶一下；连着几帧都失败就是真断了，这时候必须把错误
        # 交给页面亮出来 —— 否则画面定在最后一帧，远程看着像「没投屏」，其实设备
        # 早就掉线了。
        if _AND_SHOT_FAIL["n"] < 3 and b and time.time() - _AND_SHOT_LAST["at"] < _AND_SHOT_TTL:
            return b
        raise
    finally:
        _AND_SHOT_LOCK.release()


def shot_png(side):
    """取一帧 PNG；没有会话时抛 RuntimeError。

    抓帧也是会话的健康探针：连续失败会触发后台自动重连（见 note_shot_fail）。
    """
    s = read_sid(side)
    if not s:
        note_shot_fail(side, "没有会话 id")
        raise RuntimeError("没有会话 id")
    if side == "android":
        return _android_frame(s)
    try:
        raw, _ = call(side, f"/session/{s}/screenshot", timeout=40)
    except Exception as e:
        note_shot_fail(side, f"{type(e).__name__}: {e}")
        raise
    _shot_fails.pop(side, None)
    _heal_until.pop(side, None)
    return base64.b64decode(json.loads(raw)["value"])


def save_shot(side):
    """操作台「📷」：抓一帧存到 ~/.mirror/shots/<side>-<时间戳>.png，回路径给页面。"""
    b = shot_png(side)
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SHOT_DIR, 0o700)
    base = time.strftime("%Y%m%d-%H%M%S")
    p = SHOT_DIR / f"{side}-{base}.png"
    n = 2
    while p.exists():                      # 同一秒连点两张不互相覆盖
        p = SHOT_DIR / f"{side}-{base}-{n}.png"
        n += 1
    p.write_bytes(b)
    os.chmod(p, 0o600)
    return {"ok": True, "side": side, "path": str(p), "bytes": len(b),
            "copied": _clip_copy(p, image=True)}


def _actions(side, steps):
    s = read_sid(side)
    if not s:
        raise RuntimeError("没有会话 id")
    return call(side, f"/session/{s}/actions", "POST", {"actions": steps}, 40)


def _finger(seq):
    return {"type": "pointer", "id": "finger1",
            "parameters": {"pointerType": "touch"}, "actions": seq}


def tap(side, fx, fy):
    mark_input(side)
    _FOCUS_CACHE.pop(side, None)
    w, h = rect(side)
    x, y = round(fx * w), round(fy * h)
    _actions(side, [_finger([
        {"type": "pointerMove", "duration": 0, "origin": "viewport", "x": x, "y": y},
        {"type": "pointerDown", "button": 0},
        {"type": "pause", "duration": 80},
        {"type": "pointerUp", "button": 0},
    ])])
    return {"x": x, "y": y}


def swipe(side, fx1, fy1, fx2, fy2, ms=300):
    mark_input(side)
    _FOCUS_CACHE.pop(side, None)
    w, h = rect(side)
    x1, y1, x2, y2 = round(fx1 * w), round(fy1 * h), round(fx2 * w), round(fy2 * h)
    ms = max(80, min(int(ms), 1500))
    _actions(side, [_finger([
        {"type": "pointerMove", "duration": 0, "origin": "viewport", "x": x1, "y": y1},
        {"type": "pointerDown", "button": 0},
        {"type": "pointerMove", "duration": ms, "origin": "viewport", "x": x2, "y": y2},
        {"type": "pointerUp", "button": 0},
    ])])
    return {"from": [x1, y1], "to": [x2, y2], "ms": ms}


_W3C_ELEMENT = "element-6066-11e4-a52e-4f735466cecf"
# 各端「能接收键盘输入的控件类型」特征（小写包含匹配）。WebView 不算：App 内的 H5
# 输入框在原生层仍是 WebView，但系统焦点确实在它里面，打字照样能进去——所以
# WebView 也放行，只是把「可能在网页里」的信息原样带回去，别让人以为探针说没焦点。
_INPUT_HINTS = {
    "ios": ("textfield", "textview", "searchfield", "securetextfield"),
    "android": ("edittext", "webview", "textinput"),
}
_INPUT_UNKNOWN = {"known": False, "input": False, "type": ""}
# 探针结果缓存（1.2 秒）：键盘直通是串行 flush，连着打字时每次都跑一遍会拖慢输入；
# 点按/滑动会换焦点，所以 tap/swipe 会主动清掉缓存。
_FOCUS_CACHE = {}


def _focus_hint(side, fp):
    t = fp.get("type") or ""
    who = "另一端" if side else "该端"
    return (f"{who}焦点不在输入框上（当前焦点：{t or '非输入控件'}），"
            "这次输入不会进到任何框里——先在设备上点一下要输入的框再打")


def focus_probe(side, fresh=False):
    """探一下当前焦点是不是落在能打字的输入框上。

    为什么需要：Appium 的 keys / mobile: type 在没有焦点时**静默成功**——接口回
    200，输入框里什么都没进去。双端同步开着时表现就是「一端打了字，另一端毫无
    反应」，页面上却显示成功，很容易误判成同步坏了。

    返回 {known, input, type}。探不到（老 WDA 没有 element/active、请求超时、元素
    读不到类型）一律 known=False，按「不知道」处理，绝不能因为探针本身不可靠而把
    正常打字挡下来——所以调用方只在 known=True 且 input=False 时给提示，不阻断。
    """
    c = _FOCUS_CACHE.get(side)
    if c and not fresh and time.time() - c[0] < 1.2:
        return c[1]
    fp = _focus_probe_now(side)
    _FOCUS_CACHE[side] = (time.time(), fp)
    return fp


def _focus_probe_now(side):
    s = read_sid(side)
    if not s:
        return dict(_INPUT_UNKNOWN)
    try:
        raw, _ = call(side, f"/session/{s}/element/active", timeout=8)
        val = (json.loads(raw) or {}).get("value")
    except urllib.error.HTTPError as e:
        # 没有活动元素时 WDA / uiautomator2 都回 404 no such element
        return {"known": e.code == 404, "input": False, "type": ""}
    except Exception:  # noqa: BLE001 - 超时/解析失败都按未知
        return dict(_INPUT_UNKNOWN)
    if not isinstance(val, dict):
        return {"known": True, "input": False, "type": ""}
    eid = val.get(_W3C_ELEMENT) or val.get("ELEMENT")
    if not eid:
        return {"known": True, "input": False, "type": ""}
    attr = "className" if side == "android" else "type"
    try:
        raw, _ = call(side, f"/session/{s}/element/{eid}/attribute/{attr}", timeout=8)
        t = str((json.loads(raw) or {}).get("value") or "")
    except Exception:  # noqa: BLE001 - 元素在、但读不到类型：按可输入放行
        return {"known": True, "input": True, "type": ""}
    low = t.lower()
    return {"known": True, "input": any(h in low for h in _INPUT_HINTS[side]), "type": t}


def keys(side, text):
    """往当前焦点输入框打字。返回值带上 focus 探针结果，页面据此提示。"""
    mark_input(side)
    s = read_sid(side)
    if not s:
        raise RuntimeError("没有会话 id")
    fp = focus_probe(side)
    if side == "ios":
        raw = call(side, f"/session/{s}/keys", "POST",
                   {"value": [text], "text": text}, 30)[0]
    else:
        raw = call(side, f"/session/{s}/execute/sync", "POST",
                   {"script": "mobile: type", "args": [{"text": text}]}, 30)[0]
    return {"focus": fp, "raw": raw}


def get_clipboard(side):
    """读设备剪贴板。iOS 真机的 WDA 只能读模拟器，真机直接报错。"""
    if side == "ios":
        raise RuntimeError("iOS 真机不支持读剪贴板（WDA: only on Simulator）")
    s = read_sid(side)
    if not s:
        raise RuntimeError("没有会话 id")
    raw, _ = call(side, f"/session/{s}/execute/sync", "POST",
                  {"script": "mobile: getClipboard", "args": [{"contentType": "plaintext"}]}, 20)
    v = json.loads(raw).get("value")
    if not isinstance(v, str):
        raise RuntimeError(f"剪贴板返回异常：{v}")
    try:
        return base64.b64decode(v).decode("utf-8")
    except Exception:  # noqa: BLE001 - 个别实现直接回原文
        return v


def set_clipboard(side, text):
    """写设备剪贴板。Android 的 content 必须是 base64。"""
    if side == "ios":
        raise RuntimeError("iOS 真机不支持写剪贴板（WDA: only on Simulator）")
    s = read_sid(side)
    if not s:
        raise RuntimeError("没有会话 id")
    call(side, f"/session/{s}/execute/sync", "POST",
         {"script": "mobile: setClipboard", "args": [{
             "content": base64.b64encode(text.encode()).decode(),
             "contentType": "plaintext", "label": "mirror"}]}, 20)


# ---------- 常用测试数据（快捷填充面板） ----------
# 存在 ~/.mirror/presets.json（0600）：里面常是测试账号、长钱包地址这类能直接用的
# 数据，不进仓库、不进日志。条目形状 {label, text}，也接受纯字符串。
PRESETS_MAX = 80
_PRESET_TEXT_MAX = 4000


def _preset_clean(it):
    if isinstance(it, str):
        it = {"text": it}
    if not isinstance(it, dict):
        return None
    text = it.get("text")
    if not isinstance(text, str) or not text or len(text) > _PRESET_TEXT_MAX:
        return None
    label = it.get("label")
    if not isinstance(label, str) or not label.strip():
        label = text.replace("\n", " ")
    return {"label": label.strip()[:60], "text": text}


def load_presets():
    try:
        d = json.loads(PRESETS_FILE.read_text())
    except Exception:  # noqa: BLE001 - 没文件/坏文件都当空列表
        return []
    items = d.get("items") if isinstance(d, dict) else d
    out = []
    for it in items or []:
        p = _preset_clean(it)
        if p and p not in out:
            out.append(p)
    return out[:PRESETS_MAX]


def save_presets(items):
    clean = []
    for it in items or []:
        p = _preset_clean(it)
        if p and p not in clean:
            clean.append(p)
    clean = clean[:PRESETS_MAX]
    STASH.mkdir(parents=True, exist_ok=True)
    tmp = PRESETS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"items": clean}, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)                 # 先落临时文件再原子替换，读不到半截
    tmp.replace(PRESETS_FILE)
    return clean


# ---------- 一键清状态 / 重启 App ----------
def clear_app_state(side, mode="clear"):
    """重启 App，或清掉它的本地数据（Cookie / LocalStorage / 缓存）。

    安卓：`pm clear` 把 App 私有数据整个抹掉（等同卸载重装，登录态也一起没），
    随后重新拉起。这是这台机器上唯一能碰到 WebView 存储的通道——QA 包不可调试，
    run-as 用不了，按目录删 app_webview 走不通。

    iOS：真机没有等价通道（DoKit 浮层不在 App 可访问层、WDA 碰不到沙盒数据），
    只能重启 App；彻底重置要人工删了重装。这里如实报错让页面给出指引，而不是
    假装清过了。
    """
    env = read_mirror_env()
    bundle = env.get("MIRROR_IOS_BUNDLE") or "com.example.app"
    if side == "ios":
        s = read_sid(side)
        if not s:
            raise RuntimeError("没有会话 id")
        if mode != "restart":
            raise RuntimeError(
                "iOS 真机清不了 Cookie/LocalStorage：DoKit 浮层不可点、WDA 碰不到沙盒。"
                "轻量重置用「重启 App」；要彻底干净就长按图标删除，再从 TestFlight/Bitrise 重装")
        try:
            call(side, f"/session/{s}/execute/sync", "POST",
                 {"script": "mobile: terminateApp", "args": [{"bundleId": bundle}]}, 30)
        except Exception:  # noqa: BLE001 - 不在前台时 terminate 会报错，不影响后面拉起
            pass
        call(side, f"/session/{s}/execute/sync", "POST",
             {"script": "mobile: activateApp", "args": [{"bundleId": bundle}]}, 30)
        return {"ok": True, "side": side, "mode": mode, "bundle": bundle}

    pkg = env.get("MIRROR_AND_PACKAGE") or "com.example.app"
    act = env.get("MIRROR_AND_ACTIVITY") or ""
    if mode == "restart":
        _adb("shell", "am", "force-stop", pkg, timeout=20)
    else:
        _adb("shell", "pm", "clear", pkg, timeout=60)
    if act:
        _adb("shell", "am", "start", "-n", act, timeout=40)
    else:
        _adb("shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1", timeout=40)
    return {"ok": True, "side": side, "mode": mode, "package": pkg}


def _pbcopy_env():
    """pbcopy 受调用方 locale 影响：继承到 C locale 时写入中文会整段丢失（读回为空）。
    显式指定 UTF-8 locale，保证字节原样进剪贴板。服务可能被 launchd/精简环境拉起，
    不能指望外部 locale 正确。"""
    e = dict(os.environ)
    e["LC_CTYPE"] = "en_US.UTF-8"
    e["LANG"] = "en_US.UTF-8"
    return e


def _clip_copy(path, image=False):
    """把截图/录屏的成品放进 Mac 剪贴板，截完直接 Cmd+V 粘贴。

    PNG 走 `read as «class PNGf»`：粘进聊天/文档的是图片本身，不是路径文本；
    MP4 用 JXA 往 NSPasteboard 写 NSURL：Finder 里能粘出文件，Slack/Jira 等接受
    文件粘贴的输入框也能直接当附件。文件不能走 AppleScript 的 `set the clipboard
    to (POSIX file …)`——它给的是文件承诺，osascript 一退出就兑现不了，剪贴板会
    留空（截图那种已经读出数据的类型不受影响）。路径经 argv 传入，不拼进脚本。
    失败不抛——文件已经落盘，剪贴板只是顺手的加速器。
    """
    if image:
        q = str(path).replace('"', '\\"')
        argv = ["osascript", "-e", f'set the clipboard to (read (POSIX file "{q}") as «class PNGf»)']
    else:
        argv = ["osascript", "-l", "JavaScript", "-e",
                'function run(argv){ObjC.import("AppKit");'
                'const pb=$.NSPasteboard.generalPasteboard;pb.clearContents;'
                'return String(pb.writeObjects($.NSArray.arrayWithObject($.NSURL.fileURLWithPath(argv[0]))))}',
                str(path)]
    try:
        r = subprocess.run(argv, capture_output=True, timeout=10)
        return r.returncode == 0 and b"false" not in r.stdout.lower()
    except Exception:  # noqa: BLE001 - 剪贴板不可用不影响落盘
        return False


def _adb_bin():
    """找得到 adb 就行：服务可能被 launchd/精简环境拉起，PATH 不能指望。"""
    for c in (os.environ.get("ADB"), shutil.which("adb"),
              str(HOME / "Library" / "Android" / "sdk" / "platform-tools" / "adb"),
              "/opt/homebrew/bin/adb", "/usr/local/bin/adb"):
        if c and Path(c).exists():
            return str(c)
    return "adb"


_ADB_SERIAL = {"serial": "", "at": 0.0}
# 这些命令自己管设备列表，加 -s 反而没用
_ADB_GLOBAL_CMDS = {"devices", "connect", "disconnect", "start-server", "kill-server", "version"}


def _adb_serial():
    """多设备（USB + 无线同时连着）时裸 adb 会报 more than one device。
    优先用 mirror.env 里配的那个 —— 无线调试切过去后配的就是 ip:port —— 否则取第一台。"""
    now = time.time()
    if _ADB_SERIAL["serial"] and now - _ADB_SERIAL["at"] < 10:
        return _ADB_SERIAL["serial"]
    want = ""
    try:
        for line in (STASH / "mirror.env").read_text().splitlines():
            if line.startswith("MIRROR_UDID_AND="):
                want = line.split("=", 1)[1].strip()
    except OSError:
        pass
    def _devs():
        out = subprocess.run([_adb_bin(), "devices"], capture_output=True, text=True, timeout=8).stdout
        return [f[0] for f in (l.split() for l in out.splitlines()[1:]) if len(f) >= 2 and f[1] == "device"]

    serial = ""
    try:
        devs = _devs()
        if want and ":" in want and want not in devs:
            # 无线调试的 tcpip 监听很脆：adb server 一重启、手机息屏久了，连接就掉，
            # 设备列表会变空。这里自己先接一次，省得每帧都在「没有设备」上白跑。
            subprocess.run([_adb_bin(), "connect", want], capture_output=True, text=True, timeout=8)
            devs = _devs()
        serial = want if want and want in devs else (devs[0] if devs else "")
        # 同一台手机 USB 和无线都在线时优先走 USB：adb screencap 无线一帧要一秒多，
        # USB 只要两三百毫秒，操作台的跟手程度差好几倍。用 ro.serialno 认设备，
        # 避免把「另一台插着 USB 的手机」当成目标。
        if serial and ":" in serial:
            for d in devs:
                if ":" not in d and _serialno(d) and _serialno(d) == _serialno(serial):
                    serial = d
                    break
    except Exception:  # noqa: BLE001 - adb 抽风就当没设备，让调用方报错
        serial = ""
    _ADB_SERIAL.update(serial=serial, at=now)
    return serial


def _serialno(serial):
    """取设备的硬件序列号，用来判断两个 adb serial 是不是同一台手机。"""
    try:
        out = subprocess.run([_adb_bin(), "-s", serial, "shell", "getprop", "ro.serialno"],
                             capture_output=True, text=True, timeout=6)
        return out.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def _adb(*args, timeout=20):
    cmd = [_adb_bin()]
    if not (args and args[0] in _ADB_GLOBAL_CMDS):
        serial = _adb_serial()
        if serial:
            cmd += ["-s", serial]
    out = subprocess.run(cmd + list(args), capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip()[:300] or f"adb 退出码 {out.returncode}")
    return out.stdout


def _android_ime():
    """返回 (当前输入法 id, 软键盘是否显示, 是否有输入连接)。"""
    out = _adb("shell", "dumpsys", "input_method", timeout=12)
    m = re.search(r"mCurMethodId=(\S+)", out)
    conn = re.search(r"mServedInputConnectionWrapper=(?!null)\S+", out)
    return (m.group(1) if m else ""), ("mInputShown=true" in out), bool(conn)


def _user_ime():
    """设备自己的输入法（排除 Appium 两个无界面 IME）。"""
    for line in _adb("shell", "ime", "list", "-s", timeout=12).splitlines():
        line = line.strip()
        if line and not line.startswith("io.appium.settings"):
            return line
    return ""


def keyboard_busy():
    """Android 是否正处在「可能在打字」的状态，或已被 Appium 的无界面 IME 顶掉。

    Appium 读剪贴板（mobile: getClipboard）靠临时切到 io.appium.settings 的
    IME 实现，每 3s 轮询会把软键盘反复拆掉——用户点输入框时键盘刚起来就被切走，
    看起来就是「输入框不弹键盘」。软键盘正显示、或输入框有焦点（输入连接还在，
    键盘被手动收起时也算）就跳过同步；如果发现上一次切换没恢复，主动切回设备
    自己的输入法。
    """
    try:
        ime, shown, conn = _android_ime()
    except Exception:  # noqa: BLE001 - adb 不可用时退回老行为
        return False
    if ime.startswith("io.appium.settings"):
        try:
            good = _user_ime()
            if good:
                _adb("shell", "ime", "set", good, timeout=12)
                print(f"[clip-sync] 输入法被 Appium 占用，已切回 {good}", flush=True)
        except Exception:  # noqa: BLE001
            pass
        return True
    return shown or conn


def clip_sync_loop(interval):
    """把 Android 剪贴板的每次变化同步到 Mac 剪贴板（pbcopy）。只同步内容变化，不记录日志。

    首次成功读取只记基线、不推送：否则每次重启 mirror 都会把 Mac 上正在用的
    剪贴板内容冲成手机里的旧值。之后只在设备端内容发生变化时推送。
    已知边界：设备上重复复制同一段文本不会再触发（值没变，轮询看不出来）。
    """
    last = None
    while True:
        time.sleep(interval)
        if keyboard_busy():
            continue                      # 正在输入：不碰 IME，否则软键盘会被顶掉
        try:
            t = get_clipboard("android")
        except Exception:  # noqa: BLE001 - 会话重建期正常报错，下一轮再试
            continue
        if not t:                         # None 或空串：读失败/设备剪贴板被清空都算「没有值」
            continue                      # 空串绝不能 pbcopy——会把 Mac 上刚复制好的截图/录屏冲掉
        if last is None:                  # 基线：服务刚起来，先把当前值记住
            last = t
            continue
        if t != last:
            last = t
            try:
                subprocess.run(["pbcopy"], input=t.encode(), timeout=5, env=_pbcopy_env())
            except Exception:  # noqa: BLE001
                pass


def cleared_at(side):
    """操作台「清除」的时间戳。只影响列表展示，不动 flows.jsonl。"""
    try:
        return float((cap_dir(side) / "cleared_at").read_text().strip())
    except (OSError, ValueError):
        return 0.0


def capture_status(side):
    """该端抓包会话状态。state.json 只在 app_capture.py start..stop 之间存在。"""
    d = cap_dir(side)
    state = {}
    try:
        state = json.loads((d / "state.json").read_text())
    except (OSError, ValueError):
        state = {}
    flows = d / "flows.jsonl"
    try:
        rules = len(json.loads((d / "rules.json").read_text()).get("rules", []))
    except (OSError, ValueError):
        rules = 0
    return {
        "running": bool(state) and bool(state.get("pid")),
        "state": state,
        "flows_bytes": flows.stat().st_size if flows.exists() else 0,
        "rules": rules,
        "cleared_at": cleared_at(side),
    }


def load_rules(side):
    try:
        return json.loads((cap_dir(side) / "rules.json").read_text())
    except (OSError, ValueError):
        return {"rules": []}


def save_rules(side, data):
    d = cap_dir(side)
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    p = d / "rules.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def pending_breaks(side):
    """还没被决断的断点（addon 写在 breaks/<id>.json）。"""
    d = cap_dir(side) / "breaks"
    out = []
    if not d.is_dir():
        return out
    now = time.time()
    for f in sorted(d.glob("*.json")):
        try:
            r = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        r["remaining"] = max(0, round(r.get("ts", now) + r.get("timeout", 120) - now, 1))
        out.append(r)
    return out


def decide_break(side, bid, decision):
    d = cap_dir(side) / "decisions"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    p = d / f"{bid}.json"
    p.write_text(json.dumps(decision, ensure_ascii=False))
    os.chmod(p, 0o600)
    return p


# ---------- 屏幕录制：「⏺ 录制」把操作过程留成 MP4（文件落 ~/.mirror/recordings/） ----------
def _ffmpeg():
    for c in (os.environ.get("FFMPEG"), shutil.which("ffmpeg"),
              "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if c and Path(c).exists():
            return str(c)
    return "ffmpeg"


class _Rec:
    """一端一次录制。

    Android 优先用设备侧 screenrecord（流畅、含系统 UI），单段上限 180s，到点自动接下一段；
    有些 ROM（如华为 EMUI）不带 screenrecord，退回按 ~3fps 轮询 adb screencap 取帧。
    iOS 真机没有设备侧录屏接口，按 ~3fps 轮询 WDA 截图。取帧模式收尾都用 ffmpeg 合成。
    录制线程独立于页面：关掉操作台也继续录，直到点「⏹ 停止」。
    """

    def __init__(self, side, audio=False):
        self.side = side
        self.mode = "screenrecord" if side == "android" else "frames"
        self.started = time.time()
        self.stamp = time.strftime("%Y%m%d-%H%M%S")
        self._stop = threading.Event()
        self.tmp = Path(tempfile.mkdtemp(prefix=f"mirror-rec-{side}-"))
        self.segments = []
        self.times = []
        self.error = None
        self.want_audio = audio        # 是否要录麦克风（操作台的 🔊 开关，默认关）
        self.audio_on = False          # 麦克风是否真的录起来了
        self.audio_error = None
        self.audio_path = self.tmp / "audio.wav"
        self.audio_proc = None
        self.th = threading.Thread(target=self._run, name=f"rec-{side}", daemon=True)

    def start(self):
        if self.want_audio:
            self.audio_on = self._start_audio()
        self.th.start()
        return self

    def status(self):
        return {"side": self.side, "recording": True, "audio": self.audio_on,
                "seconds": round(time.time() - self.started, 1),
                "started_at": round(self.started, 3)}

    # 声音只有一条路：录 Mac 的麦克风（解说、手机外放都收）。手机内部音频在
    # adb/WDA 通道上拿不到（Android 10 没有系统音频源，iOS 走截图）。
    def _start_audio(self):
        """起一个 ffmpeg 持续录麦克风到 WAV。打不开（未授权/被占用）就退化成静音画面。"""
        try:
            self.audio_proc = subprocess.Popen(
                [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-f", "avfoundation",
                 "-i", ":0", "-ac", "1", "-ar", "44100", "-y", str(self.audio_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except Exception as e:  # noqa: BLE001 - 录不到声音不该让录制起不来
            self.audio_error = f"{type(e).__name__}: {e}"
            return False
        time.sleep(0.5)               # avfoundation 打开要一点时间；未授权/设备被占会立刻退出
        if self.audio_proc.poll() is not None:
            err = (self.audio_proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            self.audio_error = err[-200:] or "麦克风打不开（系统未授权麦克风或被占用）"
            self.audio_proc = None
            return False
        return True

    def _stop_audio(self):
        p = self.audio_proc
        self.audio_proc = None
        if not p:
            return
        try:
            p.send_signal(signal.SIGINT)   # 让 ffmpeg 正常收尾，WAV 头才写得完整
            p.wait(timeout=10)
        except Exception:  # noqa: BLE001
            p.kill()

    def _run(self):
        if self.side == "ios":
            self._run_frames(self._grab_ios)
            return
        try:
            found = _adb("shell", "command", "-v", "screenrecord", timeout=10).strip()
        except Exception:  # noqa: BLE001 - 探测失败就按没有处理
            found = ""
        if not found:
            self.mode = "frames"      # 没有 screenrecord 的 ROM：退到取帧
            self._run_frames(self._grab_adb)
            return
        self._run_android()

    def _run_android(self):
        idx = 0
        while not self._stop.is_set():
            dev = f"/sdcard/mirror-rec-{self.stamp}-{idx}.mp4"
            self.segments.append(dev)
            proc = subprocess.Popen(
                [_adb_bin(), "shell", "screenrecord", "--bit-rate", "8000000",
                 "--time-limit", "175", dev],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while proc.poll() is None and not self._stop.is_set():
                time.sleep(0.3)
            if proc.poll() is None:
                try:
                    _adb("shell", "pkill", "-INT", "screenrecord", timeout=10)
                except Exception:  # noqa: BLE001 - 个别 ROM 没有 pkill
                    proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            idx += 1

    def _grab_ios(self):
        return shot_png("ios")

    def _grab_adb(self):
        out = subprocess.run([_adb_bin(), "exec-out", "screencap", "-p"],
                             capture_output=True, timeout=15)
        if out.returncode != 0 or not out.stdout.startswith(b"\x89PNG"):
            err = (out.stderr or b"").decode("utf-8", "replace").strip()[:200]
            raise RuntimeError(err or "screencap 没回 PNG")
        return out.stdout

    def _run_frames(self, grab):
        idx = 0
        while not self._stop.is_set():
            t0 = time.time()
            try:
                b = grab()
            except Exception as e:  # noqa: BLE001 - 会话重建期重试
                self.error = f"{type(e).__name__}: {e}"
                if self._stop.wait(0.6):
                    break
                continue
            (self.tmp / f"f{idx:06d}.png").write_bytes(b)
            self.times.append(time.time())
            idx += 1
            left = 0.34 - (time.time() - t0)      # 约 3fps
            if left > 0 and self._stop.wait(left):
                break

    def _pull_segments(self):
        out = []
        for i, dev in enumerate(self.segments):
            dst = self.tmp / f"seg{i:02d}.mp4"
            try:
                subprocess.run([_adb_bin(), "pull", dev, str(dst)],
                               capture_output=True, timeout=180)
                if dst.exists() and dst.stat().st_size > 0:
                    out.append(dst)
            finally:
                try:
                    _adb("shell", "rm", "-f", dev, timeout=10)
                except Exception:  # noqa: BLE001
                    pass
        return out

    def _mux_audio(self, video, out):
        """把麦克风音轨混进视频：视频不重编码，音频比画面长就按画面截断。"""
        subprocess.run([_ffmpeg(), "-y", "-i", str(video), "-i", str(self.audio_path),
                        "-c:v", "copy", "-c:a", "aac", "-b:a", "96k",
                        "-shortest", "-movflags", "+faststart", str(out)],
                       capture_output=True, timeout=600, check=True)

    def _finish_android(self):
        if self.mode == "frames":
            return self._finish_frames()
        segs = self._pull_segments()
        if not segs:
            raise RuntimeError("没有录到内容（screenrecord 没产出文件）")
        out = _rec_path(self.side, self.stamp)
        if len(segs) == 1:
            if self.audio_on:
                self._mux_audio(segs[0], out)
            else:
                shutil.move(str(segs[0]), out)
            return out
        lst = self.tmp / "concat.txt"
        lst.write_text("".join(f"file '{p}'\n" for p in segs))
        video = self.tmp / "video.mp4" if self.audio_on else out
        subprocess.run([_ffmpeg(), "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                        "-c", "copy", "-movflags", "+faststart", str(video)],
                       capture_output=True, timeout=600, check=True)
        if self.audio_on:
            self._mux_audio(video, out)
        return out

    def _finish_frames(self):
        frames = sorted(self.tmp.glob("f*.png"))
        if not frames:
            raise RuntimeError("没有抓到帧")
        lines = []
        for i, f in enumerate(frames):
            dur = (self.times[i + 1] - self.times[i]) if i + 1 < len(self.times) else 0.34
            lines.append(f"file '{f}'\nduration {max(0.05, dur):.4f}")
        lines.append(f"file '{frames[-1]}'")
        lst = self.tmp / "frames.txt"
        lst.write_text("\n".join(lines) + "\n")
        out = _rec_path(self.side, self.stamp)
        cmd = [_ffmpeg(), "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
        if self.audio_on:
            cmd += ["-i", str(self.audio_path)]
        cmd += ["-fps_mode", "vfr", "-c:v", "libx264", "-pix_fmt", "yuv420p"]
        if self.audio_on:
            cmd += ["-c:a", "aac", "-b:a", "96k", "-shortest"]
        cmd += ["-movflags", "+faststart", str(out)]
        subprocess.run(cmd, capture_output=True, timeout=900, check=True)
        return out

    def stop_now(self):
        self._stop.set()
        self.th.join(timeout=300)
        self._stop_audio()
        if self.audio_on:
            # 音频进程挂了/没录到内容：退回静音成片，不因为声音让整段报废
            try:
                ok = self.audio_path.exists() and self.audio_path.stat().st_size > 1000
            except OSError:
                ok = False
            if not ok:
                self.audio_on = False
                self.audio_error = self.audio_error or "麦克风没有录到内容"
        secs = round(time.time() - self.started, 1)
        try:
            out = self._finish_android() if self.side == "android" else self._finish_frames()
            os.chmod(out, 0o600)
            shutil.rmtree(self.tmp, ignore_errors=True)
            return {"ok": True, "side": self.side, "path": str(out),
                    "bytes": out.stat().st_size, "seconds": secs, "audio": self.audio_on,
                    "copied": _clip_copy(out)}
        except Exception as e:  # noqa: BLE001 - 原样回给页面
            if isinstance(e, subprocess.CalledProcessError):
                err = (e.stderr or b"").decode("utf-8", "replace")[-400:]
                msg = f"ffmpeg 失败：{err.strip() or f'退出码 {e.returncode}'}"
            else:
                msg = f"{type(e).__name__}: {e}"
            return {"ok": False, "side": self.side, "seconds": secs,
                    "error": f"收尾失败：{msg}"}


def _rec_path(side, stamp):
    REC_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(REC_DIR, 0o700)
    p = REC_DIR / f"{side}-{stamp}.mp4"
    n = 2
    while p.exists():
        p = REC_DIR / f"{side}-{stamp}-{n}.mp4"
        n += 1
    return p


_rec = {}
_rec_lock = threading.Lock()


def rec_status(side):
    with _rec_lock:
        r = _rec.get(side)
    return r.status() if r else {"side": side, "recording": False}


def rec_start(side, audio=False):
    if side == "android":
        try:
            _adb("devices", timeout=10)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"adb 不可用：{type(e).__name__}: {e}"}
    if not read_sid(side):
        return {"ok": False, "error": "没有会话 id"}
    with _rec_lock:
        if side in _rec:
            return {"ok": False, "error": "这一端已经在录制"}
        r = _rec[side] = _Rec(side, audio=audio)
    r.start()
    out = {"ok": True, **r.status()}
    if r.want_audio and not r.audio_on:
        out["audio_error"] = r.audio_error      # 麦克风没起来：页面照录画面，提示一句
    return out


def rec_stop(side):
    with _rec_lock:
        r = _rec.pop(side, None)
    if not r:
        return {"ok": False, "error": "这一端没有在录制"}
    return r.stop_now()


# ---------- 端侧日志：Android logcat / iOS idevicesyslog ----------
# 每端一个按需启动的后台读取线程 + 内存环形缓冲；页面按 seq 增量拉取。
# 日志通道不依赖 Appium 会话：App 崩了、WDA 挂了照样能看，这正是它的价值。
# 不落盘（服务重启即清空）；bugpack 需要时会从缓冲/设备现取一份写进证据包。

def _which(name, *fallbacks):
    for c in (shutil.which(name), *fallbacks):
        if c and Path(c).exists():
            return str(c)
    return name


_IOS_UDID = {"v": "", "at": 0.0}


def _ios_udid():
    """iOS UDID：优先 mirror.env，其次 idevice_id -l（30s 缓存）。"""
    now = time.time()
    if _IOS_UDID["v"] and now - _IOS_UDID["at"] < 30:
        return _IOS_UDID["v"]
    v = read_mirror_env().get("MIRROR_UDID_IOS", "")
    if not v:
        try:
            out = subprocess.run([_which("idevice_id", "/opt/homebrew/bin/idevice_id"), "-l"],
                                 capture_output=True, text=True, timeout=10).stdout
            v = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        except Exception:                  # noqa: BLE001 - 没装 libimobiledevice 就当没有设备
            v = ""
    _IOS_UDID.update(v=v, at=now)
    return v


def app_bundle(side):
    env = read_mirror_env()
    if side == "ios":
        return env.get("MIRROR_IOS_BUNDLE") or "com.example.app"
    return env.get("MIRROR_AND_PACKAGE") or "com.example.app"


_AND_HDR = re.compile(r"^\d\d-\d\d\s+\d\d:\d\d:\d\d\.\d+\s+(\d+)\s+\d+\s+([VDIWEAFS])\s")
_IOS_HDR = re.compile(r"<(Notice|Info|Debug|Warning|Error|Critical|Fault)>")
# 行格式随 libimobiledevice 版本不同：新版是「时间 Proc[pid] <Level>: msg」，
# 老版中间还有主机名。主机名那一段必须可选，否则进程名永远解析成空、
# 「只看 App」形同虚设。
_IOS_PROC = re.compile(
    r"^\w{3}\s+\d+\s+\d\d:\d\d:\d\d(?:\.\d+)?\s+(?:\S+\s+)?([^\s\[]+)\[\d+\]")
_LEVEL_MAP = {"E": "E", "F": "E", "A": "E", "W": "W", "I": "I",
              "D": "D", "V": "D", "S": "D",
              "Error": "E", "Critical": "E", "Fault": "E", "Warning": "W",
              "Notice": "I", "Info": "I", "Debug": "D"}


def _classify(side, line, last):
    """解析一行日志的 (level, pid, proc)。没有行首头的续行（Java 堆栈）继承上一行级别。"""
    if side == "android":
        m = _AND_HDR.match(line)
        if m:
            return _LEVEL_MAP.get(m.group(2), "I"), int(m.group(1)), ""
        return last or "I", None, ""
    m = _IOS_HDR.search(line)
    lv = _LEVEL_MAP.get(m.group(1)) if m else None
    pm = _IOS_PROC.match(line)
    return lv or last or "I", None, (pm.group(1) if pm else "")


class _LogPump:
    """一端日志的读取线程 + 环形缓冲。start 幂等；读取进程退出后保留缓冲。"""

    def __init__(self, side):
        self.side = side
        self.lines = collections.deque(maxlen=LOG_MAX)
        self.lock = threading.Lock()
        self.seq = 0
        self.first = 0
        self.last_level = None
        self.proc = None
        self.thread = None
        self.error = None
        self.source = ""

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def add(self, line):
        line = line.rstrip("\r\n")
        if not line:
            return
        lv, pid, proc = _classify(self.side, line, self.last_level)
        self.last_level = lv
        with self.lock:
            self.seq += 1
            self.lines.append({"seq": self.seq, "ts": round(time.time(), 3),
                               "level": lv, "text": line[:2000], "pid": pid, "proc": proc})
            self.first = self.lines[0]["seq"]

    def tail(self, after=0, limit=600):
        with self.lock:
            rows = list(self.lines)
            seq, first = self.seq, self.first
        limit = max(1, min(int(limit), 2000))
        if after <= 0:                     # 首次加载：给尾部一段当上下文
            out = rows[-limit:]
            return {"lines": out, "seq": seq, "first": first,
                    "skipped": max(0, len(rows) - limit)}
        lost = max(0, first - 1 - after)   # 环形缓冲已经挤掉的
        out = [r for r in rows if r["seq"] > after]
        if len(out) > limit:
            lost += len(out) - limit
            out = out[-limit:]
        return {"lines": out, "seq": seq, "first": first, "skipped": lost}

    def start(self):
        if self.running():
            return self
        self.error = None
        if self.side == "android":
            adb = _adb_bin()
            serial = _adb_serial()
            if not serial:
                self.error = "没有找到 Android 设备（adb devices 为空）；插线或 mirror_ctl.py wifi on"
                return self
            self.source = f"adb logcat ({serial})"
            try:                           # 先把现有缓冲读一段，开面板就有上下文
                hist = subprocess.run([adb, *(["-s", serial] if serial else []),
                                       "logcat", "-d", "-v", "threadtime", "-t", "200"],
                                      capture_output=True, text=True, timeout=20).stdout
                for ln in hist.splitlines():
                    self.add(ln)
            except Exception:              # noqa: BLE001 - 历史拿不到不影响跟流
                pass
            argv = [adb, *(["-s", serial] if serial else []), "logcat", "-v", "threadtime"]
        else:
            udid = _ios_udid()
            if not udid:
                self.error = "没有找到 iOS 设备（idevice_id -l 为空）；插线并信任这台 Mac"
                return self
            self.source = f"idevicesyslog (-u {udid[:8]}…)"
            argv = [_which("idevicesyslog", "/opt/homebrew/bin/idevicesyslog"), "-u", udid]
        self.thread = threading.Thread(target=self._reader, args=(argv,),
                                       name=f"log-{self.side}", daemon=True)
        self.thread.start()
        return self

    def _reader(self, argv):
        try:
            p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, text=True, errors="replace", bufsize=1)
        except Exception as e:             # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
            return
        self.proc = p
        try:
            assert p.stdout is not None
            for line in p.stdout:
                self.add(line)
        except Exception as e:             # noqa: BLE001 - 进程被杀/管道断开都会走到这里
            self.error = f"{type(e).__name__}: {e}"
        finally:
            try:
                p.wait(timeout=3)
            except Exception:              # noqa: BLE001
                p.kill()
            if p.returncode not in (0, None) and not self.error:
                self.error = f"读取进程退出（码 {p.returncode}）"
            self.proc = None

    def stop(self):
        p = self.proc
        if p:
            try:
                p.terminate()
            except Exception:              # noqa: BLE001
                pass
            try:
                p.wait(timeout=5)
            except Exception:              # noqa: BLE001
                p.kill()
        if self.thread:
            self.thread.join(timeout=5)


_LOG_LOCK = threading.Lock()
_LOGS = {}


def _app_proc(side):
    """iOS 用来过滤「只看 App」的进程名（bundle 末段，如 com.example.app → app）。"""
    if side == "ios":
        return app_bundle("ios").split(".")[-1]
    return app_bundle("android")


def logs_start(side):
    with _LOG_LOCK:
        pump = _LOGS.get(side)
        if pump and pump.running():
            return {"ok": True, "running": True, "source": pump.source, "seq": pump.seq}
        if not pump:
            pump = _LOGS[side] = _LogPump(side)
    pump.start()                           # 历史 dump 可能要几秒，放到锁外
    return {"ok": not pump.error, "running": pump.running(), "source": pump.source,
            "seq": pump.seq, "error": pump.error}


def logs_stop(side):
    with _LOG_LOCK:
        pump = _LOGS.get(side)
    if pump:
        pump.stop()
    return {"ok": True, "running": False}


def logs_read(side, after=0, limit=600):
    with _LOG_LOCK:
        pump = _LOGS.get(side)
    if not pump:
        return {"running": False, "lines": [], "seq": 0, "first": 0,
                "app_proc": _app_proc(side), "error": None, "source": ""}
    out = pump.tail(after, limit)
    out.update(running=pump.running(), app_proc=_app_proc(side),
               error=pump.error, source=pump.source)
    return out


# ---------- 双端同步操作：「在一端点，另一端跟着点」 ----------
# 只镜像手势与文本输入，不镜像 home/back（两端语义不对称）。默认关闭：
# 同步会放大误操作，开关状态必须显眼。重放走各端自己的 tap()/swipe()/keys()，
# 不经过 HTTP 层，所以不会再次触发 fan-out 形成回环。
_SYNC = {"on": False, "delay": 150, "last": None}
_SYNC_LOCK = threading.Lock()
_SYNC_FILE = STASH / "sync.json"       # 开关要跨重启活着，否则看门狗一修复就变回关闭


def _sync_load():
    """恢复上次的同步开关。

    只在内存里的话，服务被看门狗重建一次开关就悄悄关掉了：用户以为还开着，
    操作时另一端口一动不动，排查半天才发现是开关被重置。
    """
    try:
        d = json.loads(_SYNC_FILE.read_text())
        _SYNC["on"] = bool(d.get("on"))
        _SYNC["delay"] = max(0, min(int(d.get("delay", 150)), 3000))
    except Exception:  # noqa: BLE001 - 没文件/坏文件都按默认（关闭）
        pass


def _sync_save():
    try:
        _SYNC_FILE.write_text(json.dumps({"on": _SYNC["on"], "delay": _SYNC["delay"]}))
    except OSError:
        pass


def sync_state():
    with _SYNC_LOCK:
        return {"on": _SYNC["on"], "delay": _SYNC["delay"], "last": _SYNC["last"]}


def sync_set(on, delay=None):
    with _SYNC_LOCK:
        _SYNC["on"] = bool(on)
        if delay is not None:
            try:
                _SYNC["delay"] = max(0, min(int(delay), 3000))
            except (TypeError, ValueError):
                pass
        _sync_save()
    return sync_state()


_sync_load()


def _sync_other(side):
    return "android" if side == "ios" else "ios"


def _sync_replay(other, action, kw, delay):
    if delay > 0:
        time.sleep(delay)
    rec = {"ts": round(time.time(), 3), "side": other, "action": action,
           "ok": True, "error": None}
    try:
        if action == "tap":
            tap(other, kw["fx"], kw["fy"])
        elif action == "swipe":
            swipe(other, kw["fx1"], kw["fy1"], kw["fx2"], kw["fy2"], kw.get("ms", 300))
        elif action == "keys":
            fp = keys(other, kw["text"])["focus"]
            # 另一端没焦点时 keys 会「成功但什么都没打」：记成失败，页面轮询会提示
            if fp.get("known") and not fp.get("input"):
                raise RuntimeError(_focus_hint("", fp))
    except Exception as e:                 # noqa: BLE001 - 重放失败只记账，不影响源端
        rec.update(ok=False, error=f"{type(e).__name__}: {e}")
    with _SYNC_LOCK:
        _SYNC["last"] = rec


def sync_fanout(src, action, kw):
    """源端动作成功后调用：同步开着就排一次后台重放。返回给页面看的摘要。"""
    with _SYNC_LOCK:
        if not _SYNC["on"]:
            return None
        delay = _SYNC["delay"] / 1000.0
    other = _sync_other(src)
    if not read_sid(other):
        with _SYNC_LOCK:
            _SYNC["last"] = {"ts": round(time.time(), 3), "side": other, "action": action,
                             "ok": False, "error": "另一端没有会话，未同步"}
        return {"side": other, "scheduled": False, "error": "另一端没有会话"}
    threading.Thread(target=_sync_replay, args=(other, action, kw, delay), daemon=True).start()
    return {"side": other, "scheduled": True, "delay_ms": round(delay * 1000)}


# ---------- Deep Link / scheme 触发器 ----------
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")


def deeplink(side, url):
    """在设备上打开一个 Deep Link / scheme。两端机制不同，返回原生命令输出便于排查。"""
    url = (url or "").strip()
    if not url:
        raise ValueError("url 为空")
    if len(url) > 2000:
        raise ValueError("url 太长（>2000 字符）")
    if not _SCHEME_RE.match(url):
        raise ValueError("需要带 scheme 的完整地址，例如 example://home")
    if side == "android":
        out = _adb("shell", "am", "start", "-W", "-a", "android.intent.action.VIEW", "-d", url,
                   timeout=25).strip()
        err = ""
        for pat in (r"Error:.*", r"Exception.*", r"Warning: Activity not started.*"):
            m = re.search(pat, out)
            if m:
                err = m.group(0)[:300]
                break
        return {"ok": not err, "side": side, "url": url, "output": (err or out)[-600:]}
    s = read_sid(side)
    if not s:
        raise RuntimeError("没有会话 id（iOS deepLink 走 WDA，需要会话活着）")
    raw, _ = call(side, f"/session/{s}/execute/sync", "POST",
                  {"script": "mobile: deepLink",
                   "args": [{"url": url, "bundleId": app_bundle("ios")}]}, 30)
    v = json.loads(raw).get("value")
    return {"ok": True, "side": side, "url": url, "output": str(v)[:300]}


# ---------- 一键打包 Bug 证据 ----------
# 页面上的「🐞 打包 Bug」把现场收成一个目录：双端截图、机型/系统/App 版本、
# 最近日志、最近 N 分钟的接口流量、以及人填的复现描述；再给一段可以直接
# 交给 Claude 的提示词。真正建 Jira 单不在这里做（浏览器里没有 Jira 凭据，
# 而且「缺陷先确认再建单」是既定流程）。
def _w(p, data):
    if isinstance(data, str):
        data = data.encode()
    p.write_bytes(data)
    os.chmod(p, 0o600)
    return {"name": p.name, "bytes": p.stat().st_size}


def _run_text(argv, timeout=15):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception:                      # noqa: BLE001 - 取不到的字段留空
        return ""


def _ios_app_version(udid, bundle):
    """从 devicectl 的应用列表里找 App 版本。慢（几秒到几十秒），失败就空着。"""
    if not udid:
        return ""
    tmp = Path(tempfile.mkdtemp(prefix="mirror-apps-")) / "apps.json"
    try:
        subprocess.run(["xcrun", "devicectl", "device", "info", "apps",
                        "--device", udid, "--json-output", str(tmp)],
                       capture_output=True, timeout=45)
        data = json.loads(tmp.read_text())
        stack = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if cur.get("bundleIdentifier") == bundle:
                    # devicectl 里 version = 市场版本（7.44.10），bundleVersion = 构建号
                    # （3882）。缺陷单上要的是市场版本，构建号跟在括号里做区分。
                    ver = next((str(cur[k]) for k in ("version", "shortVersion",
                                                     "CFBundleShortVersionString")
                                if cur.get(k)), "")
                    build = str(cur.get("bundleVersion") or cur.get("CFBundleVersion") or "")
                    return f"{ver} ({build})" if ver and build else (ver or build)
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
    except Exception:                      # noqa: BLE001
        return ""
    finally:
        shutil.rmtree(tmp.parent, ignore_errors=True)
    return ""


def device_info(side):
    """机型 / 系统版本 / App 版本——缺陷单的固定三件套。"""
    pkg = app_bundle(side)
    if side == "android":
        def g(*a, t=12):
            try:
                return _adb("shell", *a, timeout=t).strip()
            except Exception:              # noqa: BLE001
                return ""
        m = re.search(r"versionName=(\S+)", g("dumpsys", "package", pkg))
        return {"platform": "Android",
                "model": g("getprop", "ro.product.model") or "unknown",
                "os_version": g("getprop", "ro.build.version.release") or "unknown",
                "api_level": g("getprop", "ro.build.version.sdk"),
                "serial": _adb_serial(),
                "app_id": pkg,
                "app_version": m.group(1) if m else ""}
    udid = _ios_udid()
    idev = _which("ideviceinfo", "/opt/homebrew/bin/ideviceinfo")

    def k(key):
        return _run_text([idev, "-u", udid, "-k", key], 12) if udid else ""

    return {"platform": "iOS",
            "model": k("ProductType") or "unknown",
            "os_version": k("ProductVersion") or "unknown",
            "udid": udid,
            "app_id": pkg,
            "app_version": _ios_app_version(udid, pkg)}


def _syslog_once(max_lines=2000, secs=2.5):
    """idevicesyslog 只能实时流、没有历史；日志面板没开时现抓一小段。"""
    udid = _ios_udid()
    if not udid:
        return "（没有找到 iOS 设备，未采集 syslog）"
    argv = [_which("idevicesyslog", "/opt/homebrew/bin/idevicesyslog"), "-u", udid]
    try:
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, text=True, errors="replace")
    except Exception as e:                 # noqa: BLE001
        return f"（idevicesyslog 启动失败：{e}）"
    out = []
    end = time.time() + secs
    try:
        while time.time() < end and len(out) < max_lines:
            line = p.stdout.readline()
            if not line:
                break
            out.append(line.rstrip("\n"))
    except Exception as e:                 # noqa: BLE001
        out.append(f"（读取中断：{e}）")
    finally:
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:                  # noqa: BLE001
            p.kill()
    return "\n".join(out) or f"（{secs:g} 秒内没有 syslog 输出）"


def collect_logs_text(side, max_lines=2500, since=0):
    """优先用日志面板的环形缓冲；没开面板就现取一段（Android 能读历史，iOS 只能抓当下）。

    since（epoch 秒）非 0 时按时间窗过滤环形缓冲——证据包的 minutes 写的是「最近 N
    分钟」，不能把面板开了几小时的缓冲整段塞进去。
    """
    with _LOG_LOCK:
        pump = _LOGS.get(side)
    if pump and pump.running():
        with pump.lock:
            rows = list(pump.lines)
        if since:
            rows = [r for r in rows if r["ts"] >= since]
        return "\n".join(r["text"] for r in rows[-max_lines:])
    if side == "android":
        try:
            return _adb("logcat", "-d", "-v", "threadtime", "-t", str(max_lines), timeout=30)
        except Exception as e:             # noqa: BLE001
            return f"（读取 logcat 失败：{e}）"
    return _syslog_once(max_lines)


def make_bugpack(body):
    """收一个证据包到 ~/.mirror/bugpacks/<时间戳>/，返文件清单、manifest 和给 Claude 的提示词。"""
    body = body or {}
    ts = time.time()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))
    try:
        minutes = max(1, min(int(body.get("minutes") or 10), 120))
    except (TypeError, ValueError):
        minutes = 10
    BUGPACK_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(BUGPACK_DIR, 0o700)
    d = BUGPACK_DIR / stamp
    n = 2
    while d.exists():
        d = BUGPACK_DIR / f"{stamp}-{n}"
        n += 1
    d.mkdir(parents=True)
    os.chmod(d, 0o700)

    notes = {k: str(body.get(k) or "").strip()[:4000]
             for k in ("title", "steps", "expected", "actual")}
    since = ts - minutes * 60
    files, devices, shots, flow_stats = [], {}, {}, {}
    for side in ("ios", "android"):
        try:
            shots[side] = _w(d / f"{side}.png", shot_png(side))
            files.append(shots[side])
        except Exception as e:             # noqa: BLE001 - 一端截不到不影响另一端
            shots[side] = {"error": f"{type(e).__name__}: {e}"}
        try:
            devices[side] = device_info(side)
        except Exception as e:             # noqa: BLE001
            devices[side] = {"error": f"{type(e).__name__}: {e}"}
        try:
            txt = collect_logs_text(side, since=since)
            files.append(_w(d / f"logs-{side}.txt", txt))
            flow_stats.setdefault(side, {})["log_lines"] = len(txt.splitlines())
        except Exception as e:             # noqa: BLE001
            flow_stats.setdefault(side, {})["log_error"] = f"{type(e).__name__}: {e}"
        try:
            rows = read_flows(side, limit=300, since=since, api_only=True)
            recs = []
            for r in rows:
                try:
                    recs.append(flow_at(side, r["off"]))
                except Exception:          # noqa: BLE001 - 文件轮转时跳过
                    continue
            files.append(_w(d / f"flows-{side}.json",
                            json.dumps(recs, ensure_ascii=False, indent=1)))
            flow_stats.setdefault(side, {})["flows"] = len(recs)
        except Exception as e:             # noqa: BLE001
            flow_stats.setdefault(side, {})["flows_error"] = f"{type(e).__name__}: {e}"

    dev_lines = []
    for side, info in devices.items():
        if info.get("error"):
            dev_lines.append(f"- {SIDES[side]['label']}：读取失败（{info['error']}）")
            continue
        dev_lines.append(f"- {SIDES[side]['label']}：{info.get('model')} / "
                         f"{info.get('os_version')} / {info.get('app_id')} "
                         f"{info.get('app_version') or '(版本未知)'}")

    manifest = {
        "ts": round(ts, 3),
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
        "machine": platform.platform(),
        "minutes": minutes,
        "notes": notes,
        "devices": devices,
        "screenshots": shots,
        "logs_and_flows": flow_stats,
        "sessions": {s: read_sid(s) for s in SIDES},
        "warning": "含登录态日志与抓包数据（可能有 Authorization/Cookie），仅限内部流转，用完删除",
    }

    md = [f"# {notes['title'] or '未命名问题'}", "",
          f"- 时间：{manifest['time']}（Mac 本地）", *dev_lines, ""]
    md += ["## 复现步骤", notes["steps"] or "（未填写）", "",
           "## 预期", notes["expected"] or "（未填写）", "",
           "## 实际", notes["actual"] or "（未填写）", "",
           "## 附件",
           "- 截图：ios.png / android.png",
           f"- 日志：logs-ios.txt / logs-android.txt（最近 {minutes} 分钟；"
           "日志面板未运行时取的是当下片段）",
           f"- 接口流量：flows-ios.json / flows-android.json（最近 {minutes} 分钟，仅接口；"
           "含请求/响应体，单条 body 抓包时截断到 16KB）",
           "",
           "> ⚠ 日志与抓包可能含登录态/用户数据，仅限内部流转，用完删除。"]
    files.append(_w(d / "notes.md", "\n".join(md) + "\n"))

    prompt = ("我打包了一个 Bug 证据包（mobile-qa-console 操作台生成）：\n"
              f"{d}\n\n"
              "请先读 manifest.json / notes.md，再按需要看 logs-*.txt、flows-*.json、*.png。\n"
              "基于这些材料整理成缺陷单（Sub-bug）草稿：标题、复现步骤、预期、实际、影响范围；"
              "先把草稿给我逐条确认，确认后再建 Jira 单，并按团队口径处理"
              "（Sub-bug、负责人按端、ADF 字段）。附件图片在目录里，可按需上传或改为链接。\n")
    if notes["title"]:
        prompt += f"\n标题：{notes['title']}\n"
    files.append(_w(d / "claude-prompt.md", prompt))
    files.append(_w(d / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2)))
    return {"ok": True, "path": str(d), "dir": d.name, "files": files,
            "manifest": manifest, "prompt": prompt}


def reveal_path(path):
    """在 Finder 里打开证据包目录。只允许 bugpacks 下的路径。"""
    p = Path(path or "").expanduser().resolve()
    root = BUGPACK_DIR.resolve()
    if p != root and root not in p.parents:
        raise ValueError("只能打开 ~/.mirror/bugpacks 下的目录")
    if not p.is_dir():
        raise ValueError("目录不存在")
    subprocess.Popen(["open", str(p)])
    return {"ok": True, "path": str(p)}


# ---------- QA 工具面板：qa-tools 白名单脚本 ----------
# 只认这张表：id → 脚本 + 参数。参数以 argv 元素传给 subprocess，不经过 shell；
# 表外脚本、表外参数一律拒绝。资金类（safety=funds）照旧由脚本自己的资金闸门
# 兜底——本服务不替调用方设 WALLET_QA_ALLOW_FUNDS / CPN_QA_ALLOW_FUNDS，
# 在面板点一下运行默认就是退出码 4。要在面板里真跑，得由起服务的人在
# ~/.mirror/mirror.env 里显式放行，那是他自己的决定，不是页面的默认。
ENV_FILE = STASH / "mirror.env"
TOOL_SAFETY = {"read": "只读", "write": "写环境", "funds": "动真钱"}
TOOLS = [
    {
        "id": "deposit-credit",
        "name": "查入金是否上账",
        "desc": "depositId 扫 asset_shard_0..2 × t_balance_flow_0..9，命中行原样打印；0 行 = 未上账",
        "script": "check_deposit_credit.py",
        "safety": "read",
        "timeout": 120,
        "args": [
            {"key": "deposit_id", "label": "入金单号", "pos": True, "required": True, "ph": "d_..."},
            {"key": "json", "label": "输出完整 JSON", "flag": "--json", "kind": "bool"},
        ],
    },
    {
        "id": "onchain-real",
        "name": "造真实链上入金",
        "desc": "源账号出金上链 → 目标账号入金地址；密码走 ONCHAIN_DEPOSIT_TARGET_PASS / ONCHAIN_DEPOSIT_SOURCE_PASS 环境变量",
        "script": "onchain_deposit.py",
        "sub": ["real"],
        "safety": "funds",
        "timeout": 600,
        "args": [
            {"key": "target_login", "label": "目标账号", "flag": "--target-login", "required": True, "ph": "xxx@example.com"},
            {"key": "target_device", "label": "目标 device", "flag": "--target-device", "required": True, "ph": "device_feature"},
            {"key": "source_login", "label": "源账号", "flag": "--source-login", "ph": "xxx@example.com"},
            {"key": "source_device", "label": "源 device", "flag": "--source-device", "ph": "device_feature"},
            {"key": "network", "label": "网络", "flag": "--network", "ph": "BSCTEST"},
            {"key": "coin", "label": "币种", "flag": "--coin", "ph": "USDT"},
            {"key": "amount", "label": "金额", "flag": "--amount", "kind": "select", "choices": ["0.001", "0.0005"]},
            {"key": "base_url", "label": "环境 host", "flag": "--base-url", "required": True, "ph": "https://api.example.com"},
            {"key": "no_withdraw", "label": "只等入账（不发起出金）", "flag": "--no-withdraw", "kind": "bool"},
            {"key": "webpay", "label": "webpay 出金", "flag": "--webpay", "kind": "bool"},
            {"key": "src_or_dest", "label": "VASP", "flag": "--src-or-dest", "ph": "Bybit"},
            {"key": "timeout", "label": "脚本超时秒", "flag": "--timeout", "ph": "600"},
        ],
    },
    {
        "id": "onchain-fake",
        "name": "假入金",
        "desc": "kafka = 构造 chain_deposit_msg 只打印不投递；capital-mock = 调 capital mock RPC。不建单、不加余额",
        "script": "onchain_deposit.py",
        "sub": ["fake"],
        "safety": "write",
        "timeout": 180,
        "args": [
            {"key": "kind", "label": "方式", "flag": "--kind", "required": True, "kind": "select", "choices": ["kafka", "capital-mock"], "default": "kafka"},
            {"key": "user_id", "label": "userId", "flag": "--user-id", "required": True, "ph": "入账用户 id（capital 分表键）"},
            {"key": "address", "label": "入金地址", "flag": "--address", "required": True, "ph": "0x..."},
            {"key": "address_tag", "label": "memo/tag", "flag": "--address-tag", "ph": "XRP 等网络需要"},
            {"key": "coin", "label": "币种", "flag": "--coin", "ph": "USDT"},
            {"key": "network", "label": "网络", "flag": "--network", "ph": "BSCTEST"},
            {"key": "amount", "label": "金额", "flag": "--amount", "ph": "0.001"},
            {"key": "biz_order_id", "label": "checkoutId", "flag": "--biz-order-id", "ph": "type=5 时必填"},
            {"key": "tx_id", "label": "tx hash", "flag": "--tx-id", "ph": "type=5 时必填；XRP 必须显式给"},
            {"key": "kafka_broker", "label": "kafka 地址", "flag": "--kafka-broker", "ph": "留空只打印 payload"},
        ],
    },
    {
        "id": "onchain-withdraw",
        "name": "单独造一笔出金",
        "desc": "C 端三步 MFA 出金；目标地址必须由需求方给出，脚本不替你选地址",
        "script": "onchain_deposit.py",
        "sub": ["withdraw"],
        "safety": "funds",
        "timeout": 300,
        "args": [
            {"key": "login", "label": "账号", "flag": "--login", "required": True, "ph": "xxx@example.com"},
            {"key": "device", "label": "device", "flag": "--device", "required": True, "ph": "device_feature"},
            {"key": "address", "label": "目标地址", "flag": "--address", "required": True, "ph": "需求方给的地址"},
            {"key": "base_url", "label": "环境 host", "flag": "--base-url", "required": True, "ph": "https://api.example.com"},
            {"key": "coin", "label": "币种", "flag": "--coin", "ph": "USDT"},
            {"key": "network", "label": "网络", "flag": "--network", "ph": "BSCTEST"},
            {"key": "amount", "label": "金额", "flag": "--amount", "kind": "select", "choices": ["0.001", "0.0005"]},
            {"key": "session_file", "label": "登录态文件", "flag": "--session-file", "ph": "/tmp/...-session.json"},
        ],
    },
    {
        "id": "onchain-real-one",
        "name": "一行式造真实入金",
        "desc": "onchain_deposit_real.py：源账号 / device 走默认，--base-url 落在 QA 域名内自动放行",
        "script": "onchain_deposit_real.py",
        "safety": "funds",
        "timeout": 600,
        "args": [
            {"key": "target_login", "label": "目标账号", "flag": "--target-login", "required": True, "ph": "xxx@example.com"},
            {"key": "source_login", "label": "源账号", "flag": "--source-login", "ph": "默认 xxx@example.com"},
            {"key": "source_device", "label": "源 device", "flag": "--source-device", "ph": "留空与目标共用"},
            {"key": "coin", "label": "币种", "flag": "--coin", "ph": "USDT"},
            {"key": "network", "label": "网络", "flag": "--network", "ph": "BSCTEST"},
            {"key": "amount", "label": "金额", "flag": "--amount", "kind": "select", "choices": ["0.001", "0.0005"]},
            {"key": "base_url", "label": "环境 host", "flag": "--base-url", "ph": "默认测试环境"},
            {"key": "dry_run", "label": "只回显不联网", "flag": "--dry-run", "kind": "bool"},
        ],
    },
    {
        "id": "snapshot-matrix",
        "name": "出金 MFA 快照矩阵",
        "desc": "WALLET_WITHDRAW / V2 一致性矩阵；默认 --dry-run 只打印用例，不造真实出金单",
        "script": "wallet_withdraw_snapshot_matrix.py",
        "safety": "write",
        "timeout": 900,
        "args": [
            {"key": "env", "label": "环境", "flag": "--env", "ph": "config.environments 的 key"},
            {"key": "account", "label": "账号下标", "flag": "--account", "ph": "0"},
            {"key": "event", "label": "eventType", "flag": "--event", "kind": "select", "choices": ["", "WALLET_WITHDRAW", "WALLET_WITHDRAW_V2"]},
            {"key": "groups", "label": "组", "flag": "--groups", "ph": "A,D,E"},
            {"key": "filter", "label": "cid 过滤", "flag": "--filter", "ph": "QUOTE"},
            {"key": "fiat_quote_null", "label": "QUOTE-NULL 期望", "flag": "--fiat-quote-null", "kind": "select", "choices": ["", "skip", "mismatch"]},
            {"key": "dry_run", "label": "只打印用例", "flag": "--dry-run", "kind": "bool"},
        ],
    },
]
TOOL_BY_ID = {t["id"]: t for t in TOOLS}


def read_mirror_env():
    """读 ~/.mirror/mirror.env（restart-mirror 用同一份）。只取 KEY=VALUE 行。"""
    out = {}
    try:
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def tools_dir():
    """qa-tools/scripts：MIRROR_QA_TOOLS（环境变量 / mirror.env）→ skill 源目录自探测。"""
    cands = [os.environ.get("MIRROR_QA_TOOLS"), read_mirror_env().get("MIRROR_QA_TOOLS")]
    if len(HERE.parents) >= 3:          # 从 skills 仓库直接跑：<skills>/mobile-qa-console/assets/mirror
        cands.append(str(HERE.parents[2] / "qa-tools" / "scripts"))
    for c in cands:
        if not c:
            continue
        d = Path(c).expanduser()
        if (d / "check_deposit_credit.py").is_file():
            return d
    return None


def _public_arg(a):
    d = {k: a[k] for k in ("key", "label", "kind", "required", "ph", "choices", "default")
         if k in a}
    d["pos"] = bool(a.get("pos"))
    d["flag"] = a.get("flag", "")
    return d


def public_tools():
    d = tools_dir()
    return {
        "ok": bool(d),
        "dir": str(d) if d else "",
        "env_file": str(ENV_FILE),
        "tools": [
            {
                "id": t["id"], "name": t["name"], "desc": t["desc"],
                "safety": t["safety"], "safety_label": TOOL_SAFETY.get(t["safety"], ""),
                "cmd_prefix": " ".join([t["script"], *t.get("sub", [])]),
                "args": [_public_arg(a) for a in t["args"]],
            }
            for t in TOOLS
        ],
    }


def validate_tool_values(t, values):
    if not isinstance(values, dict):
        raise ValueError("values 必须是对象")
    allowed = {a["key"] for a in t["args"]}
    unknown = set(values) - allowed
    if unknown:
        raise ValueError("不认识的参数：" + ", ".join(sorted(unknown)))
    out = {}
    for a in t["args"]:
        if a.get("kind") == "bool":
            out[a["key"]] = bool(values.get(a["key"]))
            continue
        v = values.get(a["key"], a.get("default", ""))
        v = "" if v is None else str(v).strip()
        if len(v) > 400:
            raise ValueError(f"{a['label']} 太长（>400 字符）")
        if v.startswith("-"):
            raise ValueError(f"{a['label']} 不能以 - 开头")
        if a.get("choices") and v and v not in a["choices"]:
            raise ValueError(f"{a['label']} 只能是 " + " / ".join(x for x in a["choices"] if x))
        if a.get("required") and not v:
            raise ValueError(f"{a['label']} 必填")
        out[a["key"]] = v
    return out


def build_argv(t, values):
    """脚本名之后的参数（脚本绝对路径由 run_tool 拼）。"""
    argv = list(t.get("sub", []))
    for a in t["args"]:
        if a.get("kind") == "bool":
            if values.get(a["key"]):
                argv.append(a["flag"])
            continue
        v = values.get(a["key"]) or ""
        if not v:
            continue
        if a.get("pos"):
            argv.append(v)
        else:
            argv.extend([a["flag"], v])
    return argv


def run_tool(tid, values):
    """跑一个白名单脚本。返回 stdout/stderr/退出码；超时与脚本级失败都原样回给页面。"""
    t = TOOL_BY_ID.get(tid)
    if not t:
        raise ValueError(f"没有这个工具：{tid}")
    d = tools_dir()
    if not d:
        raise RuntimeError("找不到 qa-tools/scripts：在 ~/.mirror/mirror.env 设 MIRROR_QA_TOOLS="
                           "<path>/qa-tools/scripts 后 restart-mirror")
    script = (d / t["script"]).resolve()
    if script.parent != d.resolve() or not script.is_file():
        raise RuntimeError(f"脚本不存在：{d / t['script']}")
    argv = [sys.executable, str(script), *build_argv(t, validate_tool_values(t, values))]
    t0 = time.time()
    try:
        p = subprocess.run(argv, cwd=str(d), capture_output=True, timeout=t.get("timeout", 300))
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"")[-20000:].decode("utf-8", "replace")
        return {"ok": False, "code": None, "stdout": out, "stderr": "",
                "secs": round(time.time() - t0, 1), "cmd": " ".join(map(shlex.quote, argv[1:])),
                "error": f"超时 {t.get('timeout', 300)}s，脚本可能还在跑；到终端看进度或加大超时"}
    out = p.stdout[-40000:].decode("utf-8", "replace")
    err = p.stderr[-12000:].decode("utf-8", "replace")
    return {
        "ok": p.returncode == 0,
        "code": p.returncode,
        "stdout": out + ("\n…（stdout 已截断）" if len(p.stdout) > 40000 else ""),
        "stderr": err + ("\n…（stderr 已截断）" if len(p.stderr) > 12000 else ""),
        "secs": round(time.time() - t0, 1),
        "cmd": " ".join(map(shlex.quote, argv[1:])),
    }


STATIC_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp", ".svg", ".ico", ".heic",
    ".css", ".js", ".mjs", ".map",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp4", ".webm", ".mp3", ".wav", ".m4a",
}


def is_static_flow(r):
    """静态资源判定（图片/CSS/JS/字体/音视频）：先看响应 Content-Type，再看 URL 后缀。

    api_only 过滤用；拿不准的一律算接口（宁可多显示，别把真接口藏掉）。
    """
    ct = ""
    for k, v in (r.get("resp_headers") or {}).items():
        if k.lower() == "content-type":
            ct = (v or "").lower()
            break
    if ct.startswith(("image/", "text/css", "font/", "application/font",
                      "application/wasm", "video/", "audio/")) or "javascript" in ct:
        return True
    ext = os.path.splitext((r.get("path") or "").split("?")[0].lower())[1]
    return ext in STATIC_EXT


def read_flows(side, limit=60, path="", method="", host="", since=0.0, api_only=False):
    """倒序返回该端最近的流量（不含 body）。每项带文件偏移 off，点开详情再按 off 取。

    api_only=True 时只返回接口流量，静态资源（图片/CSS/JS/字体等）在截断前就过滤掉，
    免得刷屏把真接口挤出窗口。操作台点过「清除」后，早于该时刻的行不再返回。
    """
    f = cap_dir(side) / "flows.jsonl"
    if not f.exists():
        return []
    since = max(since, cleared_at(side))
    size = f.stat().st_size
    start = max(0, size - FLOW_WINDOW)
    out = []
    with open(f, "rb") as fh:
        if start:
            fh.seek(start)
            fh.readline()               # 丢掉可能被窗口截断的半行
        pos = fh.tell()
        for line in fh:
            off, pos = pos, pos + len(line)
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if path and path not in (r.get("path") or ""):
                continue
            if method and method.upper() != (r.get("method") or "").upper():
                continue
            if host and host not in (r.get("host") or ""):
                continue
            if since and (r.get("ts") or 0) < since:
                continue
            if api_only and is_static_flow(r):
                continue
            out.append({
                "off": off, "ts": r.get("ts"), "method": r.get("method"),
                "url": r.get("url"), "host": r.get("host"), "path": r.get("path"),
                "status": r.get("status"), "ms": r.get("ms"),
                "error": r.get("error"), "rule": r.get("rule"),
                "rewritten": r.get("rewritten") or [],
            })
    return out[-limit:][::-1]           # 新 → 旧


def flow_at(side, off):
    """按偏移取单条完整记录（含请求/响应头和 body）。"""
    with open(cap_dir(side) / "flows.jsonl", "rb") as fh:
        fh.seek(off)
        return json.loads(fh.readline())


def _restart_mirror_script():
    return shutil.which("restart-mirror") or str(HOME / ".local/bin" / "restart-mirror")


# ---- iOS 隧道 ----
# iOS 17+ 的 WDA 会话要走 RemoteXPC 隧道，隧道进程必须是 root；断了以后普通
# 子进程补不回来。手动点「⟳ 重连」时用 macOS 原生密码框（osascript 的
# administrator privileges）让用户自己输密码——密码只进系统弹窗，服务端拿不到、
# 不落盘。自动修复（auto_heal）不弹窗：半夜弹一个密码框没人点，只会卡住线程。
TUNNEL_API = "http://localhost:42314/remotexpc/tunnels"
TUNNEL_LOG = "/private/tmp/mirror-logs/tunnel.log"
TUNNEL_LABEL = f"com.{getpass.getuser()}.mirror.tunnel"   # launchd 里托管隧道进程的 job 名

def _log_tail(path, n=8):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:]).strip()
    except OSError:
        return ""


def tunnel_up():
    try:
        with urllib.request.urlopen(TUNNEL_API, timeout=3) as r:
            d = json.loads(r.read() or b"{}")
    except Exception:                          # noqa: BLE001 - 服务不在 / 解析失败都算断开
        return False
    n = d.get("activeTunnels")
    if n is None:
        n = (d.get("metadata") or {}).get("activeTunnels")
    try:
        return int(n or 0) > 0
    except (TypeError, ValueError):
        return False


def _tunnel_creation_script():
    env = read_mirror_env()
    cands = [os.environ.get("MIRROR_TUNNEL_SCRIPT"), env.get("MIRROR_TUNNEL_SCRIPT"),
             str(HOME / ".appium/node_modules/appium-xcuitest-driver/node_modules/"
                       "appium-ios-remotexpc/scripts/tunnel-creation.mjs")]
    for c in cands:
        if c and os.path.isfile(os.path.expanduser(c)):
            return os.path.expanduser(c)
    return None


def _applescript_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def ensure_ios_tunnel(timeout=75):
    """隧道断了就地重建（管理员密码走系统弹窗）。

    返回 {"ok": True} 或 {"ok": False, "error": ..., "abort": 用户取消时为 True}。
    """
    if tunnel_up():
        return {"ok": True}
    script = _tunnel_creation_script()
    if not script:
        return {"ok": False, "error": "找不到 tunnel-creation.mjs（检查 MIRROR_TUNNEL_SCRIPT）"}
    env = read_mirror_env()
    udid = os.environ.get("MIRROR_UDID_IOS") or env.get("MIRROR_UDID_IOS")
    if not udid:
        return {"ok": False, "error": "没配 MIRROR_UDID_IOS"}
    node = os.environ.get("MIRROR_NODE") or env.get("MIRROR_NODE") \
        or shutil.which("node") or "/opt/homebrew/bin/node"
    os.makedirs(os.path.dirname(TUNNEL_LOG), exist_ok=True)
    # do shell script 已经是 root：不用再套 sudo。但**不能**在里面 nohup 后台跑：
    # 授权会话结束时系统会连它名下的后台子进程一起收掉（nohup 只挡 SIGHUP，挡不住
    # 这种清理），表现就是日志里只有 nohup 的告警、node 一行输出都没有。
    # 交给 launchd 托管：进程的父级是 launchd，不随授权会话消失。
    inner = (f"export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin; "
             f"cd {shlex.quote(os.path.dirname(script))} && "
             f"exec {shlex.quote(node)} {shlex.quote(script)} --udid {shlex.quote(udid)} "
             f">> {shlex.quote(TUNNEL_LOG)} 2>&1")
    # 清旧的隧道进程按端口找，不用 pkill -f 匹配脚本名：这条命令自己的命令行里
    # 就带着脚本路径，模式匹配会把自己也算进去。
    cmd = (f"launchctl remove {TUNNEL_LABEL} >/dev/null 2>&1; "
           f"for p in $(lsof -ti tcp:42314 -sTCP:LISTEN 2>/dev/null); do kill \"$p\" 2>/dev/null; done; "
           f"sleep 1; "
           f"echo \"[tunnel] $(date '+%F %T') 重建隧道（launchctl）\" >> {shlex.quote(TUNNEL_LOG)}; "
           f"launchctl submit -l {TUNNEL_LABEL} -- /bin/sh -c {shlex.quote(inner)}")
    apple = (f"do shell script {_applescript_str(cmd)} with administrator privileges "
             f"with prompt {_applescript_str('重建 iOS 隧道需要管理员权限（密码由你输入，不会保存）')}")
    print(f"[tunnel] 弹系统密码框重建隧道 udid={udid}", flush=True)
    try:
        r = subprocess.run(["osascript", "-e", apple], capture_output=True,
                           text=True, timeout=240)
    except subprocess.TimeoutExpired:
        print("[tunnel] 密码框 4 分钟无响应", flush=True)
        return {"ok": False, "error": "密码框 4 分钟没有响应"}
    if r.returncode != 0:
        err = ((r.stderr or "") + (r.stdout or "")).strip()
        print(f"[tunnel] osascript 失败 rc={r.returncode}: {err[-300:]}", flush=True)
        cancelled = "User canceled" in err or "-128" in err
        return {"ok": False, "abort": cancelled,
                "error": "已取消（没有输入管理员密码）" if cancelled else err[-400:]}
    print("[tunnel] 密码框已返回，等隧道注册", flush=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if tunnel_up():
            print("[tunnel] 隧道已建立", flush=True)
            return {"ok": True}
        time.sleep(1.5)
    detail = _log_tail(TUNNEL_LOG) or "（空）"
    print(f"[tunnel] {timeout}s 未建立；日志末尾：{detail[-300:]}", flush=True)
    return {"ok": False, "error": f"隧道 {timeout}s 内未建立。tunnel.log 末尾：\n{detail}"}


_reconnecting = set()

# ---- 安卓抓包链路：重连时顺手补回 adb reverse ----
CAPTURE_BASE = HOME / ".mirror" / "capture"


def _capture_state(side="android"):
    try:
        return json.loads((CAPTURE_BASE / side / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _capture_tool():
    """app_capture.py 的位置：跟着 skill 装在仓库里，独立安装时用 env 指。"""
    env = read_mirror_env()
    qa = os.environ.get("MIRROR_QA_TOOLS") or env.get("MIRROR_QA_TOOLS") or ""
    cands = [os.environ.get("MIRROR_CAPTURE_TOOL"), env.get("MIRROR_CAPTURE_TOOL")]
    if qa:      # skills/qa-tools/scripts → skills/mobile-qa-console/scripts
        cands.append(str(Path(qa).expanduser().resolve().parent.parent
                         / "mobile-qa-console" / "scripts" / "app_capture.py"))
    for c in cands:
        if c and os.path.isfile(os.path.expanduser(c)):
            return os.path.expanduser(c)
    return None


def ensure_android_capture():
    """抓包开着时，把 adb reverse / 设备代理补回来；reverse 原本断了就重启 App。

    adb server 重启（USB 重插、手机掉线重连、adb kill-server）会清掉 reverse，
    而设备代理还指着 127.0.0.1——App 所有请求发不到代理，表现是骨架屏/无网络，
    重建 Appium 会话救不回来。没开抓包（没有 state.json 或进程已死）就什么都不做。
    """
    st = _capture_state("android")
    if not st or not _pid_alive(st.get("pid")):
        return {}
    port = str(st.get("port") or 8081)
    try:
        had_reverse = f"tcp:{port}" in (_adb("reverse", "--list", timeout=10) or "")
    except Exception:                          # noqa: BLE001 - 设备离线时按断的算
        had_reverse = False
    tool = _capture_tool()
    if not tool:
        return {"output": "抓包开着，但找不到 app_capture.py（在 mirror.env 配 MIRROR_CAPTURE_TOOL）"}
    r = subprocess.run([sys.executable, tool, "start", "--side", "android",
                        "--device", _adb_serial(), "--port", port],
                       capture_output=True, text=True, timeout=120)
    ok = r.returncode == 0
    lines = ["抓包链路：" + ("已补回 adb reverse 与设备代理" if ok else "补回失败")]
    if not ok:
        lines.append(((r.stdout or "") + (r.stderr or "")).strip()[-400:])
    if ok and not had_reverse:
        env = read_mirror_env()
        pkg = env.get("MIRROR_AND_PACKAGE") or "com.example.app"
        act = env.get("MIRROR_AND_ACTIVITY") or ""
        try:
            _adb("shell", "am", "force-stop", pkg, timeout=20)
            if act:
                _adb("shell", "am", "start", "-n", act, timeout=40)
            else:
                _adb("shell", "monkey", "-p", pkg, "-c",
                     "android.intent.category.LAUNCHER", "1", timeout=40)
            lines.append("reverse 原来是断的：已重启 App 让它重新加载")
        except Exception as e:                 # noqa: BLE001 - 补不上就如实报
            lines.append(f"重启 App 失败：{e}")
    return {"output": "\n".join(lines), "repaired": ok and not had_reverse}

# ---- 会话自动修复 ----
# 操作台每端都在持续取帧，取帧失败就是最直接的会话健康信号：连续失败到阈
# 值就后台跑一次重连，不用等人发现画面红了再点「⟳ 重连」。设备上 App 崩溃、
# UiAutomator2/WDA 仪表进程挂掉这类故障都靠它兜住。同一端两次自动修复之间
# 留冷却期，避免设备彻底离线时无限重启；冷却过后仍失败才会再试。
_shot_fails = {}     # side -> 连续抓帧失败次数
_heal_ts = {}        # side -> 上次自动修复触发时间
_heal_until = {}     # side -> 自动修复窗口截止时间（页面据此显示「自动重连中」）
HEAL_AFTER = 2       # 连续失败 N 次触发（页面约 2s 一帧，约 2~4s 发现故障）
HEAL_COOLDOWN = 60   # 同一端两次自动修复最小间隔（秒）
HEAL_WINDOW = 240    # 修复窗口：这段时间内的取帧失败按「重连中」回报


def healing(side):
    return time.time() < _heal_until.get(side, 0)


def note_shot_fail(side, err):
    """记一次抓帧失败；到阈值就在后台自动重连（重复触发受冷却期约束）。"""
    n = _shot_fails[side] = _shot_fails.get(side, 0) + 1
    if n < HEAL_AFTER:
        return
    now = time.time()
    if side in _reconnecting or now - _heal_ts.get(side, 0) < HEAL_COOLDOWN:
        return
    _heal_ts[side] = now
    _heal_until[side] = now + HEAL_WINDOW
    print(f"[auto-heal] {side} 连续抓帧失败 {n} 次：{err}", flush=True)
    threading.Thread(target=auto_heal, args=(side, err), daemon=True).start()


def auto_heal(side, reason):
    """自动修复：常规重连 → 不行再 --force 强拆重建；以能否抓帧为准。

    restart-mirror 只要有步骤失败（如 iOS 隧道断）也可能以 0 退出，所以不能
    只看退出码——重连后再真抓一帧，抓到才算修好。
    """
    for force in (False, True):
        r = reconnect(side, force=force)
        if r.get("busy"):
            return
        if session_ok(side):
            _shot_fails.pop(side, None)
            _heal_until.pop(side, None)
            print(f"[auto-heal] {side} 已恢复（{'--force' if force else '常规重连'}）", flush=True)
            return
        print(f"[auto-heal] {side} {'--force ' if force else ''}重连后仍抓不到帧"
              f"（exit ok={r.get('ok')}）：{r.get('error') or '看 restart-mirror 输出'}", flush=True)
    print(f"[auto-heal] {side} 修复失败，等冷却后再试", flush=True)


def session_ok(side):
    """真抓一帧判断会话是否可用（restart-mirror 验证用的也是这个探针）。"""
    s = read_sid(side)
    if not s:
        return False
    try:
        raw, _ = call(side, f"/session/{s}/screenshot", timeout=30)
        json.loads(raw)["value"]
        return True
    except Exception:                         # noqa: BLE001 - 探活失败就是 False
        return False


def reconnect(side, force=False, ask_tunnel=False):
    """从操作台触发 `restart-mirror --<side>`，就地重建该端 Appium 会话。

    会话断了（如 Android 拔线重插、Appium 崩溃）时不用回终端敲命令。
    force=True 时加 --force 强拆旧会话（常规重连失败后的兜底）。
    ask_tunnel=True（只有手动点「⟳ 重连」会传）时，iOS 隧道断了会先弹系统
    密码框重建隧道——弹窗由用户自己输密码；auto_heal 不传，免得半夜弹框。
    """
    if side in _reconnecting:
        if not ask_tunnel:
            return {"ok": False, "busy": True, "error": f"{side} 正在重连，稍等几秒"}
        # 手动点「⟳ 重连」正好撞上后台自动修复：等它跑完再接手，别让用户白点一次
        deadline = time.time() + 20
        while side in _reconnecting and time.time() < deadline:
            time.sleep(0.5)
        if side in _reconnecting:
            return {"ok": False, "busy": True,
                    "error": f"{side} 正在自动重连，20s 没结束，稍后再点一次"}
    script = _restart_mirror_script()
    if not (os.path.isfile(script) and os.access(script, os.X_OK)):
        return {"ok": False, "error": "找不到 restart-mirror（先跑 mirror_bootstrap.py install）"}
    _reconnecting.add(side)
    try:
        tunnel = None
        if side == "ios" and ask_tunnel and not tunnel_up():
            tunnel = ensure_ios_tunnel()
            if not tunnel.get("ok"):
                return {"ok": False, "side": side, "tunnel": tunnel,
                        "abort": bool(tunnel.get("abort")),
                        "error": tunnel.get("error") or "隧道重建失败"}
        cmd = [script, "--" + side] + (["--force"] if force else [])
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        ok = r.returncode == 0
        if side == "android":
            # 安卓还多一步：抓包开着时 adb reverse 可能早被 adb server 重启清掉了，
            # 设备代理却还指着 127.0.0.1——不补回来 App 会一直停在骨架屏。
            try:
                cap = ensure_android_capture()
                if cap.get("output"):
                    out = (out + "\n\n" + cap["output"]).strip()
            except Exception as e:             # noqa: BLE001 - 抓包补救失败不影响会话重连
                out = (out + f"\n\n补回抓包链路失败：{type(e).__name__}: {e}").strip()
        return {"ok": ok, "side": side, "output": out[-1200:], "tunnel": tunnel,
                "error": None if ok else "重连失败，看 output 末尾（iOS 隧道断需人工输 sudo）"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "重连超时（150s），到终端跑 restart-mirror --" + side}
    finally:
        _reconnecting.discard(side)


def button(side, name):
    s = read_sid(side)
    if not s:
        raise RuntimeError("没有会话 id")
    if name == "home" and side == "ios":
        return call(side, f"/session/{s}/execute/sync", "POST",
                    {"script": "mobile: pressButton", "args": [{"name": "home"}]}, 30)
    if name == "back" and side == "android":
        return call(side, f"/session/{s}/back", "POST", {}, 30)
    if name == "enter":
        if side == "android":
            return call(side, f"/session/{s}/execute/sync", "POST",
                        {"script": "mobile: pressKey", "args": [{"keycode": 66}]}, 30)
        return keys(side, "\n")
    raise RuntimeError(f"{side} 不支持按钮 {name}")


class Handler(BaseHTTPRequestHandler):
    server_version = "mirror"

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _file(self, path, ctype):
        if not path.exists():
            return self._json(404, {"error": f"找不到 {path.name}"})
        b = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _authed(self):
        got = self.headers.get("X-K", "")
        if not got:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got = (q.get("k") or [""])[0]
        return secrets.compare_digest(got, TOKEN)

    # POST 请求体上限：点按/打字/剪贴板、断点决策等操作体都是小 JSON，10MB 绰绰有余；
    # 超限说明客户端或代理出了问题，只读上限内的字节并记日志、再明确报错，
    # 不让一次超大 body 撑爆内存，也不悄悄用半截数据。
    MAX_BODY_BYTES = 10 * 1024 * 1024

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0:
            raise ValueError("Content-Length 非法")
        if n > self.MAX_BODY_BYTES:
            print(f"[warn] 请求体 {n} 字节超过上限 {self.MAX_BODY_BYTES} 字节，已截断；"
                  f"path={urllib.parse.urlparse(self.path).path}", flush=True)
            self.rfile.read(self.MAX_BODY_BYTES)   # 只读上限内的字节，避免撑爆内存
            raise ValueError(f"请求体过大：{n} 字节，超过上限 {self.MAX_BODY_BYTES} 字节")
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            return self._file(HERE / "interact.html", "text/html; charset=utf-8")
        if p == "/api/ping":
            return self._json(200, {"ok": True})
        if p == "/both_live.html":
            return self._file(RUNTIME / "both_live.html", "text/html; charset=utf-8")
        # both_live.html 沿用「读 sid 文件」的老契约；换成单端口服务后这两个文件没人供了，
        # 页面就一直显示断开。只放行这三个固定名字，不做任意路径映射。
        if p in ("/sid.txt", "/sid_ios.txt", "/sid_and.txt"):
            return self._file(RUNTIME / p.lstrip("/"), "text/plain; charset=utf-8")
        if not p.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        if not self._authed():
            return self._json(401, {"error": "token 不对：地址后加 ?k=<~/.mirror/token>"})
        parts = p.strip("/").split("/")
        try:
            if parts[1:] == ["sids"]:
                return self._json(200, {k: read_sid(k) for k in SIDES})
            if parts[1:] == ["tools"]:
                return self._json(200, public_tools())
            if parts[1:] == ["sync"]:
                return self._json(200, sync_state())
            if parts[1:] == ["presets"]:
                return self._json(200, {"items": load_presets()})
            if len(parts) == 4 and parts[1] == "capture":
                side, verb = parts[2], parts[3]
                if side not in CAPTURE_SIDES:
                    return self._json(404, {"error": "抓包端只能是 android / ios"})
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

                def qv(k, default=""):
                    return (q.get(k) or [default])[0]

                def qi(k, default=0):
                    try:
                        return int(qv(k, str(default)))
                    except ValueError:
                        return default

                if verb == "status":
                    return self._json(200, capture_status(side))
                if verb == "flows":
                    return self._json(200, {"flows": read_flows(
                        side, limit=min(qi("limit", 60), 500),
                        path=qv("path"), method=qv("method"),
                        host=qv("host"), since=float(qi("since", 0)),
                        api_only=qv("api_only") in ("1", "true", "yes"))})
                if verb == "flow":
                    off = qi("off", -1)
                    if off < 0:
                        return self._json(400, {"error": "需要 off"})
                    return self._json(200, flow_at(side, off))
                if verb == "rules":
                    return self._json(200, load_rules(side))
                if verb == "breaks":
                    return self._json(200, {"breaks": pending_breaks(side)})
                return self._json(404, {"error": "not found"})
            if len(parts) != 3:
                return self._json(404, {"error": "not found"})
            side, verb = parts[1], parts[2]
            if side not in SIDES:
                return self._json(404, {"error": "side 只能是 ios / android"})
            if verb == "shot":
                # 远程说「某一端没画面」时，先看这一行的计数：页面到底有没有在为
                # 那一端取帧。只统计浏览器（curl 我自己调试不算），20 秒一行。
                _hit_shot(side, self.headers.get("User-Agent", ""))
                if not read_sid(side):
                    note_shot_fail(side, "没有会话 id")
                    return self._json(409, {"error": "没有会话 id"})
                try:
                    b = shot_png(side)
                except Exception as e:              # noqa: BLE001 - 自动修复窗口内回友好提示
                    if healing(side):
                        return self._json(503, {"error": "会话异常，已在自动重连"})
                    # 截图失败直接回 HTTP 500 + JSON 错误体，不再 re-raise：
                    # 页面按 JSON 读错误信息，拿不到响应就只剩白屏。
                    return self._json(500, {"error": f"截图失败：{type(e).__name__}: {e}"})
                b, ctype = _wire_format(b)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b)
                return
            if verb == "info":
                w, h = rect(side)
                return self._json(200, {"width": w, "height": h, "sid": read_sid(side)})
            if verb == "clipboard":
                return self._json(200, {"side": side, "text": get_clipboard(side)})
            if verb == "record":
                return self._json(200, rec_status(side))
            if verb == "logs":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

                def qi(k, default=0):
                    try:
                        return int((q.get(k) or [str(default)])[0])
                    except ValueError:
                        return default

                return self._json(200, logs_read(side, after=qi("after", 0),
                                                 limit=qi("limit", 600)))
        except Exception as e:                    # noqa: BLE001 - 原样回给页面
            return self._json(502, {"error": f"{type(e).__name__}: {e}"})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        if not p.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        if not self._authed():
            return self._json(401, {"error": "token 不对"})
        parts = p.strip("/").split("/")
        if parts[1:] == ["window", "open"]:
            # Chrome 把所有窗口都关掉时（进程还在），open -a 不一定能开出新窗口，
            # 这里直接用 AppleScript 建窗口再开标签页。地址和服务端同源。
            url = f"http://127.0.0.1:{self.server.server_address[1]}/?k={TOKEN}"
            out, err = _osa(CHROME_OPEN_OSA, [url], timeout=15)
            if out is None:
                return self._json(502, {"error": err})
            return self._json(200, {"ok": True, "windows": out.strip()})
        if parts[1:] == ["console", "diagnose"]:
            # 读操作台页面自己的状态：哪一列在、图片还有没有、状态行写什么。
            out, err = _osa(CHROME_EVAL_OSA, [DIAGNOSE_JS], timeout=20)
            if out is None:
                return self._json(502, {"error": err})
            if out == "NO_CONSOLE_TAB":
                return self._json(404, {"error": "没找到操作台标签页"})
            try:
                return self._json(200, json.loads(out))
            except ValueError:
                return self._json(200, {"raw": out[:1000]})
        if parts[1:] == ["window", "rescue"]:
            # 兜底：把躺在屏幕外的 Chrome 窗口全部挪回可见区域（记录丢了也能用）
            out, err = _osa(CHROME_RESCUE_OSA, [])
            if out is None:
                return self._json(502, {"error": err})
            wins, tabs = [], []
            for line in out.splitlines():
                f = line.split("|")
                if len(f) >= 6 and f[0] == "WIN":
                    wins.append({"act": f[1], "console": f[2] == "1", "id": f[3], "name": f[4], "bounds": f[5]})
                elif len(f) >= 3 and f[0] == "TAB":
                    tabs.append({"title": f[1], "path": f[2]})
            return self._json(200, {"ok": True, "windows": wins, "tabs": tabs})
        if parts[1:] == ["window", "mini"]:
            # 钉住/取消钉住时由页面调用：把浏览器窗口收进 Dock / 放回来
            try:
                d = self._body()
            except ValueError:
                return self._json(400, {"error": "body 不是合法 JSON"})
            port = self.server.server_address[1]
            return self._json(200, chrome_window("mini" if d.get("mini") else "restore", port))
        if parts[1:] == ["tools", "run"]:
            try:
                d = self._body()
            except ValueError:
                return self._json(400, {"error": "body 不是合法 JSON"})
            try:
                return self._json(200, run_tool(d.get("id") or "", d.get("values") or {}))
            except ValueError as e:               # 未知工具 / 参数校验失败
                return self._json(400, {"error": str(e)})
            except Exception as e:                # noqa: BLE001 - 目录/脚本缺失等原样回给页面
                return self._json(502, {"error": f"{type(e).__name__}: {e}"})
        if parts[1:] == ["sync"]:
            try:
                d = self._body()
            except ValueError:
                return self._json(400, {"error": "body 不是合法 JSON"})
            return self._json(200, sync_set(d.get("on"), d.get("delay")))
        if parts[1:] == ["presets"]:
            try:
                d = self._body()
            except ValueError:
                return self._json(400, {"error": "body 不是合法 JSON"})
            items = load_presets()
            if "items" in d:
                items = save_presets(d.get("items"))
            elif isinstance(d.get("add"), (dict, str)):
                p = _preset_clean(d["add"])
                if not p:
                    return self._json(400, {"error": "add 需要 1~4000 字的 text"})
                items = save_presets([p] + [x for x in items if x["text"] != p["text"]])
            elif "delete" in d:
                try:
                    i = int(d["delete"])
                except (TypeError, ValueError):
                    return self._json(400, {"error": "delete 需要序号"})
                items = save_presets([x for n, x in enumerate(items) if n != i])
            else:
                return self._json(400, {"error": "要么 {items}，要么 {add}/{delete}"})
            return self._json(200, {"ok": True, "items": items})
        if parts[1:] == ["bugpack"]:
            try:
                d = self._body()
            except ValueError:
                return self._json(400, {"error": "body 不是合法 JSON"})
            try:
                return self._json(200, make_bugpack(d))
            except Exception as e:            # noqa: BLE001 - 原样回给页面
                return self._json(502, {"error": f"{type(e).__name__}: {e}"})
        if parts[1:] == ["bugpack", "reveal"]:
            try:
                d = self._body()
            except ValueError:
                return self._json(400, {"error": "body 不是合法 JSON"})
            try:
                return self._json(200, reveal_path(d.get("path")))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
        if parts[1:2] == ["capture"]:
            if len(parts) < 4 or parts[2] not in CAPTURE_SIDES:
                return self._json(404, {"error": "not found"})
            side = parts[2]
            try:
                d = self._body()
            except ValueError:
                return self._json(400, {"error": "body 不是合法 JSON"})
            if len(parts) == 4 and parts[3] == "rules":
                data = load_rules(side)
                rules = data.setdefault("rules", [])
                duplicate = False
                if d.get("clear"):
                    data["rules"] = []
                elif d.get("delete"):
                    data["rules"] = [r for r in rules if r.get("id") != d["delete"]]
                elif isinstance(d.get("rule"), dict):
                    rule = dict(d["rule"])
                    rule.setdefault("id", f"r{int(time.time() * 1000) % 10 ** 8}")
                    rule.setdefault("enabled", True)
                    # 同一 method/path/stage 的断点只保留一条：重复的那条一旦先命中就会
                    # 一直扣住请求，响应断点因此永远等不到（页面上也会多出无用的 chip）
                    dup = None
                    if rule.get("break"):
                        dup = next((r for r in rules
                                    if r.get("enabled", True)
                                    and r.get("break") == rule["break"]
                                    and str(r.get("method") or "").upper() == str(rule.get("method") or "").upper()
                                    and r.get("path") == rule.get("path")), None)
                    if dup is None:
                        rules.append(rule)
                    else:
                        duplicate = True
                else:
                    return self._json(400, {"error": "要么 {rule}，要么 {delete}/{clear}"})
                save_rules(side, data)
                return self._json(200, {"ok": True, "rules": data["rules"], "duplicate": duplicate})
            if len(parts) == 4 and parts[3] == "clear":
                # 只让列表从此刻起重新累积：不截断 flows.jsonl，避免和 mitmdump
                # addon 正在追加写的文件句柄打架；断点/规则/已抓数据都不受影响。
                p = cap_dir(side) / "cleared_at"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(str(time.time()))
                os.chmod(p, 0o600)
                return self._json(200, {"ok": True, "cleared_at": cleared_at(side)})
            if len(parts) == 5 and parts[3] == "break":
                decision = d or {"action": "release"}
                decide_break(side, parts[4], decision)
                return self._json(200, {"ok": True, "id": parts[4],
                                        "action": decision.get("action", "release")})
            return self._json(404, {"error": "not found"})
        if len(parts) == 4 and parts[1] in SIDES and parts[2:] == ["shot", "save"]:
            # 操作台「📷」按钮：抓一帧落盘，返回文件路径
            try:
                return self._json(200, save_shot(parts[1]))
            except urllib.error.HTTPError as e:
                body = e.read()[:300].decode("utf-8", "replace")
                return self._json(502, {"error": f"Appium {e.code}: {body}"})
            except Exception as e:                # noqa: BLE001 - 原样回给页面
                return self._json(502, {"error": f"{type(e).__name__}: {e}"})
        if len(parts) == 4 and parts[1] in SIDES and parts[2:3] == ["record"] and parts[3] in ("start", "stop"):
            # 操作台「⏺ 录制 / ⏹ 停止」：MP4 落在 ~/.mirror/recordings/
            try:
                if parts[3] == "start":
                    try:
                        body = self._body()
                    except Exception:  # noqa: BLE001 - 空体/坏 JSON 按默认（不录声音）
                        body = {}
                    return self._json(200, rec_start(parts[1], bool(body.get("audio"))))
                return self._json(200, rec_stop(parts[1]))
            except Exception as e:            # noqa: BLE001 - 原样回给页面
                return self._json(502, {"error": f"{type(e).__name__}: {e}"})
        if len(parts) == 4 and parts[1] in SIDES and parts[2:3] == ["logs"] and parts[3] in ("start", "stop"):
            # 操作台「设备日志」：启动/停止该端的日志读取线程
            try:
                return self._json(200, logs_start(parts[1]) if parts[3] == "start"
                                  else logs_stop(parts[1]))
            except Exception as e:            # noqa: BLE001 - 原样回给页面
                return self._json(502, {"error": f"{type(e).__name__}: {e}"})
        if len(parts) != 3:
            return self._json(404, {"error": "not found"})
        side, verb = parts[1], parts[2]
        if side not in SIDES:
            return self._json(404, {"error": "side 只能是 ios / android"})
        try:
            d = self._body()
            if verb == "tap":
                fx, fy = float(d["fx"]), float(d["fy"])
                r = {"ok": True, "at": tap(side, fx, fy)}
                syn = sync_fanout(side, "tap", {"fx": fx, "fy": fy})
                if syn:
                    r["sync"] = syn
                return self._json(200, r)
            if verb == "swipe":
                kw = {"fx1": float(d["fx1"]), "fy1": float(d["fy1"]),
                      "fx2": float(d["fx2"]), "fy2": float(d["fy2"]), "ms": d.get("ms", 300)}
                r = {"ok": True, **swipe(side, **kw)}
                syn = sync_fanout(side, "swipe", kw)
                if syn:
                    r["sync"] = syn
                return self._json(200, r)
            if verb == "keys":
                text = d.get("text") or ""
                if not text:
                    return self._json(400, {"error": "text 为空"})
                fp = keys(side, text)["focus"]
                r = {"ok": True, "text": text}
                if fp.get("known") and not fp.get("input"):
                    r["warning"] = _focus_hint("", fp)
                syn = sync_fanout(side, "keys", {"text": text})
                if syn:
                    r["sync"] = syn
                return self._json(200, r)
            if verb == "key":
                # 操作台「键盘直通」用的单键：退格/回车/制表/ESC
                name = (d.get("name") or "").lower()
                if name not in ("backspace", "enter", "tab", "esc"):
                    return self._json(400, {"error": "name 只能是 backspace/enter/tab/esc"})
                if side == "android":
                    keycode = {"backspace": 67, "enter": 66, "tab": 61, "esc": 111}[name]
                    s = read_sid(side)
                    if not s:
                        raise RuntimeError("没有会话 id")
                    call(side, f"/session/{s}/execute/sync", "POST",
                         {"script": "mobile: pressKey", "args": [{"keycode": keycode}]}, 30)
                else:
                    keys(side, {"backspace": "\b", "enter": "\n", "tab": "\t", "esc": "\x1b"}[name])
                return self._json(200, {"ok": True, "key": name})
            if verb == "clear":
                # 一键清状态：mode=restart 只重启 App；mode=clear 抹掉本地数据（含登录态）
                mode = (d.get("mode") or "clear").strip().lower()
                if mode not in ("clear", "restart"):
                    return self._json(400, {"error": "mode 只能是 clear / restart"})
                try:
                    return self._json(200, clear_app_state(side, mode))
                except RuntimeError as e:      # iOS 清数据没有通道：原样当指引回给页面
                    return self._json(400, {"error": str(e)})
            if verb == "button":
                name = d.get("name") or ""
                button(side, name)
                return self._json(200, {"ok": True, "button": name})
            if verb == "deeplink":
                return self._json(200, deeplink(side, d.get("url") or ""))
            if verb == "reconnect":
                print(f"[reconnect] 手动重连 {side}（隧道先建：iOS={side == 'ios'}）", flush=True)
                r = reconnect(side, ask_tunnel=(side == "ios"))
                print(f"[reconnect] {side} 结果 ok={r.get('ok')} busy={r.get('busy')} "
                      f"abort={r.get('abort')} err={(r.get('error') or '')[:120]!r}", flush=True)
                if r.get("busy"):
                    return self._json(200, r)
                if r.get("abort"):
                    # 用户取消了系统密码框：不要再跑一次 --force 把弹窗顶上来
                    return self._json(200, r)
                if session_ok(side):
                    return self._json(200, {**r, "ok": True, "error": None})
                # 常规重建后仍抓不到帧 → 自动强拆一次（「⟳ 重连」自带兜底）
                print(f"[auto-heal] {side} 手动重连后仍不可用，自动 --force", flush=True)
                f = reconnect(side, force=True)
                if session_ok(side):
                    _heal_until.pop(side, None)
                    return self._json(200, {**f, "ok": True, "error": None})
                out = ((r.get("output") or "") + "\n\n--force 重试：\n" + (f.get("output") or "")).strip()
                return self._json(200, {
                    "ok": False, "side": side, "output": out[-1800:],
                    "error": "重连后会话仍不可用（iOS 隧道仍未建立：再点一次「⟳ 重连」补输管理员密码）",
                })
            if verb == "clipboard":
                text = d.get("text")
                if text is None:
                    return self._json(400, {"error": "text 不能为空；只读请用 GET"})
                set_clipboard(side, str(text))
                return self._json(200, {"ok": True, "text": text})
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace")
            return self._json(502, {"error": f"Appium {e.code}: {body}"})
        except Exception as e:                    # noqa: BLE001
            return self._json(502, {"error": f"{type(e).__name__}: {e}"})
        return self._json(404, {"error": "not found"})


# 网页没有权限收起浏览器窗口（PiP 小窗也只是一个新的 window），只能借本机
# AppleScript 把「开着操作台的那个 Chrome 窗口」挪到屏幕外。Chrome 的
# miniaturized 属性和 System Events 的 AXMinimized 在没开辅助功能权限时都写不了，
# 所以主用 bounds：记下窗口 id 和原位置，把窗口移到屏幕外；取消钉住时按 id
# 找回同一个窗口放回去（只按 URL 找会在多个操作台窗口时认错）。
CHROME_WIN_OSA = r'''
on run argv
  set portArg to item 1 of argv
  set outBounds to ""
  set outId to ""
  set methodUsed to "none"
  set diag to ""
  tell application "Google Chrome"
    set winIndex to 0
    -- 钉住后置顶小窗自己也出现在 windows 里，名字同样是「已钉住 · 实机操作台」，
    -- 但它只有一个 about:blank 标签。只按标题找会命中排在最前的小窗，把操作台本身
    -- 挪到屏幕外、主窗口留在屏幕上。所以标题只用来挑候选，最终必须按 URL 确认。
    set cand to {}
    try
      if (name of window 1) contains "实机操作台" then set end of cand to 1
    end try
    if (count of cand) is 0 then
      set names to name of every window
      repeat with i from 1 to count of names
        if (item i of names) contains "实机操作台" then set end of cand to i
      end repeat
    end if
    repeat with i from 1 to count of windows
      set dup to false
      repeat with c in cand
        if (c as integer) = i then set dup to true
      end repeat
      if not dup then set end of cand to i
    end repeat
    repeat with i in cand
      try
        set urls to URL of tabs of window (i as integer)
        repeat with u in urls
          set us to (u as string)
          if us starts with ("http://127.0.0.1:" & portArg) or us starts with ("http://localhost:" & portArg) then
            set winIndex to (i as integer)
            exit repeat
          end if
        end repeat
      end try
      if winIndex > 0 then exit repeat
    end repeat
    if winIndex > 0 then
      set outId to (id of window winIndex) as string
      set b to bounds of window winIndex
      set outBounds to (item 1 of b) & "," & (item 2 of b) & "," & (item 3 of b) & "," & (item 4 of b)
      try
        set miniaturized of window winIndex to true
        set methodUsed to "miniaturized"
      on error e1
        set diag to diag & "miniaturized:" & e1
        try
          set bounds of window winIndex to {-10000, 100, -8000, 700}
          set methodUsed to "bounds-out"
        on error e3
          set diag to diag & " | bounds:" & e3
        end try
      end try
    end if
    return ((winIndex > 0) as integer as string) & "|" & methodUsed & "|" & outBounds & "|" & outId & "|" & diag
  end tell
end run
'''

# 取消钉住：按记下的窗口 id 找回同一个窗口，放回原位并激活。
CHROME_RESTORE_OSA = r'''
on run argv
  set winId to (item 1 of argv) as integer
  set x1 to (item 2 of argv) as integer
  set y1 to (item 3 of argv) as integer
  set x2 to (item 4 of argv) as integer
  set y2 to (item 5 of argv) as integer
  tell application "Google Chrome"
    set found to 0
    set methodUsed to "none"
    set diag to ""
    try
      set w to window id winId
      set found to 1
      try
        set miniaturized of w to false
        set methodUsed to "miniaturized"
      on error e1
        set diag to "miniaturized:" & e1 & " | "
        try
          set bounds of w to {x1, y1, x2, y2}
          set methodUsed to "bounds"
        on error e2
          set diag to diag & "bounds:" & e2
        end try
      end try
    on error e0
      set diag to "window:" & e0
    end try
    activate
    return (found as string) & "|" & methodUsed & "|" & diag
  end tell
end run
'''
CHROME_RESCUE_OSA = r'''
on run argv
  tell application "Google Chrome"
    set out to ""
    repeat with i from 1 to count of windows
      set w to window i
      set b to bounds of w
      set act to "keep"
      set isConsole to 0
      try
        set urls to URL of tabs of w
        repeat with u in urls
          set us to (u as string)
          if us starts with "http://127.0.0.1:" or us starts with "http://localhost:" then set isConsole to 1
        end repeat
      end try
      if (item 3 of b) < 100 then
        -- 只救开着操作台的浏览器窗口；置顶小窗（about:blank）拖回屏幕中间反而碍事
        if isConsole = 1 then
          set bounds of w to {100, 100, 1300, 820}
          set act to "moved"
        end if
      end if
      set out to out & "WIN|" & act & "|" & isConsole & "|" & (id of w) & "|" & (name of w) & "|" & (item 1 of b) & "," & (item 2 of b) & "," & (item 3 of b) & "," & (item 4 of b) & "
"
      set tts to title of tabs of w
      set tps to URL of tabs of w
      repeat with j from 1 to count of tts
        set tp to item j of tps as string
        set q to offset of "?" in tp
        if q > 0 then set tp to text 1 thru (q - 1) of tp
        set out to out & "TAB|" & (item j of tts) & "|" & tp & "
"
      end repeat
    end repeat
    activate
    return out
  end tell
end run
'''
CHROME_OPEN_OSA = r'''
on run argv
  set theUrl to item 1 of argv
  tell application "Google Chrome"
    if (count of windows) = 0 then
      make new window
    end if
    make new tab at end of tabs of window 1 with properties {URL:theUrl}
    set active tab index of window 1 to (count of tabs of window 1)
    activate
    return (count of windows) as string
  end tell
end run
'''
# 在操作台页面里跑一段固定的诊断脚本，把页面上真实的状态读回来。远程说「某一端
# 没画面」时，服务端接口是好的、页面却可能是旧的或某一列根本没渲染，靠这个能一次
# 分清。只跑写死的那段，不接受调用方传脚本。需要 Chrome 菜单里勾了
# 「查看 → 开发者 → 允许 Apple 事件中的 JavaScript」。
CHROME_EVAL_OSA = r'''
on run argv
  set js to item 1 of argv
  tell application "Google Chrome"
    repeat with w in windows
      repeat with t in tabs of w
        set u to ""
        try
          set u to (URL of t) as string
        end try
        if u contains "127.0.0.1:8899" or u contains "localhost:8899" then
          return (execute t javascript js) as string
        end if
      end repeat
    end repeat
    return "NO_CONSOLE_TAB"
  end tell
end run
'''

DIAGNOSE_JS = r'''(function () {
  const q = new URLSearchParams(location.search);
  const one = sel => document.querySelector(sel);
  const pane = side => {
    const p = document.querySelector('.pane[data-side="' + side + '"]');
    if (!p) return null;
    const img = p.querySelector('img');
    return {
      imgW: img ? img.naturalWidth : 0,
      imgH: img ? img.naturalHeight : 0,
      srcHead: img ? String(img.src).slice(0, 40) : '',
      stat: one('.pane[data-side="' + side + '"] .stat')?.textContent || '',
      dot: one('.pane[data-side="' + side + '"] .dot')?.className || '',
      sid: one('.pane[data-side="' + side + '"] .sid')?.textContent || ''
    };
  };
  return JSON.stringify({
    href: location.href,
    sides: q.get('sides'),
    cols: [...document.querySelectorAll('.col')].map(c => (c.className || '') + ':' + (c.textContent || '').trim().slice(0, 30)),
    ios: pane('ios'),
    android: pane('android'),
    pill: one('#pill')?.textContent || '',
    pinned: !!document.querySelector('.pipgrip.on'),
    token: !!localStorage.getItem('mirrorToken')
  });
})()'''
BOUNDS_FILE = STASH / "chrome_win_bounds.json"


def _osa(script, args, timeout=10):
    """跑一段 osascript。返回 (stdout, None) 或 (None, 错误信息)。"""
    try:
        r = subprocess.run(["osascript", "-e", script] + [str(a) for a in args],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "等系统授权超时：macOS 可能弹了「想控制 Google Chrome」的对话框"
    err = (r.stderr or "").strip()
    if r.returncode != 0:
        return None, err[-300:]
    return (r.stdout or "").strip(), None


def chrome_window(mode, port):
    """收起 / 还原开着操作台的 Chrome 窗口。

    mode: "mini" | "restore"。返回 {"ok","found","method","error"}。
    「收起」是把窗口挪到屏幕外（Chrome 的 miniaturized 与 AXMinimized 都写不了），
    取消钉住时按记下的窗口 id 放回原位。
    """
    if mode == "restore":
        saved = None
        try:
            saved = json.loads(BOUNDS_FILE.read_text())
        except (OSError, ValueError):
            pass
        if saved:
            out, err = _osa(CHROME_RESTORE_OSA, [saved["id"]] + list(saved["bounds"]))
            if out:
                f = out.split("|")
                if f and f[0].isdigit() and int(f[0]) > 0:
                    return {"ok": True, "found": 1, "method": "restore:" + (f[1] if len(f) > 1 else "")}
            need = "-1743" in (err or "") or "未获得授权" in (err or "")
            return {"ok": False, "found": 0, "need_auth": need,
                    "error": err or "原来收起的那个窗口已经关了"}
        return {"ok": False, "found": 0, "error": "没有收起的窗口记录（可能服务重启过）"}
    out, err = _osa(CHROME_WIN_OSA, [port])
    if out is None:
        need = "-1743" in (err or "") or "未获得授权" in (err or "") or "not authorized" in (err or "").lower()
        return {"ok": False, "found": 0, "need_auth": need, "error": err}
    f = out.split("|")
    found = int(f[0]) if f and f[0].isdigit() else 0
    method = f[1] if len(f) > 1 else ""
    bounds = f[2] if len(f) > 2 else ""
    wid = f[3] if len(f) > 3 else ""
    diag = "|".join(f[4:]).strip() if len(f) > 4 else ""
    if found and bounds and wid:
        # 记下窗口 id 和原位置，restore 才有依据。窗口已经躺在屏幕外时说明
        # 上一轮收起过，这次读到的是屏幕外坐标，不能拿它覆盖真正的原位置
        # （连续钉住两次会把窗口"还原"到屏幕外）。
        bx = [int(v) for v in bounds.split(",")]
        if bx[2] > 100:
            try:
                BOUNDS_FILE.write_text(json.dumps({"id": int(wid), "bounds": bx}))
                os.chmod(BOUNDS_FILE, 0o600)
            except (OSError, ValueError):
                pass
    return {"ok": found > 0, "found": found, "method": method, "diag": diag or None,
            "error": None if found else "没找到开着本操作台的 Chrome 窗口（是不是换了浏览器？）"}


def main():
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--host", default="127.0.0.1",
                    help="默认只听本机；跨机请用 SSH 转发，不要填 0.0.0.0")
    ap.add_argument("--clip-sync", type=float, default=None,
                    help="Android 剪贴板同步到本机剪贴板的轮询秒数；不传时读 MIRROR_CLIP_SYNC"
                         "（环境变量或 ~/.mirror/mirror.env，都没有就是 0=关闭）。"
                         "Android 10+ 读剪贴板必须临时切到一个无界面输入法，开启后点输入框偶尔会被打断，"
                         "需要自动同步时再设成 3 之类的小值")
    a = ap.parse_args()
    if a.clip_sync is None:            # 环境变量 → mirror.env → 0：不管谁拉起服务都吃到配置
        raw = os.environ.get("MIRROR_CLIP_SYNC") or read_mirror_env().get("MIRROR_CLIP_SYNC") or "0"
        try:
            a.clip_sync = float(raw)
        except ValueError:
            print(f"[clip-sync] MIRROR_CLIP_SYNC={raw!r} 不是数字，按 0（关闭）处理", flush=True)
            a.clip_sync = 0.0
    TOKEN = token()
    if a.clip_sync > 0:
        threading.Thread(target=clip_sync_loop, args=(a.clip_sync,), daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    print(f"mirror_server on http://{a.host}:{a.port}"
          + (f"（Android 剪贴板每 {a.clip_sync:g}s 同步到本机）" if a.clip_sync > 0 else "（剪贴板同步已关闭）"))
    srv.serve_forever()


if __name__ == "__main__":
    main()