# 远程操作屏幕：架构与接口

服务端本体随 skill 提供：源码在 `assets/mirror/`，由 `scripts/mirror_bootstrap.py install` 装到 `~/.mirror/` 并挂到 `~/.local/bin`。日常用两条命令（`restart-mirror`、`mirror-open`）加一个客户端（`scripts/mirror_ctl.py`）；安装/升级/卸载见 `mirror-setup.md`。

## 拓扑

```
浏览器/脚本 ──HTTP──▶ 127.0.0.1:8899 (mirror_server.py)
                         ├─ 截图：抓 Appium 的 /screenshot
                         ├─ 操作：把百分比坐标换算成设备坐标后转给 Appium
                         ├─ iOS  ──▶ Appium 4723 ──▶ WDA 8100（RemoteXPC 隧道）
                         └─ Android ─▶ Appium 4724 ──▶ adb
```

只有 8899 对外（且只听回环）；4723/4724/8100 都不直接暴露。

## HTTP 接口

认证：请求头 `X-K: <token>`，或 `?k=<token>`。token 在 `~/.mirror/token`（0600）。

| 方法 | 路径 | 体 / 返回 |
|---|---|---|
| GET | `/api/ping` | `{"ok":true}`，不需要 token |
| GET | `/api/sids` | 两端的 Appium session id |
| GET | `/api/{side}/info` | `{width,height,sid}` |
| GET | `/api/{side}/shot` | PNG 二进制 |
| POST | `/api/{side}/shot/save` | 抓一帧存到 `~/.mirror/shots/<side>-<时间戳>.png`，回 `{ok,path,bytes,copied}`（`copied=true` = 图片已进 Mac 剪贴板；操作台「📷」按钮） |
| GET | `/api/{side}/record` | 录制状态 `{side,recording,seconds,audio}`（页面刷新后恢复按钮状态） |
| POST | `/api/{side}/record/start` | 开始录制该端屏幕，后台线程独立于页面继续录；体带 `{audio:true}` 时同时录 Mac 麦克风（默认不录） |
| POST | `/api/{side}/record/stop` | 停止并收尾，回 `{ok,path,bytes,seconds,audio,copied}`；MP4 落 `~/.mirror/recordings/`，`audio=true` = 成片带麦克风音轨，`copied=true` = 文件引用已进 Mac 剪贴板（操作台「⏺ 录制」按钮） |
| POST | `/api/{side}/tap` | `{fx,fy}` 百分比坐标 |
| POST | `/api/{side}/swipe` | `{fx1,fy1,fx2,fy2,ms}` |
| POST | `/api/{side}/keys` | `{text}`，目标输入框需已聚焦 |
| POST | `/api/{side}/button` | `{name}`：home / back / return / enter |
| POST | `/api/{side}/key` | `{name}`：backspace / enter / tab / esc（「键盘直通」用） |
| POST | `/api/{side}/reconnect` | 服务端跑 `restart-mirror --<side>` 重建会话（操作台「⟳ 重连」按钮）；Android 还会顺手补回抓包的 adb reverse 与设备代理（reverse 原本断了会重启 App），iOS 隧道断了会先弹系统密码框重建隧道 |
| GET | `/api/{side}/clipboard` | `{side,text}`，读设备剪贴板 |
| POST | `/api/{side}/clipboard` | `{text}`，写设备剪贴板 |
| GET | `/api/sync` | 双端同步状态 `{on,delay,last}`；`last` 是最近一次重放的结果（`side/action/ok/error/ts`） |
| POST | `/api/sync` | `{on,delay?}` 设开关与延迟（0–3000ms），回状态 |
| GET | `/api/{side}/logs?after=<seq>&limit=<n>` | 端侧日志增量：`{running,lines:[{seq,ts,level,text,pid,proc}],seq,first,skipped,app_proc,error,source}`；`after=0` 取最近一段 |
| POST | `/api/{side}/logs/start` / `stop` | 起/停该端日志读取线程，回 `{ok,running,source,seq,error}` |
| POST | `/api/{side}/deeplink` | `{url}`，Android 走 `adb shell am start -a VIEW`，iOS 走 WDA `mobile: deepLink`；回 `{ok,side,url,output}` |
| POST | `/api/bugpack` | `{title,steps,expected,actual,minutes}` 收证据包到 `~/.mirror/bugpacks/<时间>/`，回 `{ok,path,dir,files,manifest,prompt}` |
| POST | `/api/bugpack/reveal` | `{path}` 在 Finder 打开证据包目录（只允许 `bugpacks/` 下） |
| POST | `/api/capture/{side}/clear` | 清空该端流量列表的显示起点（不动数据文件） |
| GET / POST | `/api/presets` | 读/存操作台常用输入预设（`{items}`） |
| POST | `/api/window/open` | 在本机 Chrome 打开或聚焦操作台窗口 |
| POST | `/api/window/mini` | `{mini:true\|false}`：macOS Chrome 下收起/还原操作台原窗口 |
| POST | `/api/window/rescue` | 救援被挪出屏幕外的操作台窗口 |
| POST | `/api/console/diagnose` | 收集操作台与服务端的诊断快照 |
| GET | `/api/tools` | 操作台「QA 工具」面板的清单：脚本目录是否可用 + 白名单工具与参数定义 |
| POST | `/api/tools/run` | `{id,values}`：按清单拼 argv 跑一个 qa-tools 脚本，回 `{ok,code,stdout,stderr,secs,cmd}` |

