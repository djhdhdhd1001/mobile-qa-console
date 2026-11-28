#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓包链路自愈守护（Android + iOS）。

背景：两端 QA 包/系统都把流量绑在抓包代理上——
  Android：设备代理 127.0.0.1:8081 → 依赖 adb reverse + 本机 mitm
  iOS    ：iPhone Wi-Fi 代理 <MacIP>:8082 → 依赖本机 mitm
adb server 重启/拔插会清掉 reverse，mitm 退出则端口消失，两者都会表现为"手机没网"。

本守护每 5 秒检查一次，只做幂等修复：
  - 8081/8082 没在监听 → 以同样参数拉起 mitmdump（CAPTURE_DIR 分端存放流量）
  - Android 设备在线但 reverse 丢了 → 补回 tcp:8081
  - 设备代理被清 → 重设 127.0.0.1:8081
与 app_capture.py 的 start/stop 互不依赖；决定要不要守护哪一端看配置文件：
  ~/.mirror/capture-watch.json   {"android": true, "ios": true}
临时停用：touch ~/.mirror/capture-watch.paused（删除即恢复）
安装/卸载 launchd 守护（macOS）：
  python3 capture_watchdog.py --install
  python3 capture_watchdog.py --uninstall
  python3 capture_watchdog.py --status
日志：~/.mirror/capture-watchdog.log
"""
import argparse
import getpass
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import app_capture as ac  # noqa: E402

BASE = Path.home() / ".mirror"
CONF = BASE / "capture-watch.json"
PAUSED = BASE / "capture-watch.paused"
LOG = BASE / "capture-watchdog.log"
PLIST_TEMPLATE = HERE.parent / "assets" / "capture-watchdog.plist"
LA_DIR = Path.home() / "Library" / "LaunchAgents"
INTERVAL = 5


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
    try:
        if LOG.exists() and LOG.stat().st_size > 2 * 1024 * 1024:
            LOG.replace(LOG.with_suffix(".log.1"))
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def desired() -> dict:
    try:
        d = json.loads(CONF.read_text())
        return {"android": bool(d.get("android", True)), "ios": bool(d.get("ios", True))}
    except (OSError, ValueError):
        return {"android": True, "ios": True}


def spawn(port: int, host: str, side: str) -> bool:
    m = ac.mitmdump()
    if not m:
        log(f"缺少 mitmdump，无法拉起 {side}")
        return False
    d = BASE / side
    d.mkdir(parents=True, exist_ok=True)
    log_dir = BASE / "capture"
    log_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, CAPTURE_DIR=str(d))
    logf = open(log_dir / f"mitm-{side}.log", "ab")
    try:
        subprocess.Popen(
            [m, "--listen-host", host, "--listen-port", str(port),
             "--ignore-hosts", ac.IGNORE_HOSTS, "-s", str(ac.ADDON),
             "--set", "flow_detail=0"],
            stdout=logf, stderr=logf, start_new_session=True, env=env)
    finally:
        logf.close()
    for _ in range(40):
        if ac.port_open(port, host):
            log(f"{side} mitm 已拉起：{host}:{port}")
            return True
        time.sleep(0.1)
    log(f"{side} mitm 拉起失败：{host}:{port}")
    return False


def pick_serial() -> str | None:
    devs = ac.devices()
    if not devs:
        return None
    usb = [d for d in devs if ":" not in d]
    return (usb or devs)[0]


def heal_android() -> None:
    if not ac.port_open(8081):
        spawn(8081, "127.0.0.1", "android")
    serial = pick_serial()
    if not serial:
        return
    r = ac.adb(["reverse", "--list"], serial)
    if "tcp:8081" not in (r.stdout or ""):
        ac.adb(["reverse", "tcp:8081", "tcp:8081"], serial)
        log(f"补回 adb reverse tcp:8081（{serial}）")
    p = ac.adb(["shell", "settings", "get", "global", "http_proxy"], serial)
    if "127.0.0.1:8081" not in (p.stdout or ""):
        ac.adb(["shell", "settings", "put", "global", "http_proxy", "127.0.0.1:8081"], serial)
        log(f"重设设备代理 127.0.0.1:8081（{serial}）")


def heal_ios() -> None:
    host = ac.lan_ip()
    if not host:
        return
    if not ac.port_open(8082, host):
        spawn(8082, host, "ios")


def _label() -> str:
    return f"com.{getpass.getuser()}.capture.watchdog"


def render_plist() -> str:
    """Render launchd plist template with current user, python, and repo paths."""
    tpl = PLIST_TEMPLATE.read_text(encoding="utf-8")
    return (tpl
            .replace("__USER__", getpass.getuser())
            .replace("__PYTHON__", sys.executable)
            .replace("__SCRIPT__", str(Path(__file__).resolve()))
            .replace("__HOME__", str(Path.home())))


def install_launchd() -> int:
    """Install and load launchd agent for the current macOS user."""
    if sys.platform != "darwin":
        print("仅支持 macOS launchd；其他系统请直接后台运行 capture_watchdog.py", file=sys.stderr)
        return 2
    BASE.mkdir(parents=True, exist_ok=True)
    LA_DIR.mkdir(parents=True, exist_ok=True)
    lbl = _label()
    pl = LA_DIR / f"{lbl}.plist"
    pl.write_text(render_plist(), encoding="utf-8")
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{lbl}"], capture_output=True)
    cp = subprocess.run(["launchctl", "bootstrap", domain, str(pl)], capture_output=True, text=True)
    if cp.returncode != 0:
        print(f"launchctl bootstrap 失败：{cp.stderr.strip() or cp.stdout.strip()}", file=sys.stderr)
        return cp.returncode
    subprocess.run(["launchctl", "enable", f"{domain}/{lbl}"], capture_output=True)
    print(f"已安装并启动：{lbl} ({pl})")
    return 0


def uninstall_launchd() -> int:
    """Unload and remove launchd agent for the current macOS user."""
    lbl = _label()
    pl = LA_DIR / f"{lbl}.plist"
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{lbl}"], capture_output=True)
    if pl.exists():
        pl.unlink()
    print(f"已卸载：{lbl}")
    return 0


def status_launchd() -> int:
    """Print launchd status for the capture watchdog."""
    lbl = _label()
    cp = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{lbl}"],
                        capture_output=True, text=True)
    if cp.returncode == 0:
        print(f"运行中：{lbl}")
        return 0
    print(f"未运行：{lbl}")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="抓包链路自愈守护（Android + iOS）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--install", action="store_true", help="生成并加载 macOS launchd 守护")
    g.add_argument("--uninstall", action="store_true", help="卸载 macOS launchd 守护")
    g.add_argument("--status", action="store_true", help="查看 macOS launchd 守护状态")
    g.add_argument("--print-plist", action="store_true", help="打印渲染后的 plist 内容")
    args = ap.parse_args()
    if args.print_plist:
        print(render_plist(), end="")
        return 0
    if args.install:
        return install_launchd()
    if args.uninstall:
        return uninstall_launchd()
    if args.status:
        return status_launchd()

    log("watchdog 启动")
    while True:
        try:
            if PAUSED.exists():
                time.sleep(INTERVAL)
                continue
            d = desired()
            if d["android"]:
                heal_android()
            if d["ios"]:
                heal_ios()
        except Exception as e:  # noqa: BLE001 - 守护不能因单次异常退出
            log(f"异常：{type(e).__name__}: {e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main())