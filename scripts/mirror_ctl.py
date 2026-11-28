#!/usr/bin/env python3
"""双端投屏操作台的命令行客户端：截图 / 点按 / 滑动 / 打字 / 主屏返回。

用法：
  mirror_ctl.py doctor                      # 体检：哪端坏了 + 该跑哪条命令（不改状态）
  mirror_ctl.py status
  mirror_ctl.py info   --side ios|android
  mirror_ctl.py shot   --side ios|android [--out PATH]
  mirror_ctl.py tap    --side ios|android --fx 0.5 --fy 0.8
  mirror_ctl.py swipe  --side ios|android --fx1 .5 --fy1 .8 --fx2 .5 --fy2 .2 [--ms 300]
  mirror_ctl.py keys   --side ios|android --text "hello"
  mirror_ctl.py button --side ios|android --name home|back|return|enter
  mirror_ctl.py clipboard --side android [--set "文本" | --set -]   # 读/写设备剪贴板
  mirror_ctl.py wifi   on|off|status [--port 5555]                  # 安卓无线调试

坐标是**画面百分比**（0–1），不是像素。服务未起时先跑 `restart-mirror`（iOS 需要一次 sudo）。
token 从 ~/.mirror/token 读，等同密码，不要打印或外传。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = os.environ.get("MIRROR_BASE", "http://127.0.0.1:8899")
TOKEN_FILE = Path.home() / ".mirror" / "token"


def token() -> str:
    try:
        return TOKEN_FILE.read_text().strip()
    except OSError as e:
        raise SystemExit(f"读不到 token（{TOKEN_FILE}）：先跑 restart-mirror") from e


def call(path: str, payload: dict | None = None, raw: bool = False, timeout: int = 60):
    url = BASE + path
    data = None
    headers = {"X-K": token()}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return body if raw else json.loads(body or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read()[:400].decode("utf-8", "replace")
        raise SystemExit(f"{path} → HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise SystemExit(f"连不上 {BASE}（{e.reason}）：先跑 restart-mirror") from e


def adb(args: list[str]) -> str:
    try:
        return subprocess.run(["adb", *args], capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


# ---------- 体检用探针（全部短超时、互不依赖） ----------

def _brief(e) -> str:
    if isinstance(e, urllib.error.URLError):
        e = e.reason
    return (str(e) or e.__class__.__name__)[:80]


def get_json(url: str, headers: dict | None = None, timeout: float = 3.0):
    """(ok, data)；失败时 data 是给人看的短错误，不抛异常。"""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 - 连接拒绝 / 超时 / JSON 畸形都算探测失败
        return False, _brief(e)


def tcp_open(port: int, host: str = "127.0.0.1", timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def port_listening(port: int) -> bool:
    try:
        r = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
                           capture_output=True, text=True, timeout=5)
        return r.returncode == 0 and bool(r.stdout.strip())
    except Exception:  # noqa: BLE001
        return False


def adb_snapshot() -> tuple[list[str], list[str]]:
    """(在线设备列表, adb reverse 列表)；adb 缺失或超时都返回空。"""
    try:
        dev = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=6).stdout
        rev = subprocess.run(["adb", "reverse", "--list"], capture_output=True, text=True, timeout=6).stdout
    except Exception:  # noqa: BLE001
        return [], []
    devs = [l.split()[0] for l in dev.splitlines()[1:] if l.strip().endswith("device")]
    return devs, [l.strip() for l in rev.splitlines() if l.strip()]


def wifi_snapshot() -> tuple[str, str]:
    """(en0 的 IP, 当前 SSID)。SSID 只能从 system_profiler 拿，超时就只报 IP。"""
    ip = ""
    try:
        ip = subprocess.run(["ipconfig", "getifaddr", "en0"], capture_output=True,
                            text=True, timeout=3).stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    ssid = ""
    try:
        out = subprocess.run(["system_profiler", "SPAirPortDataType"], capture_output=True,
                             text=True, timeout=8).stdout
    except Exception:  # noqa: BLE001
        return ip, ssid
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if "Current Network Information" in line:
            for nxt in lines[i + 1:i + 3]:
                t = nxt.strip()
                if t.endswith(":") and len(t) > 1:
                    ssid = t[:-1]
                    break
            break
    return ip, ssid


def _sid_from_file(side: str) -> str:
    """网关挂了也要能判断会话死活：直接读 restart-mirror 写的 sid 文件。"""
    name = "sid.txt" if side == "ios" else "sid_and.txt"
    try:
        return (Path("/private/tmp") / name).read_text().strip()
    except OSError:
        return ""


def session_snapshot(tok: str | None) -> dict:
    """side -> (sid, 是否存活)；没有 sid 时存活标记为 None。"""
    sids: dict[str, str] = {}
    if tok:
        ok, data = get_json(BASE + "/api/sids", {"X-K": tok}, 3)
        if ok and isinstance(data, dict):
            sids = {k: (v or "").strip() for k, v in data.items()}
    out = {}
    for side, port in (("ios", 4723), ("android", 4724)):
        sid = sids.get(side) or _sid_from_file(side)
        # /window/rect 不触发渲染，比截图更适合探活（watchdog 用的也是它）
        alive = get_json(f"http://127.0.0.1:{port}/session/{sid}/window/rect", {}, 4)[0] if sid else None
        out[side] = (sid, alive)
    return out


def _row(mark: str, name: str, detail: str) -> None:
    sym = {"ok": "\033[32m✔\033[0m", "bad": "\033[31m✗\033[0m", "warn": "\033[33m!\033[0m"}[mark]
    print(f"  {sym} {name:<10} {detail}")


def _fix(text: str) -> None:
    print(f"    {'':<10} → {text}")


def cmd_doctor(_a) -> int:
    """一屏说清「哪端坏、该跑哪条命令」，不改任何状态。"""
    try:
        tok = token()
    except SystemExit:
        tok = None

    tasks = {
        "gateway": lambda: get_json(BASE + "/api/ping", {"X-K": tok} if tok else {}, 3),
        "appium_ios": lambda: get_json("http://127.0.0.1:4723/status", {}, 3),
        "appium_and": lambda: get_json("http://127.0.0.1:4724/status", {}, 3),
        "wda": lambda: get_json("http://127.0.0.1:8100/status", {}, 3),
        "tunnel": lambda: get_json("http://localhost:42314/remotexpc/tunnels", {}, 3),
        "iproxy": lambda: tcp_open(8100),
        "adb": adb_snapshot,
        "wifi": wifi_snapshot,
        "mitm": lambda: port_listening(8082),
        "sessions": lambda: session_snapshot(tok),
    }
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        futs = {k: ex.submit(fn) for k, fn in tasks.items()}
        res = {k: f.result() for k, f in futs.items()}

    gateway_up = bool(res["gateway"][0])
    sess = res["sessions"]

    ios_issues: list[str] = []
    if not res["appium_ios"][0]:
        ios_issues.append("Appium 4723 未响应")
    tunnel_ok, tun = res["tunnel"]
    active = 0
    if tunnel_ok and isinstance(tun, dict):
        try:
            active = int((tun.get("metadata") or {}).get("activeTunnels") or 0)
        except (TypeError, ValueError):
            active = 0
    if active < 1:
        ios_issues.append("RemoteXPC 隧道已断（需要一次 sudo）")
    if not res["iproxy"]:
        ios_issues.append("iproxy 8100 未监听")
    elif not res["wda"][0]:
        ios_issues.append("WDA 未就绪")
    sid_ios, alive_ios = sess.get("ios", ("", None))
    if res["appium_ios"][0]:
        if not sid_ios:
            ios_issues.append("没有会话记录")
        elif alive_ios is False:
            ios_issues.append(f"会话 {sid_ios[:8]}… 已死")

    and_issues: list[str] = []
    if not res["appium_and"][0]:
        and_issues.append("Appium 4724 未响应")
    devs, revs = res["adb"]
    if not devs:
        and_issues.append("adb 没有在线设备")
    sid_and, alive_and = sess.get("android", ("", None))
    if res["appium_and"][0]:
        if not sid_and:
            and_issues.append("没有会话记录")
        elif alive_and is False:
            and_issues.append(f"会话 {sid_and[:8]}… 已死")

    print("== 投屏栈 ==")
    _row("ok" if gateway_up else "bad", "gateway",
         f"{BASE} 在线" if gateway_up else f"{BASE} 不可达")
    if ios_issues:
        _row("bad", "ios", " · ".join(ios_issues))
        _fix("restart-mirror --ios")
    else:
        _row("ok", "ios", f"appium · WDA · 隧道 · 会话 {sid_ios[:8]}…")
    if and_issues:
        _row("bad", "android", " · ".join(and_issues))
        _fix("restart-mirror --android")
    else:
        _row("ok", "android", f"appium · 设备 {devs[0]} · 会话 {sid_and[:8]}…")

    print("\n== 设备与网络 ==")
    ip, ssid = res["wifi"]
    if ip.startswith("172.20.10."):
        _row("warn", "wifi", f"{ssid or 'iPhone 热点'} · {ip} —— Mac 连在 iPhone 热点上，手机代理会不可达")
        _fix("切回手机所在的 Wi-Fi，或关掉该热点的自动加入")
    else:
        _row("ok" if ip else "warn", "wifi", f"{ssid or '未知 SSID'} · {ip or 'en0 无 IP'}")

    print("\n== 抓包 ==")
    _row("ok" if res["mitm"] else "warn", "ios proxy",
         "端口 8082 监听中" if res["mitm"] else "mitm 未监听 8082（抓 iOS 前跑 app_capture.py start --side ios）")
    rev = next((r for r in revs if "tcp:8081" in r), "")
    _row("ok" if rev else "warn", "android",
         "tcp:8081 已转发（adb reverse）" if rev
         else "没有 tcp:8081 reverse（抓安卓前跑 app_capture.py start --side android）")

    problems = []
    if not gateway_up:
        problems.append("restart-mirror（投屏服务不可达）")
    if ios_issues:
        problems.append("restart-mirror --ios")
    if and_issues:
        problems.append("restart-mirror --android")
    print()
    if problems:
        print("结论：需要处理 → " + "；".join(dict.fromkeys(problems)))
        return 1
    print("结论：投屏栈正常，不用重启。")
    return 0


def cmd_status(_a) -> int:
    try:
        ping = call("/api/ping", timeout=5)
    except SystemExit as e:
        print(f"gateway  : down — {e}")
    else:
        print(f"gateway  : {BASE} {'ok' if ping.get('ok') else 'unexpected'}")
    try:
        sids = call("/api/sids", timeout=10)
    except SystemExit as e:
        print(f"sessions : {e}")
        return 0
    for side in ("ios", "android"):
        sid = sids.get(side)
        if not sid:
            print(f"{side:8s} : 无会话")
            continue
        try:
            info = call(f"/api/{side}/info", timeout=15)
            print(f"{side:8s} : {info.get('width')}x{info.get('height')} sid={sid[:8]}…")
        except SystemExit as e:
            print(f"{side:8s} : 会话不可用 — {e}")
    online = [l.split()[0] for l in adb(["devices"]).splitlines()[1:] if l.strip().endswith("device")]
    print(f"adb      : {online or '无设备'}")
    return 0


def cmd_info(a) -> int:
    print(json.dumps(call(f"/api/{a.side}/info"), ensure_ascii=False))
    return 0


def cmd_shot(a) -> int:
    blob = call(f"/api/{a.side}/shot", raw=True, timeout=90)
    out = Path(a.out) if a.out else Path(f"/tmp/mirror-{a.side}.png")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(blob)
    print(out)
    return 0


def cmd_tap(a) -> int:
    print(json.dumps(call(f"/api/{a.side}/tap", {"fx": a.fx, "fy": a.fy}), ensure_ascii=False))
    return 0


def cmd_swipe(a) -> int:
    print(json.dumps(call(f"/api/{a.side}/swipe", {
        "fx1": a.fx1, "fy1": a.fy1, "fx2": a.fx2, "fy2": a.fy2, "ms": a.ms,
    }), ensure_ascii=False))
    return 0


def cmd_keys(a) -> int:
    print(json.dumps(call(f"/api/{a.side}/keys", {"text": a.text}), ensure_ascii=False))
    return 0


def cmd_button(a) -> int:
    print(json.dumps(call(f"/api/{a.side}/button", {"name": a.name}), ensure_ascii=False))
    return 0


def cmd_clipboard(a) -> int:
    """不带 --set 是读设备剪贴板；--set - 从标准输入读，适合管道。"""
    if a.set is not None:
        text = sys.stdin.read() if a.set == "-" else a.set
        call(f"/api/{a.side}/clipboard", {"text": text})
        print(f"已写入 {a.side} 剪贴板（{len(text)} 字符）")
        return 0
    r = call(f"/api/{a.side}/clipboard")
    text = r.get("text") or ""
    if not text:
        print("（设备剪贴板为空）", file=sys.stderr)
        return 0
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


# ---------- Android 无线调试 ----------
# 无线 serial 形如 192.168.1.23:5555，和 USB serial 一样能传给 adb/-s 和 Appium 的
# appium:udid。切过去之后必须把它写进 mirror.env，否则拔线就找不到设备了。

ENV_FILE = Path.home() / ".mirror" / "mirror.env"


def _env_get(key: str) -> str:
    try:
        for line in ENV_FILE.read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def _env_set(key: str, value: str) -> None:
    """只改这一行，其余原样保留 —— mirror.env 里还有手改过的包名、路径等配置。"""
    lines: list[str] = []
    try:
        lines = ENV_FILE.read_text().splitlines()
    except OSError:
        pass
    out, done = [], False
    for line in lines:
        if line.startswith(key + "="):
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text("\n".join(out) + "\n")


def _adb_devices() -> list[tuple[str, str]]:
    """[(serial, state)]，state 通常是 device / offline / unauthorized。"""
    devs = []
    for line in adb(["devices"]).splitlines()[1:]:
        f = line.split()
        if len(f) >= 2:
            devs.append((f[0], f[1]))
    return devs


def _device_wifi_ip(serial: str) -> str:
    """设备当前的 Wi-Fi 地址：`ip route` 里 dev wlanX 那条的 src。"""
    for line in adb(["-s", serial, "shell", "ip", "route"]).splitlines():
        f = line.split()
        if "wlan" in line and "src" in f:
            i = f.index("src")
            if i + 1 < len(f):
                return f[i + 1]
    return ""


def cmd_wifi(a) -> int:
    """安卓无线调试：on 切到 Wi-Fi、off 切回 USB、status 看当前状态。"""
    if a.action == "status":
        want = _env_get("MIRROR_UDID_AND")
        print(f"mirror.env  MIRROR_UDID_AND = {want or '（空，每次自动发现）'}")
        devs = _adb_devices()
        if not devs:
            print("adb devices：没有设备")
            return 1
        for serial, state in devs:
            kind = "无线" if ":" in serial else "USB"
            mark = " ←配置" if serial == want else ""
            print(f"  {serial:24} {state:10} {kind}{mark}")
        return 0

    if a.action == "off":
        targets = [s for s, _ in _adb_devices() if ":" in s]
        want = _env_get("MIRROR_UDID_AND")
        if want and ":" in want and want not in targets:
            targets.append(want)
        for s in targets:
            adb(["-s", s, "usb"])        # 把设备上的 adbd 切回 USB 模式
            adb(["disconnect", s])
        _env_set("MIRROR_UDID_AND", "")
        if targets:
            print(f"已断开无线：{', '.join(targets)}")
        else:
            print("没有发现无线连接")
        print(f"已清空 {ENV_FILE.name} 里的 MIRROR_UDID_AND（恢复自动发现，重新插 USB 即可）")
        return 0

    # on：用 USB 那台做切换（无线地址不能拿来跑 tcpip）
    devs = [(s, st) for s, st in _adb_devices() if st == "device"]
    if not devs:
        print("没有在线设备：先用 USB 连上手机并打开「USB 调试」", file=sys.stderr)
        return 4
    usb = [s for s, _ in devs if ":" not in s]
    src = usb[0] if usb else devs[0][0]
    ip = _device_wifi_ip(src)
    if not ip:
        print(f"读不到 {src} 的 Wi-Fi 地址：确认手机连着 Wi-Fi（不是只用移动数据）", file=sys.stderr)
        return 4
    serial = f"{ip}:{a.port}"
    out = adb(["-s", src, "tcpip", str(a.port)])
    if "restarting" not in out.lower() and out:
        print(f"adb tcpip 返回：{out}", file=sys.stderr)
    time.sleep(2)                        # adbd 重启要等一下才能连
    detail = adb(["connect", serial])
    for _ in range(10):
        if any(s == serial and st == "device" for s, st in _adb_devices()):
            break
        time.sleep(1)
    else:
        print(f"连不上 {serial}：{detail or 'adb connect 无输出'}。"
              "确认手机和 Mac 在同一个 Wi-Fi、路由器没开 AP 隔离", file=sys.stderr)
        return 4
    _env_set("MIRROR_UDID_AND", serial)
    print(f"已切到无线：{serial}")
    print(f"  已写入 {ENV_FILE} 的 MIRROR_UDID_AND，之后 restart-mirror 会自动重连")
    print("  现在可以拔掉 USB 线；掉了就跑 restart-mirror，它会先 adb connect 再建会话")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="投屏操作台命令行客户端")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="体检：哪端坏了 + 该跑哪条命令").set_defaults(fn=cmd_doctor)
    sub.add_parser("status", help="网关 / 会话 / 设备一屏状态").set_defaults(fn=cmd_status)

    p = sub.add_parser("info", help="画面宽高")
    p.add_argument("--side", required=True, choices=["ios", "android"])
    p.set_defaults(fn=cmd_info)

    p = sub.add_parser("shot", help="截一帧")
    p.add_argument("--side", required=True, choices=["ios", "android"])
    p.add_argument("--out")
    p.set_defaults(fn=cmd_shot)

    p = sub.add_parser("tap", help="点按（百分比坐标）")
    p.add_argument("--side", required=True, choices=["ios", "android"])
    p.add_argument("--fx", type=float, required=True)
    p.add_argument("--fy", type=float, required=True)
    p.set_defaults(fn=cmd_tap)

    p = sub.add_parser("swipe", help="滑动（百分比坐标）")
    p.add_argument("--side", required=True, choices=["ios", "android"])
    for k in ("fx1", "fy1", "fx2", "fy2"):
        p.add_argument(f"--{k}", type=float, required=True)
    p.add_argument("--ms", type=int, default=300)
    p.set_defaults(fn=cmd_swipe)

    p = sub.add_parser("keys", help="打字（目标输入框需已聚焦）")
    p.add_argument("--side", required=True, choices=["ios", "android"])
    p.add_argument("--text", required=True)
    p.set_defaults(fn=cmd_keys)

    p = sub.add_parser("button", help="home / back / return / enter")
    p.add_argument("--side", required=True, choices=["ios", "android"])
    p.add_argument("--name", required=True)
    p.set_defaults(fn=cmd_button)

    p = sub.add_parser("clipboard", help="读/写设备剪贴板（iOS 真机不支持）")
    p.add_argument("--side", required=True, choices=["ios", "android"])
    p.add_argument("--set", nargs="?", const="", default=None,
                   help='写入这段文本；写 "-" 表示从标准输入读。不带此参数则读出设备剪贴板')
    p.set_defaults(fn=cmd_clipboard)

    p = sub.add_parser("wifi", help="安卓无线调试：切到 Wi-Fi / 切回 USB / 看状态")
    p.add_argument("action", choices=["on", "off", "status"])
    p.add_argument("--port", type=int, default=5555, help="无线 adb 端口（默认 5555）")
    p.set_defaults(fn=cmd_wifi)

    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())