`side` ∈ `ios` / `android`。坐标一律百分比，服务端按当前 `window/rect` 换算。

## 起停与自愈

| 命令 | 作用 |
|---|---|
| `restart-mirror` | 自动：两端探活，只修坏的一端（都健康就立即返回，不重建会话） |
| `restart-mirror --ios` / `--android` / `--both` | 强制走对应端的幂等检查（健康组件仍复用） |
| `restart-mirror --force` | 强制 DELETE 旧会话重建（默认两端） |
| `scripts/mirror_ctl.py doctor` | 只读体检：网关 / 两端链路 / Wi-Fi / 抓包，逐项 ✔/✗ 并给出修复命令 |
| `scripts/mirror_ctl.py wifi on\|off\|status` | 切换或查看 Android 无线 `adb`（默认端口 5555） |
| `mirror-open` | 打开操作台（token 自动带上） |
| `mirror-open --print` | 只打印带 token 的地址，不打开浏览器 |
| `scripts/mirror_bootstrap.py doctor` / `install` / `uninstall` | 环境与安装体检 / 安装升级 / 卸载服务端 |

**自动修复**：操作台每端持续取帧，取帧连续失败 2 次（约 2~4s）即判定会话坏了，服务端后台跑 `restart-mirror --<side>` 重建；常规重连不成功会自动改用 `--force` 强拆旧会话，冷却 60s 内不重复触发。画面在修复窗口内显示「会话异常，已在自动重连」，恢复后自动继续。点单端 **⟳ 重连** 也走同一套兜底：常规重建后真抓一帧验证，抓不到自动 `--force` 再试一次，只有真抓到帧才报「已重连」。过程日志在 `/private/tmp/mirror-logs/http.log` 的 `[auto-heal]` 行；watchdog 也按自己的节奏探活修复，两层互不冲突。iOS 隧道断（需要 sudo）仍是唯一修不了的情况，要人工跑一次。

长期待机由 launchd 托管的 `com.<用户名>.mirror.watchdog` 负责（45s 探活、就地重建、日志限长），**不要再手工 `pkill watchdog`**，否则会和 launchd 拉起的实例互抢。要停：`launchctl bootout gui/$(id -u)/com.$(whoami).mirror.watchdog`。

## 操作台布局与输入

打开 `mirror-open` 后先看三处：左右两列各是一端画面（默认 iOS 在左、Android 在右）；每列标题栏从左到右是 `⠿` 拖拽手柄、端名与状态、`⟳ 重连`、`⌨ 键盘`、`−/＋` 缩放、`⛶` 聚焦、`📷` 截图、`⏺ 录制`；画面下方是该端的「接口流量」面板（抓包开着才有数据），再往下是该端的「设备日志」面板（默认收起），页面最底部是「QA 工具」面板；页头另有 `🔗 双端同步` 与 `🐞 打包 Bug`。下面按功能说明怎么用。

