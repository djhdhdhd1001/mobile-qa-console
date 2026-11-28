---
name: mobile-qa-console
description: Use when 需要把测试机弄到能测的状态——从 Bitrise 链接下载并安装测试包（Android APK / iOS IPA），远程操作实机屏幕（截图、录屏、点按、滑动、打字、剪贴板，双端投屏操作台），或抓 App 的接口流量（请求日志、HTTPS 抓包、按端看请求响应、改请求参数、改返回结果、对接口打断点）。中文触发：下包、装包、装个新版本、装测试包、给个 Bitrise 链接、重装 App、看下手机屏幕、远程操作手机、点一下、帮我截图看看、录屏、录一段操作、把刚才的操作录下来、两端一起看、包有更新吗、版本不对、装 iOS 包、UDID 是多少、设备在线吗、手机上复制的贴到电脑、把订单号发到手机、抓包、抓接口日志、看 App 请求、改请求参数、改返回、打断点、mitmproxy、iOS 真机跑不起来、WDA 签名、Appium 会话起不来、xcodebuild 报错、开发者证书信任。不做业务用例执行、不替人登录账号、装包与操作不改设备设置（抓包会临时设代理、退出还原，装 CA 需人工一次性确认）、不碰生产设备。
---

# mobile-qa-console — 装包、远程操作实机与抓接口流量

三件事：**把包装上**、**把屏幕握住**、**看清 App 发了什么请求**。都只碰本机连着的测试机，不涉及环境数据。

## 一句话怎么用

| 你想做的事 | 可以这样说 | 走哪条 | 你会看到什么 |
|---|---|---|---|
| 装新版本 | 「这个 Bitrise 链接的包装一下」 | 链路 A | 下载 → 安装 → 版本比对，打印新旧版本 |
| 看手机屏幕 | 「把两端都开起来」「看下安卓现在什么情况」 | 链路 B | 每步 `✔`/`✗`，最后 `✔ 全部就绪`；页面左右两列实时画面 |
| 操作手机 | 「点一下登录」「把这个输入框填上」 | 链路 B | 手机画面随之变化 |
| 录一段操作 | 「把这段操作录下来」「开始录屏」 | 链路 B | 标题栏 `⏺` 开始、`⏹` 停止，MP4 存到 `~/.mirror/recordings/` |
| 剪贴板互通 | 「手机上复制的贴到电脑」「把这段发到手机」 | 链路 B | 文字出现在 Mac 剪贴板 / 设备输入框 |
| 查在线与版本 | 「设备在线吗」「现在装的什么版本」 | `mirror_ctl.py status`，再 `bitrise_install.py --no-install` 看目标版本 | 网关 / 两端 sid / adb 一屏；只拉包元数据、不安装 |
| 看哪端坏了 | 「iOS 又连不上了」「投屏坏了」 | `mirror_ctl.py doctor` | 网关 / 两端 / Wi-Fi / 抓包逐项 ✔/✗，末行直接给该跑的命令 |
| 换电脑、别人也要搭一套 | 「服务端是空的」「帮我也搭一套」 | 链路 B bootstrap：`doctor` → `install` | 逐项体检结果；安装/升级报告 |
| 看 App 请求（只读、免证书） | 「看下 App 发了什么请求」 | 链路 C `logs` | 终端逐条打印 时间/状态/耗时/方法/URL |
| 抓包、改参、改返回、断点 | 「抓个包」「把金额改成 1」「这个返回 mock 掉」 | 链路 C `start` + 操作台接口面板 / `rule` | 接口面板出现流量行；命中断点弹卡片 |
| 构造接口异常态（不可用/超时/迟到） | 「让这个接口返回 500」「把它拖 8 秒」「构造资料加载失败」 | 链路 C `rule add --mock-status` / `--delay` | 下一条命中即生效；`flows` 里该行带 `mock<500>` / `delay=8s` |
| 看设备日志 | 「看看现在报什么错」「日志里有没有异常」「App 崩了吗」 | 链路 B 每端「设备日志」面板 | 实时行流（时间/级别/内容），E/W 高亮，崩溃行标红 |
| 用 Deep Link 拉起页面 | 「打开最近登录」「用 scheme 跳过去」 | 链路 B 每端「Deep Link」输入框 | 该端立刻打开目标页；最近 10 条存浏览器 |
| 两端一起操作 | 「两端同步点」「这边点那边也跟着点」 | 链路 B 页头 `🔗 双端同步` | 一端动作按相同画面比例在另一端重放（默认关） |
| 打包现场提缺陷 | 「把这个 bug 现场打包」「收集证据」 | 链路 B 页头 `🐞 打包 Bug` | `~/.mirror/bugpacks/<时间>/` + 一段可交给 Claude 的提示词 |
| 出问题了 | 「安卓没画面了」「会话断了」 | 链路 B 故障处置 | 定位结论 + 操作台「⟳ 重连」 |
| 把 iOS 真机弄到能跑 Appium | 「真机跑不起来」「WDA 签名怎么配」「not trusted」 | 链路 D：`references/appium-realdevice-setup.md` | 七道硬闸逐项结论，红在哪道修哪道 |

