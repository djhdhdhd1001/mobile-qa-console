#!/usr/bin/env python3
"""抓 App 的接口流量：请求日志（免证书）/ HTTPS 抓包 / 改请求参数。

用法：
  app_capture.py doctor                     # 体检：adb、设备、mitmproxy、CA、当前代理
  app_capture.py install-proxy              # 一次性：在本机 venv 里装 mitmproxy
  app_capture.py start  [--device S] [--port 8081]
  app_capture.py stop
  app_capture.py status
  app_capture.py flows  [--limit 20] [--method POST] [--path SUBSTR] [--host SUBSTR]
                        [--since SEC] [--body] [--json] [--clear]
  app_capture.py rule   add --path SUBSTR [--method M] [--host H] [--set k=v ...]
                        [--remove k ...] [--header "K: V" ...] [--where query|form|json]
                        [--body RAW] [--mock-status 500 --mock-body RAW]
                        [--delay SEC] [--id ID]
  app_capture.py rule   list | rm ID | clear
  app_capture.py logs   [--device S] [--since SEC] [--grep TEXT] [--body] [--json]
                        [--all-pids] [--package PKG] [--clear]
  app_capture.py cert   [--push] [--done]

三种能力：
  logs   读设备 logcat 里 OkHttp 打印的请求/响应——不需要证书，只读，改不了参数
  start  起本机 mitmproxy，设备经 adb reverse 把系统代理指到本机——HTTPS 需要设备一次性信任 CA
  rule   命中规则的请求改参数（JSON / form / query / header）；--mock-* 直接回不请求上游，
         --delay 延后放行——两者用来构造「接口不可用 / 超时 / 迟到」的前置态

产物都在 ~/.mirror/capture/（0700）：flows.jsonl 是抓包记录，rules.json 是改写规则，
mitm.log 是代理日志。flows 里含登录态 token，等同凭据，不要外传、不要进仓库。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
ADDON = SKILL_DIR / "assets" / "capture" / "capture_addon.py"
HOME = Path.home()
BASE = HOME / ".mirror" / "capture"           # 两端共用：venv、CA 副本
DIR = BASE / "android"                        # 当前 --side 的目录，main() 里重设
STATE = DIR / "state.json"
FLOWS = DIR / "flows.jsonl"
RULES = DIR / "rules.json"
MITM_LOG = DIR / "mitm.log"
CA_MARK = DIR / "ca-trusted"
CA_CERT = HOME / ".mitmproxy" / "mitmproxy-ca-cert.cer"
VENV_MITMDUMP = BASE / "venv" / "bin" / "mitmdump"
def _mirror_env_value(key: str) -> str:
    """读 ~/.mirror/mirror.env 里一个键（App 标识等走这里参数化，不写死具体应用）。"""
    try:
        for line in (Path.home() / ".mirror" / "mirror.env").read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


# 被测 App 的 Android 包名：优先 mirror.env 的 MIRROR_AND_PACKAGE，
# 没配就用示例值；改自己的应用只改 mirror.env，不用改脚本。
APP_PACKAGE = _mirror_env_value("MIRROR_AND_PACKAGE") or "com.example.app"
SIDES = ("android", "ios")
# 系统联网探测（captive portal check）要验证的是服务器的真实证书链。被中间人换掉证书后，
# 手机会判定「已连接但无法访问互联网」，整机标成离线，App 跟着报无网络——这些域名不拦。
# 华为机型的探测地址跟原生安卓不一样，不在这里放行就会一直显示离线。
IGNORE_HOSTS = (r"^(connectivitycheck\.gstatic\.com|connectivitycheck\.platform\.hicloud\.com"
                r"|connectivitycheck\.cbg-app\.huawei\.com|clients3\.google\.com|www\.gstatic\.com"
                r"|www\.google\.com|detectportal\.firefox\.com|time\.android\.com)$")


def use_side(side: str) -> None:
    """切换当前操作的端：数据、规则、状态都按端分目录，互不干扰。"""
    global DIR, STATE, FLOWS, RULES, MITM_LOG, CA_MARK
    DIR = BASE / side
    STATE = DIR / "state.json"
    FLOWS = DIR / "flows.jsonl"
    RULES = DIR / "rules.json"
    MITM_LOG = DIR / "mitm.log"
    CA_MARK = DIR / "ca-trusted"


def _state_of(side: str) -> dict:
    try:
        return json.loads((BASE / side / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def auto_side() -> str:
    """有会话在跑就跟着它，否则默认 android。"""
    for s in SIDES:
        st = _state_of(s)
        if st and alive(st.get("pid")):
            return s
    return "android"


def migrate_legacy() -> None:
    """老版本把抓包数据放在 ~/.mirror/capture/ 根下，归到 android/。"""
    target = BASE / "android"
    for name in ("flows.jsonl", "rules.json"):
        old = BASE / name
        if old.exists() and not (target / name).exists():
            target.mkdir(parents=True, exist_ok=True)
            os.chmod(target, 0o700)
            os.replace(old, target / name)
    legacy_state = BASE / "state.json"
    if legacy_state.exists() and not alive(_state_of("android").get("pid")):
        # 老状态对应的是用旧目录起的进程，已经 stop 过就清掉，避免误判
        try:
            data = json.loads(legacy_state.read_text() or "{}")
            legacy_pid = data.get("pid") if isinstance(data, dict) else None
        except (OSError, ValueError):
            # 损坏的旧状态：改名备份（state.json.corrupt-<时间戳>），用默认值继续，不崩
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = BASE / f"state.json.corrupt-{stamp}"
            try:
                os.replace(legacy_state, backup)
                print(f"旧 state.json 已损坏，已备份为 {backup.name}，按无状态继续", file=sys.stderr)
            except OSError:
                print("旧 state.json 已损坏，备份失败，原文件保留，按无状态继续", file=sys.stderr)
            return
        if not alive(legacy_pid):
            legacy_state.unlink(missing_ok=True)


def lan_ip() -> str | None:
    """取本机局域网 IP（iOS 没有 adb reverse，只能走 Wi-Fi 代理）。"""
    for iface in ("en0", "en1"):
        r = run(["ipconfig", "getifaddr", iface])
        ip = r.stdout.strip()
        if r.returncode == 0 and ip:
            return ip
    return None


# ---------------------------------------------------------------- 基础工具

def fatal(msg: str, code: int = 2) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(code)


def run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def adb(args: list[str], serial: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    cmd = ["adb"] + (["-s", serial] if serial else []) + args
    return run(cmd, timeout=timeout)


def devices() -> list[str]:
    out = run(["adb", "devices"]).stdout
    devs = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devs.append(parts[0])
    return devs


def configured_serial() -> str:
    """~/.mirror/mirror.env 的 MIRROR_UDID_AND。安卓无线调试切过去后配的就是 ip:port。"""
    try:
        p = Path.home() / ".mirror" / "mirror.env"
        for line in p.read_text().splitlines():
            if line.startswith("MIRROR_UDID_AND="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def pick_device(arg: str | None) -> str:
    if arg:
        return arg
    devs = devices()
    # USB 线和无线同时连着时同一台手机在 adb 上有两个 serial，按配置的那个走
    want = configured_serial()
    if want and want in devs:
        return want
    if len(devs) == 1:
        return devs[0]
    if not devs:
        fatal("adb 上没有设备：插线、开 USB 调试后再试；安卓要走无线就 mirror_ctl.py wifi on", 3)
    fatal("接了多台设备，用 --device 指定：" + ", ".join(devs), 2)
    return ""  # 不可达


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def write_state(st: dict) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DIR, 0o700)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE)


def alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _kill_pid(pid) -> None:
    """SIGTERM，1.5s 不退再 SIGKILL。"""
    if not alive(pid):
        return
    try:
        os.kill(int(pid), 15)
        for _ in range(15):
            if not alive(pid):
                return
            time.sleep(0.1)
        os.kill(int(pid), 9)
    except OSError:
        pass


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    """探端口。iOS 的代理绑在局域网 IP 上，探 127.0.0.1 会假失败。"""
    try:
        with socket.create_connection((host, int(port)), timeout=0.4):
            return True
    except OSError:
        return False


def tail(path: Path, n: int = 20) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "\n".join(list(deque(f, maxlen=n)))
    except OSError:
        return ""


def mitmdump() -> str | None:
    cands = [
        os.environ.get("CAPTURE_MITMDUMP"),
        str(VENV_MITMDUMP),
        shutil.which("mitmdump"),
        "/Applications/mitmproxy.app/Contents/MacOS/mitmdump",
    ]
    for c in cands:
        if c and Path(c).exists() and os.access(c, os.X_OK):
            return c
    return None


def say(ok: bool | None, name: str, detail: str = "") -> str:
    mark = {True: "✔", False: "✘", None: "•"}[ok]
    return f"  {mark} {name:<16} {detail}".rstrip()


# ---------------------------------------------------------------- doctor

def cmd_doctor(a) -> int:
    critical = True
    print("环境")
    adb_bin = shutil.which("adb")
    print(say(bool(adb_bin), "adb", adb_bin or "未安装（装 Android platform-tools）"))
    critical &= bool(adb_bin)
    devs = devices() if adb_bin else []
    print(say(bool(devs), "设备", ", ".join(devs) or "没有在线设备"))
    critical &= bool(devs)
    serial = devs[0] if devs else None
    if serial:
        pkg = adb(["shell", "pm", "path", APP_PACKAGE], serial).stdout.strip()
        print(say(bool(pkg), "App", f"{APP_PACKAGE} 已安装" if pkg else f"{APP_PACKAGE} 未安装"))
    m = mitmdump()
    print(say(bool(m), "mitmdump", m or "未安装 → app_capture.py install-proxy（或 brew install --cask mitmproxy）"))

    print("抓包")
    print(say(CA_CERT.exists(), "CA 证书", str(CA_CERT) if CA_CERT.exists() else "还没有：跑 app_capture.py cert"))
    print(say(CA_MARK.exists() if CA_MARK.exists() else None, "CA 已确认",
              "已标记为设备已信任" if CA_MARK.exists() else "设备装好证书后跑 app_capture.py cert --done"))
    st = read_state()
    running = bool(st) and alive(st.get("pid")) and port_open(
        st.get("port", 0), st.get("listen_host") or "127.0.0.1")
    print(say(running if st else None, "代理", f"127.0.0.1:{st.get('port')} pid {st.get('pid')}" if running
              else ("有残留状态，跑 stop 清理" if st else "未启动")))
    if serial:
        proxy = adb(["shell", "settings", "get", "global", "http_proxy"], serial).stdout.strip()
        print(say(None, "设备代理", proxy or "null"))
    n, size = 0, 0
    if FLOWS.exists():
        size = FLOWS.stat().st_size
        with open(FLOWS, encoding="utf-8", errors="replace") as f:
            n = sum(1 for _ in f)
    print(say(None, "已抓流量", f"{n} 条 / {size / 1024:.0f} KB" if n else "0 条"))
    print(say(None, "请求日志", "可用：app_capture.py logs（logcat，免证书）"))
    return 0 if critical else 3


# ---------------------------------------------------------------- install-proxy

def cmd_install_proxy(a) -> int:
    m = mitmdump()
    if m:
        print(f"mitmdump 已可用：{m}")
        return 0
    py = a.python
    cands = [py] if py else ["/usr/local/bin/python3.14", "/opt/homebrew/bin/python3.13",
                             "/opt/homebrew/bin/python3.12", "python3.14", "python3.13", "python3.12"]
    chosen = None
    for c in cands:
        p = c if "/" in c else shutil.which(c)
        if not p or not Path(p).exists():
            continue
        r = run([p, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"])
        if r.returncode != 0:
            continue
        mm = tuple(int(x) for x in r.stdout.strip().split("."))
        # mitmproxy 12 要求 3.12+，过新的解释器没有 wheel
        if (3, 12) <= mm <= (3, 14):
            chosen = p
            break
    if not chosen:
        fatal("找不到 3.12–3.14 的 Python。可以改用 `brew install --cask mitmproxy`，"
              "或用 --python 指定解释器", 3)
    print(f"用 {chosen} 建 venv：{DIR / 'venv'}")
    DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DIR, 0o700)
    r = run([chosen, "-m", "venv", str(DIR / "venv")], timeout=180)
    if r.returncode != 0:
        fatal(f"建 venv 失败：{r.stderr.strip()[:400]}", 4)
    print("安装 mitmproxy（首次要下几十 MB，耐心等）…")
    r = subprocess.run([str(VENV_MITMDUMP.parent / "pip"), "install", "-q", "mitmproxy"], timeout=900)
    if r.returncode != 0 or not VENV_MITMDUMP.exists():
        fatal("pip install mitmproxy 失败；可改用 `brew install --cask mitmproxy`", 4)
    print(f"完成：{VENV_MITMDUMP}")
    return 0


# ---------------------------------------------------------------- start / stop

def _clear_old(st: dict, serial: str | None) -> None:
    if not st:
        return
    port = st.get("port")
    pid = st.get("pid")
    if serial and port and serial in devices():
        adb(["shell", "settings", "delete", "global", "http_proxy"], serial)
        adb(["reverse", "--remove", f"tcp:{port}"], serial)
    if alive(pid):
        try:
            os.kill(int(pid), 15)
            for _ in range(30):
                if not alive(pid):
                    break
                time.sleep(0.1)
            if alive(pid):
                os.kill(int(pid), 9)
        except OSError:
            pass
    try:
        STATE.unlink()
    except OSError:
        pass


def _start_ios(a) -> int:
    """iOS 没有 adb reverse：代理监听局域网 IP，iPhone 在 Wi-Fi 里手动指过来。"""
    m = mitmdump()
    if not m:
        fatal("没有 mitmdump：先跑 `app_capture.py install-proxy`（或 brew install --cask mitmproxy）", 3)
    if not ADDON.exists():
        fatal(f"缺 addon 文件：{ADDON}", 2)
    host = a.listen_host or lan_ip()
    if not host:
        fatal("找不到本机局域网 IP：用 --listen-host <Mac 的 Wi-Fi IP> 指定", 2)
    st = read_state()
    if st and alive(st.get("pid")) and st.get("port") == a.port:
        print(f"已在运行：{st.get('listen_host') or host}:{a.port}（pid {st['pid']}）")
        _print_start_hints(None, a.port, "ios", st.get("listen_host") or host)
        return 0
    _clear_old(st, None)
    if port_open(a.port, host):
        fatal(f"端口 {a.port} 已被别的进程占用，换一个 --port", 2)
    DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DIR, 0o700)
    env = dict(os.environ, CAPTURE_DIR=str(DIR))
    logf = open(MITM_LOG, "ab")
    try:
        proc = subprocess.Popen(
            [m, "--listen-host", host, "--listen-port", str(a.port),
             "--ignore-hosts", IGNORE_HOSTS,
             "-s", str(ADDON), "--set", "flow_detail=0"],
            stdout=logf, stderr=logf, start_new_session=True, env=env)
    finally:
        logf.close()
    ok = False
    for _ in range(60):
        if proc.poll() is not None:
            break
        if port_open(a.port, host):
            ok = True
            break
        time.sleep(0.1)
    if not ok:
        try:
            proc.kill()
        except OSError:
            pass
        fatal(f"mitmdump 没起来：\n{tail(MITM_LOG)}", 4)
    write_state({"port": a.port, "pid": proc.pid, "side": "ios",
                 "listen_host": host, "started": time.strftime("%Y-%m-%d %H:%M:%S")})
    print(f"iOS 抓包已启动：{host}:{a.port}（pid {proc.pid}）")
    _print_start_hints(None, a.port, "ios", host)
    return 0


def cmd_start(a) -> int:
    if a.side == "ios":
        return _start_ios(a)
    serial = pick_device(a.device)
    m = mitmdump()
    if not m:
        fatal("没有 mitmdump：先跑 `app_capture.py install-proxy`（或 brew install --cask mitmproxy）", 3)
    if not ADDON.exists():
        fatal(f"缺 addon 文件：{ADDON}", 2)
    st = read_state()
    if st and alive(st.get("pid")) and st.get("port") == a.port:
        # adb server 重启（kill-server、USB 重插、手机掉线重连）会清掉 reverse：
        # 设备上的代理还指着 127.0.0.1，但请求已经到不了本机——App 断网、流量面板也不出新数据。
        # 这里补回 reverse 并重设设备代理，让 start 在「看着还在跑」时也能直接救场。
        r = adb(["reverse", f"tcp:{a.port}", f"tcp:{a.port}"], serial)
        if r.returncode != 0:
            fatal(f"已在运行但补回 adb reverse 失败：{r.stderr.strip()[:300]}", 4)
        adb(["shell", "settings", "put", "global", "http_proxy", f"127.0.0.1:{a.port}"], serial)
        print(f"已在运行：127.0.0.1:{a.port}（pid {st['pid']}），已补回 adb reverse 与设备代理")
        _print_start_hints(serial, a.port, "android")
        return 0
    old_serial = (st or {}).get("serial")
    if old_serial and old_serial not in devices() and not a.force:
        fatal(f"上一场抓包（{old_serial}）不在线，代理可能还挂在它上面。"
              f"插回后重跑 stop，或 `start --force` 覆盖状态（不清那台设备的代理）", 4)
    _clear_old(st, old_serial or serial)
    if port_open(a.port):
        fatal(f"端口 {a.port} 已被别的进程占用，换一个 --port", 2)

    DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DIR, 0o700)
    if MITM_LOG.exists() and MITM_LOG.stat().st_size > 5 * 1024 * 1024:
        MITM_LOG.unlink()
    env = dict(os.environ, CAPTURE_DIR=str(DIR))
    logf = open(MITM_LOG, "ab")
    try:
        proc = subprocess.Popen(
            [m, "--listen-host", "127.0.0.1", "--listen-port", str(a.port),
             "--ignore-hosts", IGNORE_HOSTS,
             "-s", str(ADDON), "--set", "flow_detail=0"],
            stdout=logf, stderr=logf, start_new_session=True, env=env)
    finally:
        logf.close()

    ok = False
    for _ in range(60):
        if proc.poll() is not None:
            break
        if port_open(a.port):
            ok = True
            break
        time.sleep(0.1)
    if not ok:
        try:
            proc.kill()
        except OSError:
            pass
        fatal(f"mitmdump 没起来：\n{tail(MITM_LOG)}", 4)

    r = adb(["reverse", "--remove", f"tcp:{a.port}"], serial)
    r = adb(["reverse", f"tcp:{a.port}", f"tcp:{a.port}"], serial)
    if r.returncode != 0:
        proc.terminate()
        fatal(f"adb reverse 失败：{r.stderr.strip()[:300]}", 4)
    r = adb(["shell", "settings", "put", "global", "http_proxy", f"127.0.0.1:{a.port}"], serial)
    if r.returncode != 0:
        adb(["reverse", "--remove", f"tcp:{a.port}"], serial)
        proc.terminate()
        fatal(f"设设备代理失败：{r.stderr.strip()[:300]}", 4)

    write_state({"port": a.port, "pid": proc.pid, "serial": serial, "side": "android",
                 "started": time.strftime("%Y-%m-%d %H:%M:%S")})
    print(f"抓包已启动：设备 {serial} → 127.0.0.1:{a.port}（pid {proc.pid}）")
    _print_start_hints(serial, a.port, "android")
    return 0


def _print_start_hints(serial: str | None, port: int, side: str, host: str | None = None) -> None:
    if not CA_CERT.exists():
        print("提示：CA 还没生成/安装过，HTTPS 会失败。先跑 `app_capture.py cert` 按提示装一次。")
    elif not CA_MARK.exists():
        print("提示：CA 是否已被设备信任未知。若 App 请求全失败，按 `app_capture.py cert` 的步骤装证书。")
    if side == "ios":
        print(f"iPhone 设置：Wi-Fi → 当前网络 ⓘ → 配置代理 → 手动 → 服务器 {host}，端口 {port}")
        print("CA：iPhone 走上面的代理后，Safari 打开 http://mitm.it 下载并安装，"
              "再到 设置 → 通用 → 关于本机 → 证书信任设置 打开完全信任")
        print("收工：先 stop 再关掉 iPhone 的 Wi-Fi 代理，否则拔掉代理会断网")
    else:
        print("看流量：app_capture.py flows；改参数：app_capture.py rule add --path ... --set k=v")
        print("收工务必 `app_capture.py stop`（清设备代理并关端口）")


def cmd_stop(a) -> int:
    st = read_state()
    if not st:
        print("没有在跑的抓包会话")
        return 0
    port = st.get("port")
    if st.get("side") == "ios":
        _kill_pid(st.get("pid"))
        try:
            STATE.unlink()
        except OSError:
            pass
        print(f"已停止：{st.get('listen_host')}:{port} 已关，mitmdump 已退出")
        print("别忘了在 iPhone 上关掉 Wi-Fi 代理（设置 → Wi-Fi → ⓘ → 配置代理 → 关闭），否则手机会断网")
        return 0
    serial = a.device or st.get("serial")
    proxy = ""
    if serial:
        if serial not in devices():
            print(f"设备 {serial} 不在线：代理没清、状态保留。插回后重跑 stop，"
                  f"否则手机会一直带着 127.0.0.1:{port} 的代理而断网", file=sys.stderr)
            return 4
        adb(["shell", "settings", "delete", "global", "http_proxy"], serial)
        proxy = adb(["shell", "settings", "get", "global", "http_proxy"], serial).stdout.strip()
        adb(["reverse", "--remove", f"tcp:{port}"], serial)
    pid = st.get("pid")
    if alive(pid):
        try:
            os.kill(int(pid), 15)
            for _ in range(30):
                if not alive(pid):
                    break
                time.sleep(0.1)
            if alive(pid):
                os.kill(int(pid), 9)
        except OSError:
            pass
    try:
        STATE.unlink()
    except OSError:
        pass
    print(f"已停止：设备代理={proxy or '未知'}，端口 {port} 已关，mitmdump 已退出")
    return 0


# ---------------------------------------------------------------- status

def cmd_status(a) -> int:
    st = read_state()
    if not st:
        print("抓包：未启动")
    else:
        running = alive(st.get("pid")) and port_open(
            st.get("port", 0), st.get("listen_host") or "127.0.0.1")
        print(f"抓包：{'运行中' if running else '状态残留'}"
              f"  {st.get('listen_host') or '127.0.0.1'}:{st.get('port')}  pid {st.get('pid')}  起于 {st.get('started')}"
              f"  设备 {st.get('serial') or ('iPhone（Wi-Fi 代理）' if st.get('listen_host') else '—')}")
        if not running:
            print("      → 跑 `app_capture.py stop` 清理，再 start")
    if a.side == "ios":
        if st.get("listen_host"):
            print(f"iPhone 代理：{st['listen_host']}:{st.get('port')}（在 iPhone 的 Wi-Fi 设置里核对）")
        serial = None
    else:
        serial = a.device or st.get("serial") or (devices()[0] if len(devices()) == 1 else None)
    if serial and shutil.which("adb"):
        proxy = adb(["shell", "settings", "get", "global", "http_proxy"], serial).stdout.strip()
        rev = adb(["reverse", "--list"], serial).stdout.strip()
        print(f"设备代理：{proxy or 'null'}     reverse：{rev or '无'}")
        if (proxy and proxy not in ("null", ":0")) and not st:
            print("      ⚠ 设备挂着代理但没有本地抓包会话，App 可能断网：settings delete global http_proxy")
        if st and (proxy and proxy not in ("null", ":0")) and not rev:
            print("      ⚠ reverse 丢了（adb server 重启会清掉）：请求发不到代理，流量面板不会出新数据。"
                  "跑 `app_capture.py start --side android` 补回")
    n, size = 0, 0
    if FLOWS.exists():
        size = FLOWS.stat().st_size
        with open(FLOWS, encoding="utf-8", errors="replace") as f:
            n = sum(1 for _ in f)
    print(f"流量：{n} 条 / {size / 1024:.0f} KB    规则：{len(_load_rules().get('rules', []))} 条")
    tls = 0
    if MITM_LOG.exists():
        with open(MITM_LOG, encoding="utf-8", errors="replace") as f:
            for line in deque(f, maxlen=2000):
                if "tls" in line.lower() and ("fail" in line.lower() or "error" in line.lower()):
                    tls += 1
    print(f"TLS 失败（最近日志）：{tls}" + ("  ← 设备没有信任 CA，跑 `app_capture.py cert`" if tls else ""))
    return 0


# ---------------------------------------------------------------- flows

def _load_rules() -> dict:
    try:
        return json.loads(RULES.read_text())
    except (OSError, ValueError):
        return {"rules": []}


def cmd_flows(a) -> int:
    if a.clear:
        if FLOWS.exists():
            FLOWS.write_text("")
        print(f"已清空 {FLOWS}")
        if a.limit <= 0 or not FLOWS.exists() or FLOWS.stat().st_size == 0:
            return 0
    if not FLOWS.exists():
        print("还没有抓到的流量（先 app_capture.py start 并操作 App）")
        return 0
    rows = []
    with open(FLOWS, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if a.since and time.time() - float(rec.get("ts") or 0) > a.since:
                continue
            if a.method and (rec.get("method") or "").upper() != a.method.upper():
                continue
            if a.host and a.host not in (rec.get("host") or ""):
                continue
            if a.path:
                path = (rec.get("path") or "").split("?")[0]
                if a.path.startswith("re:"):
                    if not re.search(a.path[3:], path):
                        continue
                elif a.path not in path:
                    continue
            rows.append(rec)
    if a.limit > 0:
        rows = rows[-a.limit:]
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("没有匹配的流量")
        return 0
    for rec in rows:
        ts = time.strftime("%H:%M:%S", time.localtime(rec.get("ts") or 0))
        status = rec.get("status") if rec.get("status") is not None else ("ERR" if rec.get("error") else "-")
        ms = rec.get("ms")
        ms_s = f"{ms}ms" if ms is not None else "-"
        rule = f"  rule:{rec['rule']}" if rec.get("rule") else ""
        print(f"{ts}  {str(status):>3}  {ms_s:>7}  {rec.get('method', ''):<6} {rec.get('url', '')}{rule}")
        if rec.get("error") and rec.get("status") is None:
            print(f"          error: {rec['error']}")
        if a.body:
            rb = (rec.get("req_body") or "").strip()
            sb = (rec.get("resp_body") or "").strip()
            if rb:
                print("          req : " + rb.replace("\n", "\n                ")[:2000])
            if sb:
                print("          resp: " + sb.replace("\n", "\n                ")[:2000])
            if rec.get("rewritten"):
                print("          edit: " + ", ".join(rec["rewritten"]))
    return 0


# ---------------------------------------------------------------- rule

def cmd_rule(a) -> int:
    data = _load_rules()
    rules = data.setdefault("rules", [])
    if a.action == "list":
        if not rules:
            print("没有规则")
            return 0
        for r in rules:
            flags = []
            if r.get("method"):
                flags.append(r["method"])
            if r.get("host"):
                flags.append("host~" + r["host"])
            if r.get("path"):
                flags.append("path~" + r["path"])
            edits = []
            for k, v in (r.get("set") or {}).items():
                edits.append(f"{k}={v}")
            for k in r.get("remove") or []:
                edits.append(f"-{k}")
            for k, v in (r.get("headers") or {}).items():
                edits.append(f"header:{k}={v}")
            if r.get("body") is not None:
                edits.append("body=<raw>")
            if isinstance(r.get("mock"), dict):
                mock = r["mock"]
                edits.append(f"mock<{mock.get('status', 200)}>")
            if r.get("delay"):
                edits.append(f"delay={float(r['delay']):g}s")
            print(f"{r.get('id', '-'):<10} {' '.join(flags):<40} {' '.join(edits)}"
                  + ("" if r.get("enabled", True) else "  [disabled]"))
        return 0
    if a.action == "clear":
        data["rules"] = []
        _write_rules(data)
        print("规则已清空")
        return 0
    if a.action == "rm":
        if not a.id:
            fatal("rule rm 需要规则 id", 2)
        left = [r for r in rules if r.get("id") != a.id]
        if len(left) == len(rules):
            fatal(f"没有 id 为 {a.id} 的规则", 2)
        data["rules"] = left
        _write_rules(data)
        print(f"已删除 {a.id}")
        return 0
    if a.action == "add":
        if not a.path:
            fatal("rule add 需要 --path（匹配请求路径，子串或 re: 前缀正则）", 2)
        sets = {}
        for kv in a.set or []:
            if "=" not in kv:
                fatal(f"--set 要写成 k=v：{kv}", 2)
            k, v = kv.split("=", 1)
            sets[k] = v
        if not sets and not a.remove and not a.header and a.body is None \
                and a.mock_status is None and a.mock_body is None and a.delay is None:
            fatal("规则没改任何东西：至少给 --set/--remove/--header/--body/"
                  "--mock-status/--mock-body/--delay 之一", 2)
        if a.mock_content_type and a.mock_status is None and a.mock_body is None:
            fatal("--mock-content-type 需要与 --mock-status / --mock-body 同用", 2)
        if a.delay is not None and a.delay < 0:
            fatal("--delay 不能为负数", 2)
        rid = a.id
        if not rid:
            n = 0
            while True:
                rid = f"r{int(time.time() * 1000) % 10 ** 8}" + (f"-{n}" if n else "")
                if all(r.get("id") != rid for r in rules):
                    break
                n += 1
        rule = {"id": rid, "enabled": True,
                "path": a.path}
        if a.method:
            rule["method"] = a.method
        if a.host:
            rule["host"] = a.host
        if a.where:
            rule["where"] = a.where
        if sets:
            rule["set"] = sets
        if a.remove:
            rule["remove"] = a.remove
        if a.header:
            headers = {}
            for h in a.header:
                if ":" not in h:
                    fatal(f"--header 要写成 'K: V'：{h}", 2)
                k, v = h.split(":", 1)
                headers[k.strip()] = v.strip()
            rule["headers"] = headers
        if a.body is not None:
            rule["body"] = a.body
        if a.mock_status is not None or a.mock_body is not None:
            mock = {}
            if a.mock_status is not None:
                mock["status"] = a.mock_status
            if a.mock_body is not None:
                mock["body"] = a.mock_body
            if a.mock_content_type:
                mock["content_type"] = a.mock_content_type
            rule["mock"] = mock
        if a.delay is not None:
            rule["delay"] = a.delay
        rules.append(rule)
        _write_rules(data)
        print(f"已加规则 {rule['id']}：{json.dumps(rule, ensure_ascii=False)}")
        print("规则热加载，下一条命中请求即生效（无需重启代理）")
        return 0
    fatal(f"未知动作 {a.action}", 2)
    return 2


def _write_rules(data: dict) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DIR, 0o700)
    tmp = RULES.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    os.chmod(tmp, 0o600)
    os.replace(tmp, RULES)


# ---------------------------------------------------------------- logs（logcat）

LOG_RE = re.compile(r"^(\d+(?:\.\d+)?)\s+(\d+)\s+(\d+)\s+[VDIWEF]\s+okhttp\.OkHttpClient:\s?(.*)$")
HEADER_RE = re.compile(r"^([A-Za-z0-9_.\-]+):\s?(.*)$")


def _split_block(lines: list[str]) -> tuple[dict, str]:
    """把 okhttp 打印的若干行拆成 headers 与 body。"""
    headers: dict[str, str] = {}
    body: list[str] = []
    in_body = False
    for ln in lines:
        m = HEADER_RE.match(ln)
        if not in_body and m:
            headers[m.group(1)] = m.group(2)
        else:
            in_body = True
            body.append(ln)
    return headers, "\n".join(body).strip()


def _parse_okhttp(lines: list[str]) -> list[dict]:
    entries: list[dict] = []
    cur: dict | None = None
    phase = ""       # req / resp
    buf: list[str] = []

    def close_req():
        nonlocal buf
        if cur is not None:
            cur["req_headers"], cur["req_body"] = _split_block(buf)
        buf = []

    def close_all():
        nonlocal cur, buf
        if cur is not None:
            if phase == "resp":
                cur["resp_headers"], cur["resp_body"] = _split_block(buf)
            entries.append(cur)
        cur, buf, phase = None, [], ""

    for ts, msg in lines:
        if msg.startswith("--> ") and not msg.startswith("--> END"):
            close_all()
            parts = msg[4:].split(" ", 1)
            cur = {"ts": float(ts), "method": parts[0], "url": parts[1] if len(parts) > 1 else "",
                   "req_headers": {}, "req_body": "", "status": None, "ms": None,
                   "resp_headers": {}, "resp_body": ""}
            phase = "req"
        elif msg.startswith("--> END"):
            close_req()
            phase = "reqdone"
        elif msg.startswith("<-- ") and not msg.startswith("<-- END"):
            if cur is not None:
                m = re.match(r"<--\s+(\d{3})\s+\S*\s*(.*?)\s*\((\d+)ms\)", msg)
                cur["status"] = int(m.group(1)) if m else None
                cur["ms"] = int(m.group(3)) if m else None
            phase = "resp"
            buf = []
        elif msg.startswith("<-- END"):
            if cur is not None:
                cur["resp_headers"], cur["resp_body"] = _split_block(buf)
            if cur is not None:
                entries.append(cur)
            cur, buf, phase = None, [], ""
        else:
            if cur is not None:
                buf.append(msg)
    close_all()
    return entries


def cmd_logs(a) -> int:
    serial = pick_device(a.device)
    if a.clear:
        adb(["logcat", "-c"], serial)
        print("已清空设备 logcat 缓冲")
    pid = ""
    if not a.all_pids:
        r = adb(["shell", "pidof", a.package], serial)
        pid = (r.stdout.strip().split() or [""])[0]
    cmd = ["logcat", "-d", "-v", "epoch"]
    if pid:
        cmd += ["--pid", pid]
    cmd += ["-s", "okhttp.OkHttpClient"]
    r = adb(cmd, serial, timeout=90)
    if r.returncode != 0:
        fatal(f"读 logcat 失败：{r.stderr.strip()[:300]}", 4)
    lines = []
    for line in r.stdout.splitlines():
        m = LOG_RE.match(line.strip())
        if m:
            lines.append((m.group(1), m.group(4)))
    entries = _parse_okhttp(lines)
    since = a.since if a.since is not None else 120
    if since:
        cutoff = time.time() - since
        entries = [e for e in entries if e["ts"] >= cutoff]
    if a.grep:
        entries = [e for e in entries
                   if a.grep in json.dumps(e, ensure_ascii=False)]
    if a.json:
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        return 0
    if not entries:
        print("没有匹配的请求（App 没在发请求，或缓冲已滚掉；试试 --since 0）")
        return 0
    for e in entries:
        ts = time.strftime("%H:%M:%S", time.localtime(e["ts"]))
        status = e["status"] if e["status"] is not None else "-"
        ms = f"{e['ms']}ms" if e["ms"] is not None else "-"
        print(f"{ts}  {str(status):>3}  {ms:>7}  {e['method']:<6} {e['url']}")
        if a.body:
            if e["req_body"]:
                print("          req : " + e["req_body"].replace("\n", "\n                ")[:2000])
            if e["resp_body"]:
                print("          resp: " + e["resp_body"].replace("\n", "\n                ")[:2000])
    return 0


# ---------------------------------------------------------------- cert

def _ensure_ca() -> bool:
    if CA_CERT.exists():
        return True
    m = mitmdump()
    if not m:
        return False
    # 用一个空闲端口起一下 mitmdump，生成默认 CA 后即关
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    env = dict(os.environ, CAPTURE_DIR=str(DIR))
    proc = subprocess.Popen([m, "--listen-host", "127.0.0.1", "--listen-port", str(port), "-q"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True, env=env)
    for _ in range(60):
        if CA_CERT.exists():
            break
        time.sleep(0.1)
    proc.terminate()
    return CA_CERT.exists()


def cmd_cert(a) -> int:
    if not _ensure_ca():
        m = mitmdump()
        if not m:
            fatal("没有 mitmdump：先跑 `app_capture.py install-proxy`", 3)
        fatal("没能生成 mitmproxy CA（看看 ~/.mitmproxy 权限）", 4)
    print(f"CA 证书：{CA_CERT}")
    if a.push:
        serial = pick_device(a.device)
        # 有些环境里 adb 读不了 ~/.mitmproxy（点目录），先复制到抓包目录再推
        DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(DIR, 0o700)
        local = DIR / "mitmproxy-ca.crt"
        shutil.copyfile(CA_CERT, local)
        os.chmod(local, 0o644)
        dst = "/sdcard/Download/mitmproxy-ca.crt"
        r = adb(["push", str(local), dst], serial)
        if r.returncode != 0:
            fatal(f"推送失败：{r.stderr.strip()[:300]}", 4)
        print(f"已推到设备：{dst}")
    print("""