- **钉住（置顶小窗）**：页面顶部 `📌 钉住` 把整个操作台搬进 Chrome/Edge 的 Document Picture-in-Picture 置顶小窗，切到 Slack、Jira、终端等别的应用时也一直浮在最上层。搬的是同一批 DOM 节点、脚本还在原标签页跑，所以点按、键盘直通、截图、断点、录制都照常；等待轮询挂在可见的小窗上，避免后台标签页的定时器节流拖慢画面。再点 `📌 已钉住` 或点小窗的 ×，按原布局搬回当前标签页，标签页留在后台即可；小窗右下角 `⤡` 可拖动调整大小（Chrome 限制最大约屏幕面积的四分之一，再大就用画面上的 `＋` 放大）。钉住后原标签页只显示一块提示，浏览器窗口同时收起。网页本身没有权限动浏览器窗口，这一步由本机服务用 AppleScript 完成：按窗口标题找到开着操作台的 Chrome 窗口，记下窗口 id 和位置后把它挪到屏幕外，取消钉住、关小窗或直接关掉标签页时按 id 放回原位并激活。Chrome 的 miniaturized 与 System Events 的 AXMinimized 在没开辅助功能权限时都写不了，所以用的是挪位置而不是真正最小化——窗口不在 Dock 里，点 Dock 图标不会把它拉回来，要恢复请用操作台里的取消钉住。没给自动化授权、非 macOS 系统、或换用 Edge 等浏览器时不会自动收起原窗口（仅置顶小窗正常弹出，原标签页留在后台照常用）。小窗被系统关掉、关闭事件没送达时，页面每 0.7 秒检查一次，发现小窗没了就把内容搬回本页，不会卡在只剩一块提示的状态；浏览器窗口挪走后如果小窗被系统摆到屏幕外，会在几秒内拉回可见区域。前端依赖 Document Picture-in-Picture API，仅 Chrome/Edge 116+ 支持，Safari / Firefox 不可用（点击会提示换浏览器，不影响其余功能）。
- **放大画面**：每端标题栏的 `− / ＋` 按 25% 步进缩放该端画面（100%–300%，各端独立，刷新后保持）；超出可视区时在舞台内滚动查看，点按坐标仍按图片实际矩形换算。配合右上角 **⛶ 聚焦**（隐藏另一列）和流量面板的 **▾ 折叠**，可以把单端画面放到整屏最大。
- **调流量面板高度**：每端「接口流量」面板顶部有一条横向手柄，按住上拉展开（列表按高度多取历史流量）、下拉收起，双击手柄恢复自适应高度；高度按端存在浏览器 localStorage，刷新后保持。折叠时面板让位给画面，展开后回到设定高度。
- **截图**：点每端标题栏的 `📷` 把当前画面抓一帧存成 PNG（`~/.mirror/shots/<side>-<时间戳>.png`，0600；同一秒连点会自动加序号），**同时把图片复制进 Mac 剪贴板**——截完直接到聊天/文档里 Cmd+V 粘贴图片，不用开文件。画面白闪一下，提示条显示路径（点提示条复制路径）。存的是设备实帧（原生分辨率），不是缩放过后的显示尺寸，可直接贴到缺陷单里。
- **录屏**：点每端标题栏的 `⏺ 录制` 开始录该端屏幕，按钮变成 `⏹ <计时>`；再点一次停止，服务端收尾成 MP4 存到 `~/.mirror/recordings/<side>-<时间戳>.mp4`（0600），**停止时文件自动复制进 Mac 剪贴板**（Finder 窗口或接受文件粘贴的聊天框里 Cmd+V 直接出附件），提示条显示路径（点按复制路径）。录制跑在服务端，关掉操作台页面也会继续，回来点停止仍然拿得到文件。Android 有 `screenrecord` 时走设备侧（流畅、含系统 UI）；没有该命令的机型（如部分华为 ROM）自动退回按 ~3fps 抓 `screencap` 帧合成，帧率略低但完整留证。iOS 真机没有设备侧录屏接口，同样是 ~3fps 抓 WDA 截图合成。停止时按实际帧间隔收尾，时长与真实操作时长一致。**声音**：每次点 `⏺` 会先弹「要带声音吗」的询问——选「开启声音」就同时录 Mac 麦克风，解说和手机外放的声音都会进 MP4；选「不开启」只录画面；点遮罩或 Esc 取消不录。手机内部音频（通话、App 内录音）在 adb/WDA 通道上拿不到。麦克风没打开（系统未授权）时照常只录画面，开始录制的提示会说「麦克风没打开」。
- **交换左右位置**：拖动任一端标题栏左侧的 `⠿` 手柄到另一列上松手，两端左右互换；接口面板跟列一起移动，不会串到另一台设备。顺序存在浏览器 localStorage（`mirrorOrder`），刷新后保持。
- **电脑键盘直通**：点某端标题栏的 `⌨ 键盘` 开启后，焦点不在页面输入框时按下的键直接打到该端设备；普通字符攒 260ms 合并发送，退格/回车/制表/ESC 立即单发。中文字符先点进下方「给焦点输入框打字」再发送（输入法需要输入框才能激活）。再点一次关闭。
- 每端工具栏保留独立的文本输入框 + 「发送」，用于中文和粘贴长文本；输入框聚焦时键盘直通不拦截（避免和输入框抢键）。