## 链路 A：从 Bitrise 装包

**什么时候用**：拿到一个 Bitrise public install page 链接（`…/installable-artifacts/<artifact>/public-install-page/<token>`，不是 App 主页），要把包装到测试机并确认版本。

```bash
scripts/bitrise_install.py --url "<public install page URL>"
# 只下载不装：--no-install
# 指定设备：--device <adb serial | iOS UDID>（只有一台时可省略）
# 机器可读：--json
```

**你会看到什么**：

```
<App 名> <版本号> (<分支> #<build 号>)
  <android|ios> → /tmp/bitrise-<artifact>.<apk|ipa>
  device <serial 或 UDID>
  before <旧版本> (<旧 versionCode>) → after <新版本> (<新 versionCode>)
```

- 平台从 artifact 元数据自动取；Android 走 `adb install -r`（覆盖安装、保留数据），iOS 走 `xcrun devicectl device install app`。
- 装完回读设备上的版本并与包版本比对，不一致直接非 0 退出；出错打在 stderr，以 `ERROR:` 开头。
- iOS UDID 自动从已配对设备取，不用手填；下载地址是预签名 URL，**约 12 小时后失效**，链接现拿现用。
- 失败判据与三个已知坑（裸 curl 会 404、下载地址只出现在 `.json`、预签名过期）见 `references/bitrise-install.md`。

## 链路 B：远程操作屏幕

**什么时候用**：要看手机屏幕、点按/滑动/打字，或用电脑键盘直接操作；也在手机与电脑之间倒腾剪贴板。

服务端（`restart-mirror` / `mirror-open` / 8899 网关）由本 skill 的 `assets/mirror/` 提供，新机器先装一次；已有安装直接跑 `restart-mirror`。

```bash
scripts/mirror_bootstrap.py install   # 首次/升级：装服务端与命令（幂等，不启动服务）
restart-mirror            # 自动：两端探活，只修坏的一端（都健康就立即返回；iOS 隧道要一次 sudo）
restart-mirror --both     # 两端都走一遍幂等检查（健康组件仍复用，不重建会话）
scripts/mirror_ctl.py doctor   # 不确定哪端坏时先看这个
scripts/mirror_ctl.py status
scripts/mirror_ctl.py shot   --side android --out /tmp/a.png
scripts/mirror_ctl.py tap    --side ios --fx 0.50 --fy 0.82
scripts/mirror_ctl.py swipe  --side android --fx1 .5 --fy1 .8 --fx2 .5 --fy2 .2
scripts/mirror_ctl.py keys   --side ios --text "hello"     # 目标输入框需先聚焦
scripts/mirror_ctl.py button --side android --name back
scripts/mirror_ctl.py clipboard --side android             # 读设备剪贴板
scripts/mirror_ctl.py clipboard --side android --set "文本" # 写到设备
printf '文本' | scripts/mirror_ctl.py clipboard --side android --set -   # 从管道写
```

**你会看到什么**：