在设备上安装（一次性）：
  Android：设置 → 安全 → 更多安全设置 → 加密和凭据 → 从存储设备安装（EMUI 叫这个，不叫「安装证书」）
           → 仍要安装 → 选「下载」里的 mitmproxy-ca.crt → 凭据用途选「VPN 和应用」
           注意：Android 要求先有锁屏密码才能安装用户证书。
  iOS：把 iPhone 的 Wi-Fi 代理指到本机后，Safari 打开 http://mitm.it 下载证书
       → 设置 → 已下载描述文件 → 安装 → 通用 → 关于本机 → 证书信任设置 → 打开完全信任。
装好后跑 `app_capture.py cert --done` 记录状态，然后 `app_capture.py start`。""")
    if a.done:
        DIR.mkdir(parents=True, exist_ok=True)
        CA_MARK.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
        print(f"已标记 CA 已信任：{CA_MARK}")
    return 0


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="抓 App 接口流量：日志 / 抓包 / 改请求参数")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="体检依赖、设备、证书与当前代理").set_defaults(fn=cmd_doctor)

    p = sub.add_parser("install-proxy", help="本机 venv 安装 mitmproxy（一次性）")
    p.add_argument("--python", help="指定构造 venv 的解释器（3.12–3.14）")
    p.set_defaults(fn=cmd_install_proxy)

    p = sub.add_parser("start", help="起代理并把设备流量引到本机")
    p.add_argument("--side", choices=list(SIDES), help="抓哪一端（默认 android；iOS 需 iPhone 连同一 Wi-Fi）")
    p.add_argument("--device", help="adb serial（只有一台时可省略）")
    p.add_argument("--port", type=int, default=None, help="默认 android 8081 / ios 8082")
    p.add_argument("--listen-host", help="iOS 专用：代理监听地址（默认本机 Wi-Fi IP）")
    p.add_argument("--force", action="store_true", help="上一场会话的设备不在线时，覆盖状态（不清它的代理）")
    p.set_defaults(fn=cmd_start)

    p = sub.add_parser("stop", help="清设备代理并关掉代理进程")
    p.add_argument("--side", choices=list(SIDES), help="停哪一端（默认：有会话的一端）")
    p.add_argument("--device", help="adb serial（默认用状态里的）")
    p.set_defaults(fn=cmd_stop)

    p = sub.add_parser("status", help="代理/设备/流量状态一屏")
    p.add_argument("--side", choices=list(SIDES), help="看哪一端")
    p.add_argument("--device", help="adb serial")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("flows", help="看抓到的流量")
    p.add_argument("--side", choices=list(SIDES), help="看哪一端")
    p.add_argument("--limit", type=int, default=20, help="只看最后 N 条；0=全部")
    p.add_argument("--method", help="按方法过滤")
    p.add_argument("--path", help="路径子串；re: 前缀为正则")
    p.add_argument("--host", help="域名子串")
    p.add_argument("--since", type=float, help="只看到现在为止 N 秒内的")
    p.add_argument("--body", action="store_true", help="显示请求/响应体（截断 2KB）")
    p.add_argument("--json", action="store_true", help="原始 JSON")
    p.add_argument("--clear", action="store_true", help="清空 flows.jsonl")
    p.set_defaults(fn=cmd_flows)

    p = sub.add_parser("rule", help="改请求参数的规则（热加载）")
    p.add_argument("action", choices=["add", "list", "rm", "clear"])
    p.add_argument("--side", choices=list(SIDES), help="哪一端的规则")
    p.add_argument("--id")
    p.add_argument("--path", help="路径子串；re: 前缀为正则")
    p.add_argument("--method")
    p.add_argument("--host")
    p.add_argument("--set", action="append", metavar="k=v", help="把参数设成 v，可重复")
    p.add_argument("--remove", action="append", metavar="k", help="删参数，可重复")
    p.add_argument("--header", action="append", metavar="'K: V'", help="改请求头，可重复")
    p.add_argument("--where", choices=["query", "form", "json"], help="改哪里（默认按方法和 Content-Type 推断）")
    p.add_argument("--body", help="整体替换请求体")
    p.add_argument("--mock-status", type=int, help="按此状态码直接回给 App，不请求上游")
    p.add_argument("--mock-body", help="mock 响应体（配合 --mock-status；只给 body 时状态码取 200）")
    p.add_argument("--mock-content-type", help="mock 响应 Content-Type（默认 application/json）")
    p.add_argument("--delay", type=float, help="延迟 N 秒再放行/mock（构造超时、迟到态）")
    p.set_defaults(fn=cmd_rule)

    p = sub.add_parser("logs", help="读 logcat 里的接口日志（免证书，只读）")
    p.add_argument("--device", help="adb serial")
    p.add_argument("--since", type=float, default=120, help="只看到现在为止 N 秒内的（默认 120；0=整段缓冲）")
    p.add_argument("--grep", help="按子串过滤（URL/请求体/响应体）")
    p.add_argument("--body", action="store_true", help="显示请求/响应体")
    p.add_argument("--json", action="store_true")
    p.add_argument("--all-pids", action="store_true", help="不按 App 进程过滤")
    p.add_argument("--package", default=APP_PACKAGE)
    p.add_argument("--clear", action="store_true", help="先清空设备 logcat 缓冲")
    p.set_defaults(fn=cmd_logs)

    p = sub.add_parser("cert", help="生成/推送 mitmproxy CA，打印安装步骤")
    p.add_argument("--side", choices=list(SIDES), help="哪一端（android 用 adb 推送；ios 走 mitm.it）")
    p.add_argument("--device", help="adb serial")
    p.add_argument("--push", action="store_true", help="把 CA 推到设备下载目录")
    p.add_argument("--done", action="store_true", help="标记设备已信任 CA")
    p.set_defaults(fn=cmd_cert)

    a = ap.parse_args()
    if getattr(a, "side", None) is None:
        a.side = auto_side()
    use_side(a.side)
    migrate_legacy()
    if a.cmd == "start" and a.port is None:
        a.port = 8081 if a.side == "android" else 8082
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())