## 设备日志 / Deep Link / 双端同步 / 打包 Bug

**设备日志**：每端一个 `_LogPump` 守护线程 + 4000 行内存环形缓冲（不落盘）。

- Android：先用 `adb -s <serial> logcat -d -v threadtime -t 200` 补历史，再 `logcat -v threadtime` 跟流；级别映射 `V/D/S→D`、`I→I`、`W→W`、`E/F/A→E`。
- iOS：`idevicesyslog -u <udid>`，全系统实时流、没有历史；依赖本机安装 `libimobiledevice`（`brew install libimobiledevice`），若未安装则 iOS 端日志流无法启动（Android 走 `adb logcat` 不受影响）。级别映射 `Notice/Info→I`、`Debug→D`、`Warning→W`、`Error/Critical/Fault→E`。行格式随 libimobiledevice 版本不同（`时间 Proc[pid] <Level>:` 或 `时间 主机 Proc[pid] <Level>:`），进程名解析两种都认；面板「只看 App」按 bundle 末段（`com.example.app` → `app`）过滤。
- 两端都按行首头解析，没有行首头的续行（Java 堆栈、多行 message）继承上一行级别；崩溃行（`FATAL EXCEPTION` / `ANR in` / `SIGSEGV` / `Terminating app due to`）在前端标红。
- 读取线程独立于 Appium：App 崩了、WDA 挂了照样能看。进程被杀/设备掉线时 `error` 带原因，缓冲保留可回看；面板收起或没开始时页面完全不轮询。
- Android 的 logcat 行里没有进程名，所以「只看 App」只对 iOS 显示。
- 面板高度：抓面板顶部手柄上下拖（默认 34% 视口，最高 90%，下拉到 120px 为止）；按端记在浏览器 localStorage（`mirrorLogsH`），双击手柄复位。日志面板在列的最底部，拖高后列里放不下时滚这一列（设备画面 CSS 保底 160px，不会被压没）；拖动过程中列自动跟着滚，手柄始终贴在指针下；点「展开」时列表若在可视区外会自动滚进来。

**Deep Link**：服务端校验非空、≤2000 字符、必须带 scheme；Android 用 `am start -W -a android.intent.action.VIEW -d <url>`，输出里出现 `Error:` / `Exception` / `Warning: Activity not started` 判失败；iOS 需要 Appium 会话（WDA `/url`，`bundleId` 取 `MIRROR_IOS_BUNDLE`）。不替用户补全 scheme。

**双端同步**：开关与延迟只在服务端内存（默认关）。源端 tap/swipe/keys 成功后 `sync_fanout` 起后台线程，延迟后在另一端直接调 `tap()/swipe()/keys()`（不走 HTTP，不会回环）。另一端没会话时不排队，只写 `last.error`；页面每 8s 看一次 `last`，按 `ts+ok` 去重提示失败。`home`/`back` 不同步。

**打包 Bug**：`make_bugpack()` 收集 → 双端 `shot_png` 截图、`device_info`（Android `getprop` + `dumpsys package`；iOS `ideviceinfo` + `xcrun devicectl device info apps`，App 版本写成「市场版本 (构建号)」）、最近日志（日志面板在跑就取环形缓冲，否则 Android `logcat -d -t 2500`、iOS 现抓 2.5s）、最近 N 分钟 `api_only` 流量（单条异常跳过）。产物：`ios.png` / `android.png`、`logs-<side>.txt`、`flows-<side>.json`、`notes.md`、`manifest.json`、`claude-prompt.md`；目录 0700、文件 0600。单端截图/设备信息失败只记进 manifest，不影响另一端。**不建 Jira 单**：浏览器里没有 Jira 凭据，且「缺陷先确认再建单」是既定流程，提示词交给 Claude 走 MCP。

