#!/usr/bin/env python3
"""把本 skill 自带的投屏服务端装到本机：~/.mirror 运行时 + 起停命令 + launchd 守护。

用法：
  mirror_bootstrap.py doctor [--json]        # 只体检，不改任何东西
  mirror_bootstrap.py install [--dry-run]    # 安装/升级（幂等）
  mirror_bootstrap.py install --no-launchd   # 不装登录守护（临时用）
  mirror_bootstrap.py uninstall --yes        # 卸载（保留 token 与 mirror.env）

install 做什么：
  1. 探测设备与工具（iOS UDID、Android 序列号、appium/node/iproxy/adb 路径）
  2. 生成 ~/.mirror/mirror.env（已存在则不覆盖，--force 重写）
  3. 拷贝服务端文件到 ~/.mirror，起停脚本到 ~/.mirror/bin
  4. 在 ~/.local/bin 建 restart-mirror / mirror-open 软链
  5. 生成并加载 launchd 守护 com.<用户名>.mirror.watchdog
不做的：装 Appium/Node/adb/Xcode，也不启动任何服务（装完自己跑 restart-mirror）。

退出码：0 成功；2 参数/资产缺失；3 体检不通过（缺关键依赖）；4 安装步骤失败。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
ASSETS = SKILL_DIR / "assets" / "mirror"
HOME = Path.home()
STASH = HOME / ".mirror"
BIN_DIR = STASH / "bin"
USER_BIN = HOME / ".local" / "bin"
LA_DIR = HOME / "Library" / "LaunchAgents"
LOG_DIR = Path("/private/tmp/mirror-logs")
TOKEN = STASH / "token"

RUNTIME_FILES = ["mirror_server.py", "interact.html", "both_live.html", "watchdog.sh", "wda_keepalive.mjs"]
EXEC_FILES = ["restart-mirror", "mirror-open"]
DEFAULTS = {
    "MIRROR_IOS_BUNDLE": "com.example.app",
    "MIRROR_AND_PACKAGE": "com.example.app",
    "MIRROR_AND_ACTIVITY": "com.example.app/com.example.app.MainActivity",
    "MIRROR_WDA_RUNNER": "com.facebook.WebDriverAgentRunner",
}
PORTS = [8899, 4723, 4724, 8100]


class Fail(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return subprocess.CompletedProcess(cmd, 127, "", "")


def which(name: str) -> str | None:
    return shutil.which(name)


def label() -> str:
    return f"com.{getpass.getuser()}.mirror.watchdog"


# ---------- 探测 ----------

def devicectl_devices() -> list[dict]:
    """已配对的 iOS 设备（UDID / 名称 / 系统版本）。"""
    if not which("xcrun"):
        return []
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        tmp = Path(tf.name)
    try:
        run(["xcrun", "devicectl", "list", "devices", "--json-output", str(tmp)], timeout=60)
        data = json.loads(tmp.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    finally:
        tmp.unlink(missing_ok=True)
    out = []
    for d in data.get("result", {}).get("devices", []):
        hw = d.get("hardwareProperties") or {}
        dp = d.get("deviceProperties") or {}
        cp = d.get("connectionProperties") or {}
        if hw.get("udid") and cp.get("pairingState") == "paired":
            out.append({"udid": hw["udid"], "name": dp.get("name") or hw.get("marketingName"),
                        "os": dp.get("osVersionNumber") or ""})
    return out


def wda_runner_bundle(udid: str) -> str:
    """从设备已安装应用里认出 WDA runner（…WebDriverAgentRunner.xctrunner），推 bundle 前缀。"""
    cp = run(["xcrun", "devicectl", "device", "info", "apps", "--device", udid], timeout=120)
    for line in cp.stdout.splitlines():
        cols = [c for c in line.split() if c]
        for c in cols:
            if c.endswith("WebDriverAgentRunner.xctrunner"):
                return c[: -len(".xctrunner")]
    return ""


def android_devices() -> list[dict]:
    adb = which("adb") or str(HOME / "Library/Android/sdk/platform-tools/adb")
    if not Path(adb).exists():
        return []
    cp = run([adb, "devices", "-l"])
    out = []
    for line in cp.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            out.append({"serial": parts[0], "desc": line.strip()})
    return out


def tunnel_script() -> str:
    root = ""
    cp = run(["npm", "root", "-g"], timeout=30)
    if cp.returncode == 0:
        root = cp.stdout.strip()
    for p in (
        HOME / ".appium/node_modules/appium-xcuitest-driver/node_modules/appium-ios-remotexpc/scripts/tunnel-creation.mjs",
        Path(root) / "appium/node_modules/appium-xcuitest-driver/node_modules/appium-ios-remotexpc/scripts/tunnel-creation.mjs" if root else Path(""),
        Path(root) / "appium-ios-remotexpc/scripts/tunnel-creation.mjs" if root else Path(""),
    ):
        if p and p.is_file():
            return str(p)
    base = HOME / ".appium"
    if base.is_dir():
        hits = list(base.glob("**/tunnel-creation.mjs"))
        if hits:
            return str(hits[0])
    return ""


def wda_lib() -> str:
    for p in (
        HOME / ".appium/node_modules/appium-xcuitest-driver/build/lib",
        HOME / "node_modules/appium/node_modules/appium-xcuitest-driver/build/lib",
    ):
        if (p / "device/remote-xpc/facade.js").is_file():
            return str(p)
    return ""


def python_version() -> tuple[int, int, int] | None:
    v = sys.version_info
    return (v.major, v.minor, v.micro)


def port_listening(port: int) -> bool:
    cp = run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], timeout=15)
    return cp.returncode == 0 and bool(cp.stdout.strip())


def launchd_loaded() -> bool:
    cp = run(["launchctl", "print", f"gui/{os.getuid()}/{label()}"], timeout=15)
    return cp.returncode == 0


def installed_state() -> dict:
    missing = [f for f in RUNTIME_FILES if not (STASH / f).exists()]
    missing += [f for f in EXEC_FILES if not (BIN_DIR / f).exists()]
    stale = []
    for f in RUNTIME_FILES:
        a, b = ASSETS / f, STASH / f
        if a.exists() and b.exists() and a.read_bytes() != b.read_bytes():
            stale.append(f)
    return {
        "installed": not missing,
        "missing": missing,
        "outdated": stale,
        "mirror_env": (STASH / "mirror.env").exists(),
        "token": TOKEN.exists(),
        "launchd": launchd_loaded(),
        "label": label(),
    }


def probe() -> dict:
    ios = devicectl_devices()
    ands = android_devices()
    return {
        "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
        "is_macos": platform.system() == "Darwin",
        "python": {"path": sys.executable, "version": ".".join(map(str, python_version() or (0, 0, 0)))},
        "tools": {
            "adb": which("adb"),
            "appium": which("appium"),
            "node": which("node"),
            "iproxy": which("iproxy"),
            "xcrun": which("xcrun"),
            "npm": which("npm"),
        },
        "ios": ios,
        "android": ands,
        "wda_runner": wda_runner_bundle(ios[0]["udid"]) if ios else "",
        "tunnel_script": tunnel_script(),
        "wda_lib": wda_lib(),
        "ports": {p: port_listening(p) for p in PORTS},
        "installed": installed_state(),
        "defaults": DEFAULTS,
    }


# ---------- doctor ----------

def say(ok: bool | None, name: str, detail: str) -> str:
    mark = {True: "\033[32m✔\033[0m", False: "\033[31m✗\033[0m", None: "\033[33m!\033[0m"}[ok]
    return f"  {mark} {name:<12} {detail}"


def cmd_doctor(a) -> int:
    p = probe()
    if a.json:
        print(json.dumps(p, ensure_ascii=False, indent=1))
        return 0

    print("== 环境 ==")
    print(say(p["is_macos"], "平台", p["platform"] + ("" if p["is_macos"] else "（iOS 只能在 macOS 上）")))
    py = python_version() or (0, 0, 0)
    print(say(py >= (3, 8), "python", p["python"]["version"] + "  " + p["python"]["path"]))
    t = p["tools"]
    for name, hint in (("adb", "Android SDK platform-tools"), ("appium", "npm i -g appium"),
                       ("node", "brew install node"), ("iproxy", "brew install libimobiledevice"),
                       ("xcrun", "装 Xcode 命令行工具")):
        print(say(bool(t[name]), name, t[name] or f"未安装（{hint}）"))

    print("== 设备 ==")
    for d in p["ios"]:
        print(say(True, "iOS", f"{d['name']}  {d['os']}  {d['udid']}"))
    if not p["ios"]:
        print(say(False, "iOS", "没有已配对的设备（插线并在设备上信任这台 Mac）"))
    for d in p["android"]:
        print(say(True, "Android", d["serial"]))
    if not p["android"]:
        print(say(False, "Android", "adb devices 为空（插线并打开 USB 调试）"))

    print("== 镜像栈 ==")
    print(say(bool(p["wda_lib"]), "WDA lib", p["wda_lib"] or "找不到 appium-xcuitest-driver（npm i -g appium && appium driver install xcuitest）"))
    print(say(bool(p["tunnel_script"]), "隧道脚本", p["tunnel_script"] or "找不到 tunnel-creation.mjs"))
    print(say(bool(p["wda_runner"]), "WDA runner", p["wda_runner"] or "设备未安装 WDA（首次装 WDA 需 Xcode 编译一次）"))
    ports = p["ports"]
    print(say(None, "端口", "  ".join(f"{k}:{'占用' if v else '空闲'}" for k, v in ports.items())))

    i = p["installed"]
    print("== 安装状态 ==")
    detail = "未安装（跑 install）" if not i["installed"] else (
        "已安装" + (f"，有 {len(i['outdated'])} 个文件可升级" if i["outdated"] else "，文件是最新的"))
    print(say(i["installed"], "~/.mirror", detail))
    print(say(i["mirror_env"], "mirror.env", "已生成" if i["mirror_env"] else "未生成（install 会自动发现设备）"))
    print(say(i["launchd"], "launchd", i["label"] + (" 已加载" if i["launchd"] else " 未加载")))

    print("\n结论：")
    android_ok = bool(p["android"]) and bool(t["adb"]) and bool(t["appium"])
    ios_ok = p["is_macos"] and bool(p["ios"]) and bool(t["appium"]) and bool(t["node"]) \
        and bool(t["iproxy"]) and bool(p["wda_lib"]) and bool(p["tunnel_script"])
    print(f"  Android 全链路：{'可用' if android_ok else '不可用（缺项见上）'}")
    print(f"  iOS 全链路    ：{'可用' if ios_ok else '不可用（缺项见上；iOS 还要求设备已装 WDA、隧道能 sudo）'}")
    return 0


# ---------- install ----------

def backup_path() -> Path:
    d = STASH / f"backup-{datetime.now():%Y%m%d-%H%M%S}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def copy_file(src: Path, dst: Path, backups: list[Path]) -> str:
    if not src.exists():
        raise Fail(2, f"资产缺失：{src}")
    existed = dst.exists()
    if existed and dst.read_bytes() == src.read_bytes():
        return "unchanged"
    if existed:
        shutil.copy2(dst, backups[0] / dst.name)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return "updated" if existed else "created"


def link_cmd(src: Path, dst: Path, backups: list[Path]) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() and Path(os.readlink(dst)) == src:
        return "unchanged"
    if dst.exists() or dst.is_symlink():
        if dst.is_symlink() or dst.is_file():
            target = backups[0] / (dst.name + ".link")
            if not dst.is_symlink():
                shutil.copy2(dst, target)
            else:
                target.write_text(f"was -> {os.readlink(dst)}\n")
            dst.unlink()
    dst.symlink_to(src)
    return "linked"


def qa_tools_dir() -> str:
    """同级 QA 工具脚本目录（与 mobile-qa-console 同级）。

    操作台「QA 工具」面板按这张目录跑白名单脚本；目录不存在就留空，
    面板会显示配置提示而不是报错。
    """
    d = SKILL_DIR.parent / "qa-tools" / "scripts"
    return str(d) if d.is_dir() else ""


def capture_tool_path() -> str:
    """app_capture.py 的绝对路径：操作台「⟳ 重连」用它补回 adb reverse。"""
    f = SKILL_DIR / "scripts" / "app_capture.py"
    return str(f) if f.is_file() else ""


def write_env(p: dict, force: bool) -> str:
    f = STASH / "mirror.env"
    tools = qa_tools_dir()
    capture = capture_tool_path()
    if f.exists() and not force:
        # 老安装的 mirror.env 缺新键：只追加缺的那些，其他手改内容不碰
        text = f.read_text()
        add = []
        if "MIRROR_QA_TOOLS=" not in text:
            add.append("\n# 操作台「QA 工具」面板：qa-tools 白名单脚本目录\n"
                       f"MIRROR_QA_TOOLS={tools}\n")
        if "MIRROR_CAPTURE_TOOL=" not in text:
            add.append("\n# 操作台「⟳ 重连」补回 adb reverse 用：mobile-qa-console 的 app_capture.py\n"
                       f"MIRROR_CAPTURE_TOOL={capture}\n")
        if add:
            with f.open("a") as fh:
                fh.write("".join(add))
            return "kept (+新键)"
        return "kept"
    ios = p["ios"][0] if p["ios"] else {}
    andr = p["android"][0] if p["android"] else {}
    lines = [
        "# mobile-qa-console mirror 本机配置（mirror_bootstrap.py 生成；手改后不会自动更新）",
        "# 设备留空 = 每次运行时自动发现；工具路径留空 = 自动在 PATH 里找",
        "",
        "# 操作台「QA 工具」面板：qa-tools 白名单脚本目录",
        f"MIRROR_QA_TOOLS={tools}",
        "",
        "# 操作台「⟳ 重连」补回 adb reverse 用：mobile-qa-console 的 app_capture.py",
        f"MIRROR_CAPTURE_TOOL={capture}",
        "",
        f"MIRROR_UDID_IOS={ios.get('udid','')}",
        f"MIRROR_IOS_VERSION={ios.get('os','')}",
        f"MIRROR_UDID_AND={andr.get('serial','')}",
        "",
        f"MIRROR_APPIUM={p['tools']['appium'] or ''}",
        f"MIRROR_NODE={p['tools']['node'] or ''}",
        f"MIRROR_IPROXY={p['tools']['iproxy'] or ''}",
        f"MIRROR_WDA_LIB={p['wda_lib']}",
        f"MIRROR_TUNNEL_SCRIPT={p['tunnel_script']}",
        "",
        "# 应用标识（默认示例 App）",
        f"MIRROR_IOS_BUNDLE={DEFAULTS['MIRROR_IOS_BUNDLE']}",
        f"MIRROR_AND_PACKAGE={DEFAULTS['MIRROR_AND_PACKAGE']}",
        f"MIRROR_AND_ACTIVITY={DEFAULTS['MIRROR_AND_ACTIVITY']}",
        "",
        "# 自建 WDA 时改成自己的 runner 前缀（从设备已装应用里自动识别过）",
        f"MIRROR_WDA_RUNNER={p['wda_runner'] or DEFAULTS['MIRROR_WDA_RUNNER']}",
        "",
    ]
    f.write_text("\n".join(lines))
    os.chmod(f, 0o600)
    return "created" if not force else "rewritten"


def plist_text() -> str:
    la = HOME / ".local/bin"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{label()}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>{STASH}/watchdog.sh</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>{la}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>MIRROR_NO_SUDO</key>
    <string>1</string>
  </dict>
  <key>StandardOutPath</key>
  <string>{LOG_DIR}/watchdog.out</string>
  <key>StandardErrorPath</key>
  <string>{LOG_DIR}/watchdog.out</string>
  <key>ProcessType</key>
  <string>Background</string>
  <key>LowPriorityIO</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
</dict>
</plist>
"""


