# 在新机器上搭一套 mirror（链路 B 的服务端）

链路 B 的 `mirror_ctl.py` 只是客户端，它连的 `127.0.0.1:8899` 服务端由本 skill 的 `assets/mirror/` 提供。新机器上跑一次 bootstrap 即可，不用手工拼。

## 前置依赖

| 依赖 | 用途 | 安装 |
|---|---|---|
| macOS + Xcode 命令行工具 | iOS：devicectl / 隧道 / WDA | App Store 装 Xcode |
| Python ≥ 3.8 | 服务端与脚本 | 系统自带或 `brew install python` |
| Node.js | Appium 与 WDA keepalive | `brew install node` |
| Appium + driver | 双端自动化 | `npm i -g appium && appium driver install xcuitest && appium driver install uiautomator2` |
| iproxy | 8100 端口转发到 WDA | `brew install libimobiledevice` |
| adb | Android | Android SDK platform-tools |
| 手机 | 一台 iOS、一台 Android（有哪台用哪台） | USB 线 + 已登录测试账号 |

## 三条命令

```bash
scripts/mirror_bootstrap.py doctor            # 体检，只看不改
scripts/mirror_bootstrap.py install           # 安装/升级（幂等）
scripts/mirror_bootstrap.py uninstall --yes   # 卸载（保留 token 与 mirror.env）
```

doctor 逐项列出缺什么、两端各自能不能跑通；`--json` 输出给脚本用。

## install 装了什么

| 内容 | 位置 |
|---|---|
| 服务端与页面（mirror_server.py / interact.html / both_live.html / watchdog.sh / wda_keepalive.mjs） | `~/.mirror/` |
| 起停命令（restart-mirror / mirror-open） | `~/.mirror/bin/`，并在 `~/.local/bin/` 建软链 |
| 本机配置 | `~/.mirror/mirror.env`（0600） |
| 登录守护 | `~/Library/LaunchAgents/com.<用户名>.mirror.watchdog.plist` |
| 旧文件备份 | `~/.mirror/backup-<时间戳>/` |

- 重复跑 = 升级：只覆盖内容有变化的文件，覆盖前先备份。
- `--no-launchd` 不装守护；`--force` 重写已有 `mirror.env`；`--dry-run` 只报告不改文件。
- install **不启动任何服务**，装完自己跑 `restart-mirror`。

## mirror.env

install 探测后生成，可手改；留空的项在每次运行时自动发现。

| 键 | 说明 |
|---|---|
| `MIRROR_UDID_IOS` / `MIRROR_IOS_VERSION` | iPhone 的 UDID 与系统版本 |
| `MIRROR_UDID_AND` | Android 序列号（`adb devices`） |
| `MIRROR_APPIUM` / `MIRROR_NODE` / `MIRROR_IPROXY` / `MIRROR_WDA_LIB` / `MIRROR_TUNNEL_SCRIPT` | 工具路径 |
| `MIRROR_IOS_BUNDLE` / `MIRROR_AND_PACKAGE` / `MIRROR_AND_ACTIVITY` | App 标识，默认示例 App |
| `MIRROR_WDA_RUNNER` | WDA runner bundle 前缀；install 会从设备已装应用里自动识别自建 WDA，识别不到则用 Appium 官方默认 |

多设备、非标准安装路径时改这里，不要改脚本。

## 各端首次要求

**Android**：手机插线、开 USB 调试、在手机上授权这台 Mac；`adb devices` 能看到序列号即可。

**iOS**（门槛更高）：

1. 设备已配对并信任这台 Mac；
2. 隧道要 root——第一次 `restart-mirror --ios` 会要一次 sudo 密码，这是全流程唯一必须人工的点，watchdog 不会也不能代输；
3. 设备上要装过 WebDriverAgent。首次需要 Xcode 编译安装一次（appium-xcuitest-driver 自带 WDA 工程，或用 Xcode 打开 WebDriverAgent 签名安装）；装好后 bootstrap 能自动识别 runner bundle。

## 升级与排错

- 插件更新后重跑 `install`；`mirror_bootstrap.py doctor` 会提示「有 N 个文件可升级」。
- 两个 doctor 分工不同：`mirror_bootstrap.py doctor` 看**环境与安装**（缺哪个依赖、文件是否过期）；`mirror_ctl.py doctor` 看**运行态**（网关、两端会话、Wi-Fi、抓包，坏了直接给修复命令）。
- 装完起不来：先 `mirror_bootstrap.py doctor` 看缺项，再看 `restart-mirror` 每一步的 ✗ 与 `/private/tmp/mirror-logs/` 下对应日志。
- 长期待机由 launchd 守护（默认 45s 探活、就地重建、日志限长）；要停：`launchctl bootout gui/$(id -u)/com.$(whoami).mirror.watchdog`。

## 多人共用一台机器

8899 只监听回环。别人要用就 SSH 端口转发接入（`ssh -N -L 8899:127.0.0.1:8899 <user>@<mac>`），不要改 `--host` 暴露到网段。token 等同密码：转发进来的同事等于拿到了对已登录手机的操作权，只给可信的人，见 `remote-control.md` 的安全说明。