## QA 工具面板（qa-tools 白名单脚本）

页面底部与两端「接口流量」并列的 **QA 工具** 面板，把 qa-tools 的造数 / 查账脚本做成表单：填参数点「运行 ▸」，服务端拼 argv 直接跑，回显 stdout / stderr / 退出码。参数值记在浏览器 localStorage，换页面不丢。

- **脚本目录**：`~/.mirror/mirror.env` 的 `MIRROR_QA_TOOLS`（`mirror_bootstrap.py install` 会自动写入同插件的 `qa-tools/scripts`）；没有这一行时，从 skills 源目录直接跑会自探测 `<skills>/qa-tools/scripts`。面板顶部标题栏显示实际目录，读不到会给出补配置的提示。
- **白名单**：只列 `mirror_server.py` 里 `TOOLS` 表的 6 个入口（查入金上账 / 真实入金 / 假入金 / 单独出金 / 一行式真实入金 / MFA 快照矩阵）。表外脚本、表外参数、`-` 开头的值一律拒绝；参数以 argv 元素传入，不经过 shell。
- **资金闸门不绕过**：面板不替调用方设 `WALLET_QA_ALLOW_FUNDS` / `CPN_QA_ALLOW_FUNDS`，动真钱的工具（标记「动真钱」）点运行默认退出码 4；要在面板里真跑，得由起服务的人在 `mirror.env` 里显式放行。`onchain_deposit_real.py` 仍按它自己的环境边界放行（`--base-url` 落在 QA 域名内）。
- **密码不进表单**：`onchain_deposit.py` 的 `*_PASS` 走环境变量（`ONCHAIN_DEPOSIT_TARGET_PASS` / `ONCHAIN_DEPOSIT_SOURCE_PASS` / `ONCHAIN_DEPOSIT_PASSWORD`），命令行参数会把密码留在 ps 与 shell history。
- **超时**：每个工具在 `TOOLS` 里带 timeout（120–900s），超时返回已产生的那部分 stdout 并提示脚本可能仍在跑。

## 常见故障

**排查顺序**：先跑 `scripts/mirror_ctl.py doctor`——网关、两端 Appium/WDA/隧道/会话、Wi-Fi、抓包十项并行探测，几秒内标红坏项并给出该跑的命令。恢复动作优先用自动模式 `restart-mirror`（只动坏的一端），不要两端全拆。doctor 只看得到 Mac 这一侧；手机里的设置（Wi-Fi 代理、USB 调试授权）要按下面的表人工核对。

| 现象 | 处置 |
|---|---|
| `mirror_ctl.py status` 报连不上 8899 | 先 `mirror_ctl.py doctor` 定位，再 `restart-mirror` |
| App 里报网络错误（Security check / Something's off / 一直转圈），但截图、点按都正常 | 先看 doctor 的 wifi 行：Mac 与手机不在同一网段（最常见是 Mac 被个人热点或别家 Wi-Fi 自动加入抢走，IP 变成热点网段）。切回手机所在 Wi-Fi 并核对 IP；再确认 iPhone 的 Wi-Fi 代理还指向 Mac 当前地址。抓包侧细节见 `references/app-capture.md` |
| 某端「无会话」或 `info` 超时 | 点操作台该端标题栏的 **⟳ 重连**（等价 `restart-mirror --<side>`）；iOS 反复失败看 `wda_keepalive` 与隧道 |
| Android 画面消失、`status` 报 `adb: 无设备` | 先 `system_profiler SPUSBDataType` 看系统 USB 层：有设备说明线通，是手机端 USB 调试掉线（锁屏/授权弹窗）——手机上点允许或切「传输文件」模式；adb 恢复后点 **⟳ 重连** |
| iOS 隧道断（合盖休眠后常见） | 重新 `restart-mirror --ios` 并输 sudo；watchdog 不会代输 |
| iOS WDA 起不来，报 automation mode 超时 | 属 WDA/设备侧问题：先对设备系统版本与 Xcode 的 DeviceSupport（见 `mirror-setup.md` 的 iOS 首次要求） |
| 点按没反应 | 确认用的是百分比坐标；确认该端截图不是旧帧（`shot` 再取一张） |
| 打字没生效 | Appium 的 keys 要求输入框已聚焦，先 `tap` 聚焦再 `keys` |
| 点输入框不弹键盘（Android） | 自动剪贴板同步已默认关闭，正常不会再发生；若在 `mirror.env` 开了 `MIRROR_CLIP_SYNC`，点按正好撞上切输入法的 1~2 秒会不弹，再点一次即可；`http.log` 的 `[clip-sync]` 行会自动切回设备输入法 |
| 录屏停止后报「没有录到内容」 | 看设备是否 `adb shell command -v screenrecord`（没有会走抓帧）；抓帧也没有说明会话/截图不通，先 `⟳ 重连` 再录 |
| 录屏选了「开启声音」但成片没有音轨、开始提示「麦克风没打开」 | 系统设置 → 隐私与安全性 → 麦克风，给运行 mirror 服务的终端/App 打开权限，再 `restart-mirror`；麦克风被别的会议软件独占时也一样录不到 |