`restart-mirror` 按节打印，每步 `✔` / `✗`，节里给出操作台地址，最后一行是总结论：

```
实机投屏一键重启  <时间>

== 投屏 + 操作服务 (8899) ==
✔ 已在运行
  操作台 http://127.0.0.1:8899/?k=<token>

== Appium Android (4724) ==
✔ 已在运行
  ...
== 验证 ==
✔ iOS     截图 OK  <sid>
✔ Android 截图 OK  <sid>
✔ 投屏页  http://127.0.0.1:8899/both_live.html

✔ 全部就绪
```

不指定端时先打印 `== 健康检查 ==`：在线的一端标「跳过」，只修坏的一端；两端都好时几秒内直接结束，**不会重建任何会话**。两端同时修复时每行带 `[iOS]` / `[安卓]` 前缀。

`mirror_ctl.py status` 一屏看完网关、两端会话与 adb：

```
gateway  : http://127.0.0.1:8899 ok
ios      : 375x812 sid=<sid 前 8 位>…
android  : 720x1600 sid=<sid 前 8 位>…
adb      : ['<serial>']
```

`mirror_ctl.py doctor` 一屏定位（只读，不改任何状态；坏项下面直接给修复命令）：

```
== 投屏栈 ==
  ✔ gateway    http://127.0.0.1:8899 在线
  ✔ ios        appium · WDA · 隧道 · 会话 <sid 前 8 位>…
  ✘ android    Appium 4724 未响应
               → restart-mirror --android

== 设备与网络 ==
  ✔ wifi       <当前 SSID> · <Mac IP>

== 抓包 ==
  ✔ ios proxy  端口 8082 监听中
  ✔ android    tcp:8081 已转发（adb reverse）

结论：需要处理 → restart-mirror --android
```

浏览器里（`mirror-open`）：左右两列，默认 iOS 在左、Android 在右；每列标题栏从左到右是 `⠿` 拖拽手柄、端名与状态、`⟳ 重连`、`⌨ 键盘`、`−/＋` 缩放、`⛶` 聚焦、`📷` 截图、`⏺ 录制`；画面下方是该端的「接口流量」面板（链路 C 抓包开着时才有数据），再往下是该端的「设备日志」面板（默认收起）。页头还有 `🔗 双端同步` 与 `🐞 打包 Bug`。

操作要点：

