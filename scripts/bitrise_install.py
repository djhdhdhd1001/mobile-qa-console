#!/usr/bin/env python3
"""从 Bitrise public install page 下载并安装测试包（Android APK / iOS IPA）。

用法：
  bitrise_install.py --url <public-install-page URL> [--platform auto|android|ios]
                     [--device <adb serial | iOS UDID>] [--out DIR] [--no-install] [--json]

只做三件事：拿元数据 → 下载 → 安装并回读版本。不启动 App、不改设备设置。

退出码：0 成功；2 链接/参数不合法；3 下载失败；4 安装失败；5 装完版本与包不一致。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
BITRISE = "https://app.bitrise.io"


class Fail(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def ssl_ctx() -> ssl.SSLContext:
    """macOS 上 python.org 的 Python 常不带根证书，优先用 certifi，其次系统 bundle。"""
    for ca in (
        (lambda: __import__("certifi").where())(),
        "/etc/ssl/cert.pem",
    ):
        try:
            if ca and os.path.exists(ca):
                return ssl.create_default_context(cafile=ca)
        except Exception:  # noqa: BLE001
            continue
    return ssl.create_default_context()


def article_json_url(url: str) -> str:
    """把 public install page 地址规约成 .json 元数据地址。"""
    u = url.strip()
    if u.endswith(".json"):
        return u
    parsed = urllib.parse.urlparse(u)
    if "app.bitrise.io" not in parsed.netloc:
        raise Fail(2, f"不是 Bitrise 地址：{u}")
    path = parsed.path.rstrip("/")
    # /app/{app}/installable-artifacts/{artifact}/public-install-page/{token}
    if not re.search(r"/public-install-page/[^/]+$", path):
        raise Fail(
            2,
            "需要 public install page 地址（…/public-install-page/<token>），"
            f"当前是：{path}",
        )
    return urllib.parse.urlunparse(parsed._replace(path=path + ".json", query="", fragment=""))


def fetch_meta(json_url: str) -> dict:
    req = urllib.request.Request(json_url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=ssl_ctx()) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Fail(2, "元数据 404：链接已失效或不是 public install page") from e
        if e.code in (401, 403):
            raise Fail(2, f"元数据 {e.code}：该 artifact 不是公开安装页（需要登录）") from e
        raise Fail(2, f"元数据 HTTP {e.code}") from e
    art = data.get("artifact") or {}
    if not art.get("download_url"):
        raise Fail(2, "元数据里没有 download_url（artifact 可能已过期）")
    return art


def pick_platform(art: dict, want: str) -> str:
    plat = (art.get("platform") or "").lower()
    if want == "auto":
        if plat in ("android", "ios"):
            return plat
        ext = (art.get("filename_ext") or "").lower()
        by_ext = {"apk": "android", "ipa": "ios"}.get(ext.lstrip("."))
        if not by_ext:
            # 注意：这里必须 raise，不能 return Fail(...)——Fail 是异常，
            # return 会把它当成平台名字串下去，后续流程误进 iOS 分支。
            raise Fail(2, f"未知平台：{plat or ext}")
        return by_ext
    if want != plat:
        raise Fail(2, f"要求 {want}，但该 artifact 是 {plat or '未知'}")
    return want


def download(art: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / (art.get("filename") or "artifact.bin")
    req = urllib.request.Request(art["download_url"], headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=600, context=ssl_ctx()) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    except Exception as e:  # noqa: BLE001
        raise Fail(3, f"下载失败：{type(e).__name__}: {e}") from e
    size = dest.stat().st_size
    expect = art.get("file_size_bytes")
    if expect and size != expect:
        raise Fail(3, f"下载不完整：{size} != {expect} bytes")
    return dest


def android_devices() -> list[dict]:
    cp = run(["adb", "devices", "-l"])
    out = []
    for line in cp.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            out.append({"serial": parts[0], "desc": line.strip()})
    return out


def android_version(serial: str, pkg: str) -> dict:
    cp = run(["adb", "-s", serial, "shell", "dumpsys", "package", pkg])
    m_name = re.search(r"versionName=(\S+)", cp.stdout)
    m_code = re.search(r"versionCode=(\d+)", cp.stdout)
    return {
        "version_name": m_name.group(1) if m_name else None,
        "version_code": m_code.group(1) if m_code else None,
    }


def install_android(apk: Path, device: str | None, pkg: str) -> dict:
    devices = android_devices()
    if device:
        serials = [d["serial"] for d in devices]
        if device not in serials:
            raise Fail(4, f"adb 里没有设备 {device}；在线：{serials or '无'}")
    else:
        if not devices:
            raise Fail(4, "没有在线的 adb 设备")
        if len(devices) > 1:
            raise Fail(4, f"多台设备，用 --device 指定：{[d['serial'] for d in devices]}")
        device = devices[0]["serial"]
    before = android_version(device, pkg)
    cp = run(["adb", "-s", device, "install", "-r", str(apk)], timeout=600)
    if cp.returncode != 0 or "Success" not in cp.stdout:
        raise Fail(4, f"adb install 失败：{(cp.stdout + cp.stderr).strip()[:400]}")
    after = android_version(device, pkg)
    return {"device": device, "before": before, "after": after}


def ios_devices() -> list[dict]:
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
        hw = d.get("hardwareProperties", {})
        conn = d.get("connectionProperties", {})
        out.append(
            {
                "udid": hw.get("udid"),
                "name": d.get("deviceProperties", {}).get("name"),
                "model": hw.get("marketingName"),
                "paired": conn.get("pairingState") == "paired",
                "available": d.get("connectionProperties", {}).get("tunnelState") == "connected"
                or conn.get("transportType") in ("wired", "localNetwork"),
            }
        )
    return [d for d in out if d.get("udid")]


def ios_app_version(udid: str, bundle_id: str) -> dict:
    cp = run(["xcrun", "devicectl", "device", "info", "apps", "--device", udid], timeout=180)
    for line in cp.stdout.splitlines():
        if bundle_id and bundle_id in line:
            cols = [c for c in re.split(r"\s{2,}", line.strip()) if c]
            # 形如: ExampleApp  com.example.app  1.0.0  1
            tail = cols[2:] if len(cols) > 2 else []
            return {"version_name": tail[0] if tail else None, "version_code": tail[1] if len(tail) > 1 else None}
    return {"version_name": None, "version_code": None}


def install_ios(ipa: Path, device: str | None, bundle_id: str) -> dict:
    devices = ios_devices()
    if device:
        # 精确匹配优先；前缀只在唯一匹配时才接受，多台撞车必须报错并列出候选，不许静默选错
        exact = [d for d in devices if d["udid"] == device]
        if exact:
            udid = exact[0]["udid"]
        else:
            hit = [d for d in devices if d["udid"].startswith(device)]
            if not hit:
                raise Fail(4, f"没有找到设备 {device}；在线：{[d['udid'] for d in devices] or '无'}")
            if len(hit) > 1:
                raise Fail(
                    4,
                    f"设备 {device} 是多台设备 UDID 的公共前缀，请给完整 UDID；"
                    f"候选：{[d['udid'] for d in hit]}",
                )
            udid = hit[0]["udid"]
    else:
        usable = [d for d in devices if d["paired"]]
        if not usable:
            raise Fail(4, "没有已配对的 iOS 设备（xcrun devicectl list devices）")
        if len(usable) > 1:
            raise Fail(4, f"多台设备，用 --device 指定：{[d['udid'] for d in usable]}")
        udid = usable[0]["udid"]
    before = ios_app_version(udid, bundle_id)
    cp = run(["xcrun", "devicectl", "device", "install", "app", "--device", udid, str(ipa)], timeout=600)
    if cp.returncode != 0:
        blob = (cp.stdout + cp.stderr).strip()
        hint = ""
        if re.search(r"provisioning profile|not.*(support|compatible)|device.*not.*registered", blob, re.I):
            hint = "（该 UDID 不在包的描述文件里：让打包方把设备注册进 ad-hoc profile，或换 enterprise/development 包）"
        raise Fail(4, f"devicectl install 失败{hint}：{blob[:400]}")
    after = ios_app_version(udid, bundle_id)
    return {"device": udid, "before": before, "after": after}


def main() -> int:
    ap = argparse.ArgumentParser(description="从 Bitrise public install page 下载并安装测试包")
    ap.add_argument("--url", required=True, help="Bitrise public install page 地址（…/public-install-page/<token>）")
    ap.add_argument("--platform", default="auto", choices=["auto", "android", "ios"])
    ap.add_argument("--device", default=None, help="adb serial 或 iOS UDID；只有一台设备时可省略")
    ap.add_argument("--out", default=None, help="下载目录，默认临时目录")
    ap.add_argument("--no-install", action="store_true", help="只下载，不安装")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = ap.parse_args()

    try:
        json_url = article_json_url(args.url)
        art = fetch_meta(json_url)
        platform = pick_platform(art, args.platform)
        out_dir = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="bitrise-pkg-"))
        path = download(art, out_dir)

        result = {
            "platform": platform,
            "app": art.get("app_name"),
            "version": art.get("formatted_version") or art.get("version"),
            "version_code": art.get("version_code"),
            "branch": art.get("branch"),
            "build_number": art.get("build_number"),
            "bundle_or_package": art.get("store_app_id"),
            "filename": path.name,
            "path": str(path),
            "size_bytes": art.get("file_size_bytes"),
            "downloaded": True,
            "installed": False,
        }

        if not args.no_install:
            if platform == "android":
                pkg = art.get("store_app_id") or ""
                if not pkg:
                    raise Fail(4, "元数据缺 store_app_id，无法校验安装结果")
                result.update(install_android(path, args.device, pkg))
            else:
                bundle = art.get("store_app_id") or ""
                result.update(install_ios(path, args.device, bundle))
            result["installed"] = True

            after = (result.get("after") or {}).get("version_name")
            want = art.get("version")
            if after and want and after != want:
                raise Fail(5, f"装完版本 {after} 与包版本 {want} 不一致")

        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=1))
        else:
            print(f"{result['app']} {result['version']} ({result['branch']} #{result['build_number']})")
            print(f"  {platform} → {result['path']}")
            if result["installed"]:
                b, a = result.get("before") or {}, result.get("after") or {}
                print(f"  device {result['device']}")
                print(f"  before {b.get('version_name')} ({b.get('version_code')})"
                      f" → after {a.get('version_name')} ({a.get('version_code')})")
        return 0
    except Fail as e:
        print(f"ERROR: {e.msg}", file=sys.stderr)
        return e.code
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())