def install_launchd(dry: bool) -> str:
    if platform.system() != "Darwin":
        return "skipped (not macOS)"
    LA_DIR.mkdir(parents=True, exist_ok=True)
    pl = LA_DIR / f"{label()}.plist"
    text = plist_text()
    changed = (not pl.exists()) or pl.read_text() != text
    if dry:
        return "would update" if changed else "unchanged"
    if changed:
        pl.write_text(text)
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{label()}"], timeout=20)
        cp = run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(pl)], timeout=30)
        if cp.returncode != 0:
            err = (cp.stdout + cp.stderr).strip()[:300]
            raise Fail(4, f"launchctl bootstrap 失败：{err}")
        run(["launchctl", "enable", f"gui/{os.getuid()}/{label()}"], timeout=20)
        return "loaded"
    if not launchd_loaded():
        cp = run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(pl)], timeout=30)
        if cp.returncode != 0:
            return "present (not loaded)"
        return "loaded"
    return "unchanged"


def cmd_install(a) -> int:
    if not ASSETS.is_dir():
        raise Fail(2, f"找不到服务端资产目录 {ASSETS}（skill 安装不完整）")

    p = probe()
    py = python_version() or (0, 0, 0)
    if py < (3, 8):
        raise Fail(3, f"python {'.'.join(map(str, py))} 太旧，restart-mirror 至少需要 3.8")

    backups = []
    if not a.dry_run:
        STASH.mkdir(parents=True, exist_ok=True)
        backups.append(backup_path())

    actions = {}
    for f in RUNTIME_FILES:
        actions[f] = copy_file(ASSETS / f, STASH / f, backups) if not a.dry_run else "dry"
    for f in EXEC_FILES:
        dst = BIN_DIR / f
        actions[f] = copy_file(ASSETS / f, dst, backups) if not a.dry_run else "dry"
        if not a.dry_run:
            os.chmod(dst, 0o755)

    env_state = write_env(p, a.force) if not a.dry_run else "dry"
    links = {}
    for f in EXEC_FILES:
        links[f] = link_cmd(BIN_DIR / f, USER_BIN / f, backups) if not a.dry_run else "dry"

    la_state = "skipped" if a.no_launchd else install_launchd(a.dry_run)
    if not a.dry_run:
        LOG_DIR.mkdir(parents=True, exist_ok=True)  # token 由 mirror_server 首次启动生成

    result = {
        "stash": str(STASH),
        "files": actions,
        "env": env_state,
        "links": links,
        "launchd": la_state,
        "backup": str(backups[0]) if backups and any(v in ("updated",) for v in actions.values()) else "",
        "dry_run": a.dry_run,
        "next": "restart-mirror",
    }
    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print("== 安装结果 ==")
        for k, v in list(actions.items()) + list(links.items()):
            print(f"  {k:<20} {v}")
        print(f"  {'mirror.env':<20} {env_state}")
        print(f"  {'launchd':<20} {la_state}")
        if result["backup"]:
            print(f"  旧文件备份：{result['backup']}")
        print("\n下一步：restart-mirror（iOS 会要一次 sudo 密码）")
    return 0