- 坐标是**画面百分比**（0–1），不是像素；服务端负责换算。
- 浏览器看画面：`mirror-open`（或 `mirror-open --print` 只打印带 token 的地址，不打开）。
- 操作台可放大画面（`−/＋` 25% 步进、`⛶` 聚焦单端、`▾` 折叠流量面板）、拖流量面板顶部手柄调高度（上拉展开看更多流量、双击恢复）、拖 `⠿` 手柄交换两端左右位置、开 `⌨ 键盘` 用电脑键盘直接打字；顺序与缩放记在浏览器里，刷新保持。细节见 `references/remote-control.md`。
- 顶部 `📌 钉住` 把整个操作台搬进 Chrome/Edge 的置顶小窗（Document Picture-in-Picture）：浏览器窗口同时收起，桌面上只留小窗置顶，切到 Slack、Jira、终端等其他应用时也一直浮在最上层，点按/键盘/截图/断点/录制照常。再点 `📌 已钉住` 或点小窗的 ×，浏览器窗口自动放回、内容按原布局搬回当前标签页；小窗右下角 `⤡` 可拖动调整大小（Chrome 限制最大约屏幕面积的四分之一）。仅 Chrome/Edge 116+ 支持，Safari/Firefox 点了会提示换浏览器。
- 每端标题栏 `📷` 一键截图：抓设备实帧存到 `~/.mirror/shots/<side>-<时间戳>.png`，**同时把图片复制进 Mac 剪贴板**（Cmd+V 直接粘贴图片），画面白闪一下，提示条显示路径（点击复制路径），可直接贴进缺陷单。
- 每端标题栏 `⏺ 录制` 把操作过程录成 MP4：点一下开始（变成 `⏹ <计时>`）、再点停止，文件存 `~/.mirror/recordings/<side>-<时间戳>.mp4`，**停止时文件自动复制进 Mac 剪贴板**（Finder 或支持文件粘贴的聊天框里 Cmd+V 直接出附件），提示条显示路径（点击复制路径）。录制跑在服务端，关掉操作台页面也会继续录。Android 优先设备侧 `screenrecord`（流畅）；没有该命令的 ROM 与 iOS 真机一样按 ~3fps 抓帧合成，帧率略低但完整留证。**声音每次开始前先问**：点 `⏺` 弹出「要带声音吗」——选「开启声音」就同时录 Mac 麦克风（解说与手机外放进 MP4），选「不开启」只录画面；点遮罩或 Esc 取消不录。手机内部音频在 adb/WDA 通道上拿不到。
- **设备日志**：每端画面下方、接口流量再往下的「设备日志」面板（默认收起，点 `▸ 展开`）。点 `▶ 开始` 起该端读取：Android 走 `adb logcat`（先补最近 200 行历史再跟实时流），iOS 走 `idevicesyslog`（**全系统实时流、没有历史**，用「只看 App」按进程名收窄）。级别 chips 默认 `E`+`W`（可加 `I`/`D`），支持关键字过滤、自动滚动、复制、清空；崩溃行（`FATAL EXCEPTION` / `ANR in` / `SIGSEGV` / `Terminating app due to`）标红。面板高度抓顶部手柄上下拖（按端记在浏览器、双击复位）；列里放不下时在这一列内滚动，设备画面保底 160px。**不依赖 Appium 会话**：App 崩了、WDA 挂了照样能看。面板收起或没点开始时完全不轮询；读取只在服务端内存（4000 行环形缓冲），不落盘。
- **Deep Link**：每端工具栏的输入框 + `↗ 打开`，回车即发。iOS 走 WDA `mobile: deepLink`（需要 Appium 会话活着），Android 走 `adb shell am start -a android.intent.action.VIEW`。必须带 scheme（如 `example://home`），最近 10 条存在浏览器里，下次直接选。
- **双端同步**：页头 `🔗 双端同步` 开关（默认关；开启后可设 0–3000ms 延迟）。一端的点按/滑动/打字成功后，按相同画面比例在另一端重放一次；`home`/`back` 不同步（两端语义不对称），另一端没会话或重放失败会在页面提示。语义是**镜像手势不是镜像元素**：两端布局不同，同比例坐标不等于同一个控件。
- **打包 Bug**：页头 `🐞 打包 Bug` 弹窗填标题/复现步骤/预期/实际（复现步骤与实际可点 `🎤 语音` 用 Chrome 语音输入），选回看窗口（最近 5/10/30/60 分钟）后生成到 `~/.mirror/bugpacks/<YYYYmmdd-HHMMSS>/`：双端截图、机型/系统/App 版本、最近日志、最近 N 分钟接口流量、`notes.md`、`manifest.json`，以及 `claude-prompt.md`（一段可直接交给 Claude 的提示词）。弹窗里可复制提示词、在 Finder 打开目录。**只生成证据包，不建单**：建 Jira 单由 Claude 经 MCP 按团队口径处理（Sub-bug、ADF 字段、按端派负责人），且必须先给用户确认。
- 页面底部「QA 工具」面板直接跑外部 QA 工具目录的白名单脚本（查账 / 造数类工具，见 `references/remote-control.md` 的白名单表）：填参数点「运行 ▸」，回显 stdout / stderr / 退出码。资金类工具仍由脚本自己的闸门兜底（默认退出码 4），面板不代为放行；脚本目录取 `MIRROR_QA_TOOLS`（`mirror_bootstrap.py install` 自动写），白名单与边界见 `references/remote-control.md`。
- 只有一端要操作时加 `?sides=ios` / `?sides=android`；默认两端。
- **Android 剪贴板默认不自动同步**：Android 10+ 读剪贴板必须临时切无界面输入法，会打断正在弹出的键盘；临时取一次用每端的「取剪贴板」按钮。需要自动同步时在 `~/.mirror/mirror.env` 设 `MIRROR_CLIP_SYNC=3`。反方向用 `clipboard --set`。**iOS 真机不支持**（WDA 只能读模拟器剪贴板），会明确报错。