## 剪贴板

```bash
scripts/mirror_ctl.py clipboard --side android              # 读
scripts/mirror_ctl.py clipboard --side android --set "文本"  # 写
printf '文本' | scripts/mirror_ctl.py clipboard --side android --set -
```

- **Android 自动同步默认关闭**：Android 10+ 读剪贴板只能临时切到一个无界面输入法，切换的 1~2 秒内点输入框会不弹键盘，所以默认不轮询；要临时取一次用操作台的「取剪贴板」按钮（读一次、切一次，用户自己点的）。确实需要自动同步时，在 `~/.mirror/mirror.env` 里加 `MIRROR_CLIP_SYNC=3`（或启动参数 `--clip-sync 3`），服务每 3s 轮询，内容一变就用 `pbcopy` 推进 Mac 剪贴板（设备上复制 → Mac 直接 Cmd+V）。开启后轮询前会先看输入法状态：软键盘弹着、或输入框有焦点时这一轮跳过；发现输入法被占用会自动切回设备自己的，但切换窗口内的点按仍可能被打断。
- **iOS 真机不支持**：读写在 WDA 层就被拒（`only on Simulator`），接口会原样回这条错误，不要反复重试。
- 首次轮询只记基线、不推送：重启 mirror 不会冲掉 Mac 上正在用的剪贴板。
- 设备剪贴板为空、或这一轮读取失败时不推送：空内容绝不写 Mac 剪贴板，免得把刚截的图 / 刚存的录屏冲掉。
- 已知边界：设备上**重复复制同一段文本**不会再触发同步（值没变，轮询看不出来）；点操作台「取剪贴板」可强制拉一次。
- `pbcopy` 受调用方 locale 影响，C locale 下中文会整段丢失。服务内部已固定 UTF-8 locale；自己写脚本对接时注意别继承精简环境。
- 剪贴板内容不落盘、不打日志。

## 边界

- 单指：点按、滑动、打字、主屏/返回/回车、剪贴板（Android）。长按、多指、拖文件未实现。
- 一个 Appium 服务同时只允许一个会话；多人同时操作会互相打架（没有并发锁）。
- 抓帧约 700ms 一帧，不是视频流；页面/脚本不发请求就不取图。录屏同理：Android 有 `screenrecord` 才是设备侧流畅录制，其余情况按帧拼接（约 2–3fps）。
- 操作台每端设备画面下方是「接口流量」面板（抓包开着时才有数据），看报文、改参数、改返回、打断点见 `references/app-capture.md`。
- 设备日志：iOS 侧依赖本机已安装 `libimobiledevice`（`idevicesyslog`），未安装时仅 iOS 端日志流起不来，Android 走 `adb logcat` 不受影响；`idevicesyslog` 没有历史，只能从点「▶ 开始」之后读；Android 行里没有进程名，「只看 App」仅 iOS 可用；日志与 Bug 证据包可能含登录态与用户数据，等同 flows 的凭据口径（不提交、不贴群、用完删除）。
- 双端同步是「镜像手势」不是「镜像元素」：两端布局不同，同比例坐标不保证落在同一个控件上；`home`/`back` 不同步；默认关闭，开启后一端的删除/支付类操作会同时作用到另一端。
- 打包 Bug 只生成证据包，不调用 Jira；建单由 Claude 按团队口径走 MCP，且先给用户确认。