def cmd_uninstall(a) -> int:
    if not a.yes:
        raise Fail(2, "卸载会删除 ~/.mirror 下的服务端文件与守护；确认请加 --yes")
    if platform.system() == "Darwin":
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{label()}"], timeout=20)
        pl = LA_DIR / f"{label()}.plist"
        pl.unlink(missing_ok=True)
    for f in EXEC_FILES:
        dst = USER_BIN / f
        if dst.is_symlink() and str(dst.resolve()).startswith(str(BIN_DIR)):
            dst.unlink()
    for f in RUNTIME_FILES:
        (STASH / f).unlink(missing_ok=True)
    for f in EXEC_FILES:
        (BIN_DIR / f).unlink(missing_ok=True)
    if BIN_DIR.is_dir() and not any(BIN_DIR.iterdir()):
        BIN_DIR.rmdir()
    print("已卸载。保留：~/.mirror/token（密钥）、~/.mirror/mirror.env（本机配置）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="安装/自检镜像服务端（投屏 + 远程操作）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor", help="体检：依赖、设备、安装状态")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("install", help="安装/升级（幂等）")
    p.add_argument("--dry-run", action="store_true", help="只报告，不改任何文件")
    p.add_argument("--no-launchd", action="store_true", help="不装登录守护")
    p.add_argument("--force", action="store_true", help="重写已有 mirror.env")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser("uninstall", help="卸载（保留 token 与 mirror.env）")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(fn=cmd_uninstall)

    a = ap.parse_args()
    try:
        return a.fn(a)
    except Fail as e:
        print(f"ERROR: {e.msg}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())