**没成怎么办**：先跑 `scripts/mirror_ctl.py doctor` 看哪端坏、该跑哪条命令；画面连续失败会自动后台重连（先常规、失败再 `--force` 强拆重建，过程见 `http.log` 的 `[auto-heal]` 行）；仍红就跑 `restart-mirror`（只修坏的一端，不用重装任何东西），页面里单端「无会话」点该端 **⟳ 重连**；Android 掉线、iOS 隧道断等故障表见 `references/remote-control.md`；新机器搭建、升级或卸载见 `references/mirror-setup.md`。

## 链路 C：抓接口日志与抓包改参

**什么时候用**：看 App 调了哪些接口（只读）；或者要看完整请求/响应、改请求参数、改返回、对接口打断点。

```bash
scripts/app_capture.py doctor            # 体检：adb / 设备 / mitmproxy / CA / 当前代理
scripts/app_capture.py logs --since 300  # 请求日志：logcat 里 OkHttp 的请求+响应（免证书、只读）
scripts/app_capture.py start --side android   # HTTPS 抓包：本机 mitmproxy + adb reverse（默认 8081）
scripts/app_capture.py start --side ios       # iOS：代理监听局域网 IP（默认 8082），iPhone 设 Wi-Fi 代理
scripts/app_capture.py flows --side android --limit 30   # 命令行看流量；--body 显示请求/响应体
scripts/app_capture.py rule add --side android --path /biz-api/v1/private/wallet/withdraw \
    --method POST --set amount=1         # 改请求参数（热加载，下一条命中即生效）
scripts/app_capture.py rule add --side android --path /biz-api/v1/private/user/user-info \
    --mock-status 500 --mock-body '{"code":500,"message":"injected"}'   # 直接回 500，不请求上游
scripts/app_capture.py rule add --side android --path /biz-api/v1/private/user/user-info \
    --delay 8                            # 8 秒后再放行（构造资料迟到/超时）
scripts/app_capture.py stop --side android   # 收工必跑：清设备代理、关端口（iOS 提示你关 Wi-Fi 代理）
```

**你会看到什么**：

`logs` / `flows` 都是每行一条请求（`flows` 末尾多一列规则标记，被改写时出现）：

```
21:02:11  200    187ms  POST   https://<host>/biz-api/v1/private/wallet/withdraw
```

`status` 报抓包进程、设备代理、流量与 TLS 失败数：

```
抓包：运行中  127.0.0.1:8081  pid <pid>  起于 <时间>  设备 <serial>
设备代理：127.0.0.1:8081     reverse：(reverse) tcp:8081 tcp:8081
流量：<n> 条 / <size> KB    规则：<n> 条
TLS 失败（最近日志）：0
```

`start` 成功打印「抓包已启动：设备 <serial> → 127.0.0.1:8081（pid <pid>）」；之后操作台该端的「接口流量」面板才会有行——App 不发请求就一直空。`rule add` 打印规则 id，并提示「规则热加载，下一条命中请求即生效」。

- **在操作台看流量、改参数、改返回、打断点**：抓包开着时，8899 页面每端画面下方的「接口流量」面板按端展示请求/响应；点一行看完整报文，两个按钮可给这条请求/响应加断点；命中后卡片里改 body / 改字段 / 删除字段 / Mock 直接回，再放行。断点 120 秒没人处理会自动原样放行。
- **构造接口异常态**：`rule add --mock-status 500 --mock-body ...` 直接回不请求上游，`--delay 8` 延迟放行；用于「资料不可用/超时/迟到」前置态。基线计数、对照与收尾还原的完整配方见 `app-precondition-construction`。
- `start` 需要设备**一次性信任 mitmproxy CA**（`app_capture.py cert --push --side android` / `cert --side ios` 有安装步骤；Android 要先有锁屏密码才能装用户证书）；`logs` 不需要证书。
- Android 代理只听 `127.0.0.1`，设备经 USB 的 `adb reverse` 接入；iOS 必须监听局域网地址并让 iPhone 连同一 Wi-Fi、手动设代理。
- 两端可以同时抓：数据、规则、断点都按 `~/.mirror/capture/android|ios/` 分开。不传 `--side` 时自动跟当前在跑的会话。
- 首次装 mitmproxy：`scripts/app_capture.py install-proxy`（或 `brew install --cask mitmproxy`）。
- 产物在 `~/.mirror/capture/<side>/`：`flows.jsonl`（含 token，等同凭据）、`rules.json`、`mitm.log`、`breaks/`、`decisions/`。

