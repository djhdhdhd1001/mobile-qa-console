# Bitrise 装包：结构与判据

脚本 `scripts/bitrise_install.py` 已经把下面这些做完；本文件解释它为什么这么做，以及出错时怎么定位。参数与默认值以 `--help` 为准。

成功时打印四行：`<App 名> <版本> (<分支> #<build>)`、`<platform> → <下载路径>`、`device <serial/UDID>`、`before <旧版本> (<code>) → after <新版本> (<code>)`；失败打在 stderr 以 `ERROR:` 开头并以非 0 退出（完整样例见 SKILL.md 的链路 A）。

## 地址结构

```
https://app.bitrise.io/app/<app-slug>/installable-artifacts/<artifact-slug>/public-install-page/<page-token>
                                                                    └── 加 .json 就是元数据端点
```

元数据端点 `GET <page-url>.json` 返回：

| 字段 | 用途 |
|---|---|
| `artifact.platform` | `android` / `ios`，决定安装方式 |
| `artifact.formatted_version` / `version` / `version_code` | 装完比对 |
| `artifact.branch` / `build_number` | 确认装的是哪个分支的包 |
| `artifact.store_app_id` | Android 是包名，iOS 是 bundle id |
| `artifact.download_url` | GCS 预签名（约 12h 过期） |
| `artifact.file_size_bytes` | 下载完整性校验 |
| `artifact.distribution_type` / `certificate_expiresAt` | iOS 额外关注：ad-hoc / enterprise / 证书到期 |

## 三个已知坑

1. **裸 curl 页面会 404**：`app.bitrise.io` 会拒绝没有浏览器 UA 的请求。脚本所有请求都带 UA，自己用 curl 复现时别漏。
2. **下载地址不在 HTML 里**：页面是 SPA，真实链接只出现在 `.json` 里。抓 HTML 拿不到。
3. **预签名会过期**：`download_url` 带 `X-Amz-Expires=43200`。过期后重新拉一次 `.json` 即可，元数据本身长期有效（只要 artifact 没被清理）。

## Android 安装判据

- `adb install -r` = 覆盖安装，**保留 App 数据**；同版本重装返回 `Success`。
- 装完用 `adb shell dumpsys package <pkg>` 读 `versionName` / `versionCode` 比对。
- 多台设备时必须 `--device`，脚本不会猜。
- 设备上正在跑的自动化会被打断（进程被杀、Appium 会话失效），先确认没有并行任务。

## iOS 安装判据

- 设备发现：`xcrun devicectl list devices --json-output`，取 `hardwareProperties.udid`。**UDID 从设备读，不用手填**；只有一台已配对设备时可省略 `--device`。
- 安装：`xcrun devicectl device install app --device <UDID> <ipa>`。
- 版本回读：`xcrun devicectl device info apps --device <UDID>`，输出形如 `ExampleApp  com.example.app  1.0.0  1`。
- 失败模式与对策：

| 报错关键词 | 含义 | 怎么办 |
|---|---|---|
| `provisioning profile` / `not registered` / `does not support this device` | 该 UDID 不在包的 ad-hoc 描述文件里 | 让打包方把设备注册进 profile 重打；或改用 enterprise/development 分发 |
| `invalid code signature` / `not explicitly trusted` | 免费/自签名的信任问题 | 在设备上手动「信任开发者」，无法脚本完成 |
| `device locked` / `unavailable` | 设备没解锁或没连上 | 解锁、重新插线；必要时 `xcrun devicectl list devices` 复核 |

## 关于「包有更新就自动下」

当前脚本**按给定链接**工作，不主动去 Bitrise 找最新 build。自动发现需要 Bitrise Personal Access Token（`/apps/<slug>/builds` → 最新 success → artifacts），属于凭据配置，未纳入本 skill。

判断"是否有新版本"的可行做法：对同一 artifact 链接重拉 `.json` 比较 `version` / `build_number`；或先跑 `mirror_ctl.py status` 看设备上的版本，再和用户给的版本比。

## 输出与退出码

| 码 | 含义 |
|---|---|
| 0 | 成功（下载并安装，且版本一致） |
| 2 | 链接/参数不合法（不是 public install page、403/404、平台不符） |
| 3 | 下载失败或不完整（含 SSL 证书问题） |
| 4 | 安装失败（无设备、多设备未指定、adb/devicectl 报错） |
| 5 | 装完版本与包版本不一致 |

macOS 上 python.org 的 Python 常缺根证书，脚本优先加载 `certifi`，其次 `/etc/ssl/cert.pem`；两个都没有时会落到 3。