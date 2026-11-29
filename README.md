# mobile-qa-console

给移动端 QA 用的本机工具链：从 Bitrise 下载安装包并装到 iOS/Android 测试机、
通过浏览器操作台远程看屏点按、再用 mitmproxy 抓包并改写接口流量来构造测试前置态。
只碰本机测试机，不碰生产设备。

在线演示（界面预览，无后端、画面区显示未连接设备）：https://djhdhdhd1001.github.io/mobile-qa-console/assets/mirror/interact.html

本包为修订副本（0.2.1），原作者版本号未确认；改动见 `CHANGELOG.md`。

## 四条链路

| 链路 | 入口 | 做什么 |
|---|---|---|
| A：Bitrise 装包 | `scripts/bitrise_install.py` | public install page → 下包校验 → 装到设备并回读版本 |
| B：实机远程操作 | `assets/mirror/`（8899 操作台）+ `scripts/mirror_ctl.py` | 投屏、点按/滑动/打字、录屏、设备日志、双端同步、Bug 打包 |
| C：接口抓包改写 | `scripts/app_capture.py` + `assets/capture/capture_addon.py` | 抓包、规则改写、mock、延迟、断点 |
| D：iOS 真机接 Appium | `references/appium-realdevice-setup.md` | 七道硬闸检查与分诊 |

详细说明见 `SKILL.md`，各链路手册见 `references/`。

## 依赖

| 依赖 | 版本 | 说明 |
|---|---|---|
| macOS | 未确认 | 只面向 macOS（launchd、devicectl、iproxy、xcrun） |
| Python | ≥ 3.8（文档口径）；抓包链路需 3.12–3.14 | 本轮实测 Python 3.12.3，单测 25/25 通过 |
| mitmproxy | 未钉版本（`install-proxy` 装最新） | 只抓包链路需要；mitmproxy 12 要求 Python 3.12+ |
| Pillow（PIL） | 未确认 | `mirror_server.py` 用到，未在代码里钉版本 |
| certifi | 可选 | `bitrise_install.py` 优先用它找根证书，缺了回退系统 bundle |
| Node.js + Appium + xcuitest / uiautomator2 驱动 | 未确认 | 双端自动化；以 Appium 官方当前版为准 |
| Xcode 命令行工具 | 未确认 | `devicectl` / `xcrun`（iOS） |
| libimobiledevice | 未确认 | `iproxy` / `idevice_id` / `idevicesyslog`（iOS） |
| adb（Android SDK platform-tools） | 未确认 | Android |
| ffmpeg | 未确认 | 录制合成 MP4 |

除 mitmproxy、Pillow、certifi 外，其余均为 Python 标准库；单测零外部依赖。

## 一条命令安装

```bash
scripts/mirror_bootstrap.py install   # 体检 + 安装/升级（幂等），只装不启动
restart-mirror                          # 启动服务端
```

装完先跑 `scripts/mirror_bootstrap.py doctor` 看缺什么；`--json` 输出给脚本用。
卸载：`scripts/mirror_bootstrap.py uninstall --yes`（保留 token 与 mirror.env）。

## 快速演示

```bash
scripts/mirror_ctl.py doctor            # 体检：两端各自能不能跑通
# 浏览器打开 http://127.0.0.1:8899/，在顶部粘贴 token 点「授权」（或直接打开 http://127.0.0.1:8899/?k=$(cat ~/.mirror/token)）
scripts/app_capture.py start            # 起抓包（HTTPS 需设备一次性信任 CA）
scripts/app_capture.py rule add --path /api/v1/example --mock-status 500 --mock-body '{"code":500}'
scripts/bitrise_install.py --url <public-install-page URL>   # 下包并装到设备
```

## 配置

被测 App 的标识不写死在脚本里，配在 `~/.mirror/mirror.env`（0600）：

| 键 | 说明 |
|---|---|
| `MIRROR_IOS_BUNDLE` / `MIRROR_AND_PACKAGE` / `MIRROR_AND_ACTIVITY` | App 标识；默认值是示例值（`com.example.app`），改成自己的应用 |
| `MIRROR_UDID_IOS` / `MIRROR_UDID_AND` | 设备 UDID / adb 序列号；留空自动发现 |
| `MIRROR_QA_TOOLS` | 外部 QA 工具脚本目录（见下） |
| `MIRROR_APPIUM` / `MIRROR_NODE` / `MIRROR_IPROXY` / `MIRROR_WDA_LIB` / `MIRROR_TUNNEL_SCRIPT` | 工具路径；留空自动在 PATH 里找 |

完整键表见 `references/mirror-setup.md`。

## 外部 skill（本包不含，缺了它们部分功能不可用）

- **app-precondition-construction**：前置态构造的完整方法论——基线计数、对照、收尾还原清单。
  缺了它：抓包规则 / mock / 延迟 / 断点这些**机制**照常能用，但"怎么做一套完整的前置态"的**配方**没有；
  mobile-qa-console 只给机制，不给配方。
- **qa-tools**（外部 QA 工具脚本目录）：操作台底部「QA 工具」面板跑的白名单脚本。
  缺了它（且没配 `MIRROR_QA_TOOLS`）：面板显示配置提示、不可用；投屏、抓包、装包、Appium 接入都不受影响。
  配法：`mirror.env` 里设 `MIRROR_QA_TOOLS=/path/to/qa-tools/scripts`。

## 安全与凭据

- 服务端只绑 `127.0.0.1`；token 在 `~/.mirror/token`（0600），等同密码，不要进聊天、不要进仓库。
- `flows.jsonl` 含登录态 token、`presets.json` 含测试账号与钱包地址，等同凭据，**不要外传、不要进仓库**（见 `.gitignore`）。
- QA 工具面板只认 `mirror_server.py` 里 `TOOLS` 表的白名单脚本与参数，表外一律拒绝；动真钱的工具仍由脚本自己的资金闸门兜底，面板不代为放行。

## 许可证

许可证待作者决定。