**没成怎么办**：先跑 `scripts/mirror_ctl.py doctor` 看 wifi / 网关行——Mac 与手机不同网段（含 Mac 被个人热点抢走）或 iPhone 代理被重置时，App 会全部报网络错误，看起来像 CA 问题；排除网络后再查 CA（`status` 看 TLS 失败数，按 `cert` 步骤装）。断点卡片不出现 → 确认规则 chip 在、请求真的走到了。完整故障表、规则文件格式与断点协议见 `references/app-capture.md`。

## 链路 D：iOS 真机接入 Appium（WDA 环境）

**什么时候用**：一台 iPhone 首次接入自动化会话，或会话起不来（典型报错 xcodebuild code 65）。全程只碰本机与测试机。

硬闸顺序（逐项命令与判据在 reference）：设备连接配对 → 开发者模式 → `appium driver doctor xcuitest` → Xcode 签名账号 → WebDriverAgentRunner 首次构建安装（Personal Team 签名＋唯一 bundle id＋⌘R 装到手机，codesign 弹钥匙串选始终允许）→ 手机端信任开发者证书（设置→通用→VPN 与设备管理）→ iOS 18+ 建议常驻 `sudo appium driver run xcuitest tunnel-creation`。

- 会话 caps：日常 attach 已装 app（`bundleId`，保登录态），重装才用 `app`＋ipa；WDA 三件套 `xcodeOrgId`/`xcodeSigningId`/`updatedWDABundleId` 与 Xcode 工程一致。
- 失败分诊表、取证配方（`--log`＋`showXcodeLog`、孤儿 `xcodebuild` 清理）、模拟器分工全在 `references/appium-realdevice-setup.md`。
- 个人团队签名有时效（约 7 天）：到期重跑 open-wda 工程 ⌘R 刷新。

## 安全与边界

- `~/.mirror/token` **等同密码**它能把动作打到已登录的手机上：不打印、不贴群、不进仓库。
- 投屏服务只绑 `127.0.0.1`；跨机访问用 SSH 端口转发，不要把 8899 暴露到网段。
- iOS 隧道需要 root，是本 skill **唯一必须人工输入密码**的点；watchdog 不会、也不能替你输。
- 装包会杀掉正在运行的 App，进而让该端的 Appium 会话失效——先确认没有别的自动化正在跑。
- 抓包产物 `flows.jsonl` 含登录态请求头与响应体，等同凭据：不提交、不贴群，用完 `flows --clear`。
- 设备日志与 Bug 证据包同样可能含登录态与用户数据（证据包里的 `flows-*.json` 就是接口流量）：`~/.mirror/bugpacks/` 目录 0700、文件 0600，只限内部流转，用完删除。
- Deep Link 会在设备上真实拉起页面；双端同步会把一端的操作放大到另一端（在删除/支付这类操作上尤其危险），默认关闭且状态可见，只在你确实要两端同步时开。
- 断点/规则是在**实时改写真实流量**（金额、状态、返回都能改）：只在测试账号与 QA 环境用，别把改过的请求放行到生产会话。
- `start` 会临时改设备全局代理（iOS 是改 iPhone 的 Wi-Fi 代理），`stop` 必须执行；CA 安装是设备级持久变更，只在测试机上做。
- 装完不自动启动 App、不登录；除链路 C 的代理/证书外不改任何设备设置。