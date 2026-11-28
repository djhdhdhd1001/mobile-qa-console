# 抓 App 接口流量：日志、抓包、改请求参数与断点

目标是「一边远程操作手机，一边看 App 发了什么请求，必要时改掉请求参数或返回结果再发」。只用于测试机 + QA 环境。

## 三种能力与怎么选

| 需求 | 用哪条 | 要不要装证书 | 能不能改 |
|---|---|---|---|
| 看 App 调了哪些接口、返回什么 | `app_capture.py logs` | 不要 | 不能（只读日志） |
| 看完整请求/响应（HTTPS 明文），随时改参数/改返回/打断点 | `app_capture.py start` + 操作台接口面板 | 要（设备一次性） | 能 |
| 按规则自动改写（长期生效、不用手工放行） | `start` + `rule add` | 要 | 能 |

`logs` 走的是 App 自己打在 logcat 里的 OkHttp 日志（tag `okhttp.OkHttpClient`），零依赖、随开随用；`start` 走本机 mitmproxy，能力全但需要设备信任 CA。抓包数据在**实机操作台页面**（链路 B 的 8899）每端下方直接看，不用开 mitmproxy 的 web 界面。

每种跑起来会看到什么：`logs` 直接往终端打印请求行（时间/状态/耗时/方法/URL，`--body` 再带请求与响应体）；`start` 成功打印一行「抓包已启动：设备 <serial> → 127.0.0.1:8081（pid <pid>）」，之后 `status` 的「流量」计数随 App 请求增长；`flows` 每行一条，与 `logs` 同格式；`rule add` 打印规则 id 并提示热加载。操作台的接口面板只在 `start` 之后、且 App 真的发了请求时才有行。完整输出样例见 SKILL.md 的链路 C。

## 架构

```
Android                                    iOS
App ──系统代理 127.0.0.1:8081──▶            App ──Wi-Fi 代理 Mac局域网IP:8082──▶
        adb reverse（USB 隧道）                    （同一 Wi-Fi 直连，无 adb）
                    │                                        │
                    ▼                                        ▼
           mitmdump（本机，只听回环 / 局域网地址）
                    │  assets/capture/capture_addon.py
                    ├─ ~/.mirror/capture/android/  flows.jsonl  每条流量一行 JSON
                    │                              rules.json   改写/断点规则（mtime 热加载）
                    │                              breaks/      命中断点时的快照（操作台读）
                    │                              decisions/   操作台写回的决定（放行/mock+修改）
                    └─ ~/.mirror/capture/ios/      同上
```

- **按端分开**：`--side android|ios`，两个目录互不干扰，可以同时抓两端。不传时自动跟当前在跑的会话，都没有就按 android。
- Android 代理只监听 `127.0.0.1`，设备通过 `adb reverse` 走 USB，不监听局域网。
- iOS 没有 adb reverse，代理监听本机 Wi-Fi 地址（`--listen-host` 可指定），iPhone 连**同一 Wi-Fi** 后手动设代理；退出时 iPhone 上也要手动关代理。
- 抓包期间 Mac 必须一直持有 `start` 时那个局域网地址：Mac 换网（合盖重连、被个人热点或别家 Wi-Fi 自动加入抢走）后监听地址失效，App 会表现为全部请求失败——重跑 `start --side ios`，并在 iPhone 上把代理改成 Mac 的新 IP。
- 端口默认 Android 8081 / iOS 8082；`stop` 只清理自己记录的端口。

## 前置：mitmproxy 与 CA

```bash
scripts/app_capture.py doctor          # 先看缺什么
scripts/app_capture.py install-proxy   # 在本机建 venv 装 mitmproxy（一次性，需 Python 3.12–3.14）
# 或：brew install --cask mitmproxy
```

CA 证书（一次性，设备侧人工动作）：

```bash
scripts/app_capture.py cert --push --side android   # 推到设备下载目录并打印安装步骤
scripts/app_capture.py cert --side ios              # 打印 iOS 的 mitm.it 安装与完全信任步骤
```

- **Android 10 / EMUI**：设置 → 安全 → 更多安全设置 → 加密和凭据 → **从存储设备安装**（EMUI 的入口名，页面上没有「安装证书」字样）→ 仍要安装 → 选「下载」里的 `mitmproxy-ca.crt` → 命名（如 `mitmproxy`）→ 凭据用途选 **VPN 和应用** → 确定。文件选择器默认停在「最近」会是空的，点左上角 ☰ 进「下载」。
- **Android 要求先有锁屏密码**才能安装用户证书。没有锁屏的测试机需要先设一个——这是链路 C 唯一会长期改变设备状态的步骤，按需再做。
- **iOS**：`start --side ios` 后 iPhone Safari 打开 `http://mitm.it` 下载描述文件 → 设置里安装（「已下载描述文件」）→ 设置 → 通用 → 关于本机 → **证书信任设置** → 打开 mitmproxy 的完全信任。两步都在手机上人工完成。
- 装完跑 `scripts/app_capture.py cert --done --side <side>` 记录，`status` 会显示是否确认过。
- QA 包的 `networkSecurityConfig` 信任 user 证书（`res/xml/network_security_config_debug`），所以装到用户证书区就够，不需要 root。

## 常用命令

```bash
# 请求日志（免证书）：清缓冲 → 操作 App → 拉最近 5 分钟
scripts/app_capture.py logs --clear
scripts/app_capture.py logs --since 300
scripts/app_capture.py logs --since 300 --grep withdraw --body

# 抓包（Android）
scripts/app_capture.py start --side android            # 默认 8081
scripts/app_capture.py start --side ios                # 默认 8082，打印 iPhone 要填的代理地址
scripts/app_capture.py status --side android
scripts/app_capture.py flows --side android --limit 30
scripts/app_capture.py flows --side android --method POST --path /biz-api/v1/private/wallet --body
scripts/app_capture.py stop --side android             # 收工必跑：清设备代理 + 关端口（iOS 是提示你去关 Wi-Fi 代理）

# 按规则自动改（热加载，不用重启代理）
scripts/app_capture.py rule add --side android --path /biz-api/v1/private/wallet/withdraw \
  --method POST --set amount=1 --set currency=PHP
scripts/app_capture.py rule add --side android --path /biz-api/v1/private/user/user-info --set lang=zh
scripts/app_capture.py rule list --side android
scripts/app_capture.py rule clear --side android
```

`flows` 的筛选：`--path` 子串（`re:` 前缀当正则）、`--method`、`--host`、`--since 秒`、`--body`、`--json`。
`logs` 的时间来自设备 logcat 的 epoch 时间戳（默认看最近 120 秒，`--since 0` 看整段缓冲），设备时钟漂移会导致 `--since` 偏差。`logs --clear` 清的是**整台设备**的 logcat 缓冲（不只这个 App）。
日志能不能看到 body 取决于包里的 OkHttp 日志级别——QA 包默认开着；正式包常常只剩 URL。

## 操作台里的接口面板（看流量、改参数、改返回、打断点）

抓包开着时，操作台页面（`mirror-open` 打开的 8899）每端设备画面下面就是「接口流量」面板，数据来自该端的 `flows.jsonl`：

- 行上显示时间、状态码、方法、路径、耗时；`⏸` = 这条命中断点，`✎` = 被改写过。
- 两个过滤框：左边按 **path 子串**筛（如 `/biz-api/`），右边按 **域名子串**筛（如 `example.com`，对应接口 `host` 参数）；两个可以叠加。
- **清除**按钮把当前列表清空：服务端只在 `~/.mirror/capture/<side>/cleared_at` 记一个时间戳，列表从此刻起重新累积，`flows.jsonl`、断点、规则都不动；刷新页面后清空状态仍保持。
- **▾** 折叠/展开整个流量面板，折叠后上方设备画面能放到最大。
- 面板顶部有一条横向手柄：按住上拉展开看更多历史流量（列表会按高度多取一些），下拉收起；双击手柄恢复自适应高度。高度按端记在浏览器里，刷新保持。
- 面板上的 **只看接口**（默认勾选）隐藏图片、CSS/JS、字体、音视频等静态资源，只留接口请求；取消勾选看全部。判定看响应 `Content-Type` 与 URL 后缀，拿不准的一律算接口。接口层对应 `GET /api/capture/<side>/flows?api_only=1`，静态资源在截断前就被过滤，不会被刷屏挤出窗口。
- 点一行展开详情：请求头 / 请求体 / 响应头 / 响应体、已改写项、断点记录，末尾两个按钮：
  - **这条请求上打断点（编辑参数）**
  - **这条响应上打断点（编辑返回）**
- 响应体：能解析成 JSON 就默认按缩进高亮展示，**数字照抄原文**（19 位订单号这类大整数不会因 JS 精度被改写）；标题行 **JSON/原文** 按钮来回切，**复制 curl** 把这条请求还原成可直接跑的 curl 命令（带抓到的请求头与请求体），**复制体**复制响应体原文。响应体下面的横条手柄可以拖动放大/缩小显示区域，双击恢复默认高度，高度记在浏览器里。轮询刷新列表时，正在看的详情会按原记录恢复，不会被新流量顶掉。
- 响应体超过 16KB 的部分没有抓到，标题行会标「已截断」。
- 加了断点会在面板顶上出现 chip（`断请求 · /path ×`），点 `×` 删除；也可以直接在详情里反复加。
- 断点命中时（让 App 再触发这条请求）出现卡片：
  - 顶部是方法+URL+剩余秒数；正文框预填当前请求体/响应体，可直接改整体 body；
  - `改参数 k=v`（换行分隔）按 JSON/form/query 改单个字段；`删除` 填逗号分隔的字段名；
  - **放行（应用修改）** 把修改后的请求/响应继续发出去；
  - **Mock：不请求，直接回** 不发给后端，按状态码 + 正文直接回给 App（请求断点时是一份合成响应，响应断点时是改掉返回）。
- 断点默认等 120 秒，超时自动原样放行，避免把 App 挂死（`break_timeout` 可调）。
- **请求断点与响应断点的先后**：一条请求先命中请求断点，点「放行」后才会真正发出、拿到响应，响应断点这时才可能出卡片。请求断点一直挂着时，响应断点永远不会出现；而 App 自己的请求超时通常比 120 秒短，挂久了请求会被 App 取消，响应也就没了。**只想改返回就直接打响应断点**，别同时挂请求断点；两种都打时要先放行请求。同一条请求的同类断点只保留一个（重复添加会复用已有规则，不会再生成新卡片）。
- 只改 body 不动 `改参数` 时按原样发；两者同时用时以 body 为准（先把字段改上去，再整体替换）。

## 规则文件格式

`~/.mirror/capture/<side>/rules.json`，`rule add` 与操作台都只是往里追加，也可以手改（改完下一条请求生效）：

```json
{
  "rules": [
    {
      "id": "r12345",
      "enabled": true,
      "method": "POST",
      "host": "api.example.com",
      "path": "/biz-api/v1/private/wallet/withdraw",
      "where": "json",
      "set": {"amount": "1"},
      "remove": ["fee"],
      "headers": {"x-debug": "1"},
      "body": null,
      "response": {"where": "json", "set": {"status": "9"}, "body": null},
      "break": null
    }
  ]
}
```

- `method` / `host` 可省略（不限制）；`host` 是子串匹配。
- `path` 是**不含 query** 的路径，子串匹配；`re:` 前缀按正则。
- `where` 不填时按内容推断：`application/x-www-form-urlencoded` 改 form，其余按 JSON 改；要改 URL 上的参数得显式写 `where: "query"`。JSON 只有顶层对象能改。
- `set` 的值一律按字符串写入；类型敏感的参数用 `body` 整体替换。
- `response` 与顶层同构（`where/set/remove/headers/body`），作用在响应上；响应改写不需要断点，命中即生效，操作台里不会停。
- `mock` 是**直接回给 App、不请求上游**：`{"status":500,"body":"...","content_type":"application/json"}`；用于构造接口不可用/错误返回。
- `delay` 是命中后**先等 N 秒**再放行（或再 mock）；用于构造加载慢、超时、资料迟到。`mock` 与 `delay` 可同时写，先延迟再回 mock。
- `break` 取 `"request"` 或 `"response"`：命中的请求/响应暂停等操作台决定，`break_timeout` 秒（默认 120）内没决定就原样放行。
- 一条请求只应用第一条命中的规则（按文件顺序）。规则文件写坏时规则停用，抓包不受影响。

断点协议（操作台与服务端通过文件通信，手工也能用）：

- addon 命中断点写 `breaks/<id>.json`（方法/URL/头/体/超时快照），操作台每 1.2 秒轮询展示；
- 操作台把决定写进 `decisions/<id>.json`：
  `{"action":"release"|"mock","set":{...},"remove":[...],"headers":{...},"body":"...","mock_status":200,"mock_body":"..."}`；
- addon 每 0.15 秒查一次，取走后两边文件都删掉。

## 构造接口异常态（mock / 延迟）

用规则把某个接口临时打到「不可用 / 超时 / 迟到」，是构造异常前置态最便宜的一层；完整判定与还原清单见 `app-precondition-construction`。

```bash
# 1) 接口不可用：直接回 500，请求不会到后端
scripts/app_capture.py rule add --side android --path /biz-api/v1/private/user/user-info \
    --mock-status 500 --mock-body '{"code":500,"message":"injected"}'

# 2) 资料迟到：8 秒后再放行
scripts/app_capture.py rule add --side android --path /biz-api/v1/private/user/user-info --delay 8

# 3) 只回 body 不指定状态码 → 200
scripts/app_capture.py rule add --side android --path /some/api --mock-body '{"code":0,"data":{}}'

# 验注入是否生效 + 计数
scripts/app_capture.py flows --side android --path user-info --since 60 --json

# 收工
scripts/app_capture.py rule clear --side android
scripts/app_capture.py stop --side android
```

判读：

- `flows` 里被 mock 的行 `rule` 有值、`rewritten` 带 `mock<500>`；被延迟的行 `rewritten` 带 `delay=8s`，`ms` 明显增大。两者都可直接截图作证据。
- 计数类断言先跑三种基线（首页静置 / 冷启无触发 / 正常态），单次触发数减去基线再归因；不要拿总请求数当触发器次数。
- 要「一次性的返回改写」用操作台断点 +「Mock：不请求，直接回」；要长期生效、每次触发都命中才用规则。
- 收尾必须 `rule clear` + `stop`；`stop` 后确认设备 `http_proxy` 已清，否则下一轮 App 全部断网。

## 抓包自愈守护（macOS 可选）

如果测试机长期挂着抓包代理，拔插数据线或 `adb` 重启会清掉 `adb reverse` 或退出 `mitmdump`，导致手机断网。可用 `scripts/capture_watchdog.py` 作为本机后台守护（每 5 秒幂等检查 8081/8082 端口、`adb reverse tcp:8081` 与 Android 全局代理）：

```bash
python3 scripts/capture_watchdog.py --install    # 生成并加载 macOS launchd 守护
python3 scripts/capture_watchdog.py --status     # 查看守护运行状态
python3 scripts/capture_watchdog.py --uninstall  # 卸载守护
```

- 开关配置：`~/.mirror/capture-watch.json`（默认 `{"android": true, "ios": true}`）；临时暂停 `touch ~/.mirror/capture-watch.paused`（删除即恢复）。
- 守护日志：`~/.mirror/capture-watchdog.log`。

## 常见故障

| 现象 | 处置 |
|---|---|
| `start` 后 App 所有请求失败 | CA 没装或没被信任。看 `status` 的 TLS 失败计数；按 `cert` 步骤装证书，或先 `stop` 恢复 |
| `status` 显示设备代理有值但没有会话 | 上次没收尾：`app_capture.py stop --side <side>`（或 `adb shell settings delete global http_proxy`） |
| 设备拔线后 `stop` 报「设备不在线」 | 代理还挂在手机上：插回后重跑 `stop`；急着换设备就 `start --force`（只覆盖本机状态，不清那台设备的代理） |
| Android 面板没有新流量、App 请求全失败，`status` 里 reverse 显示「无」 | adb server 重启过（`kill-server`、USB 掉线重连）会清掉 reverse：设备代理还在，但请求到不了本机。跑 `app_capture.py start --side android` 会自动补回 reverse 与设备代理（`status` 也会给这条提示）；操作台「⟳ 重连」也会自动做这一步，reverse 原本断了还会顺带重启 App 让它重新加载 |
| `flows` 里没有流量 | 确认 `start` 成功、App 在前台发过请求；有些 App 不走系统代理（OkHttp 默认走） |
| iOS 面板一直没流量 | 按顺序排：① Mac 与 iPhone 是否同一 Wi-Fi——Mac 被个人热点自动加入抢走后 IP 会变成热点网段（`ipconfig getifaddr en0` 与 `system_profiler SPAirPortDataType` 里的当前 SSID 一起看）；② iPhone 的 Wi-Fi 代理是否还指向 Mac 当前地址（重连 Wi-Fi 或手动改过会被重置成关闭）；③ Mac 换过网，8082 绑的旧地址已失效——重跑 `start` 并更新手机代理；④ CA 装了但没开完全信任 |
| 改了规则但没生效 | `rule list --side` 看是否命中（method/path 不匹配）；`flows --body` 看 `rewritten` 字段 |
| 断点卡片不出现 | 规则 chip 在不在；请求是否真的走到了（method/path 要对上）；卡片 120 秒不处理会自动放行，过期就再触发一次 |
| 断点后 App 一直转圈 | 操作台页面被关了、没人放行；等超时自动放行，或删掉断点规则 |
| `adb reverse` 失败 | 重插 USB，确认 `adb devices` 在线；换端口重试 |
| mitmdump 起不来 | 看 `~/.mirror/capture/<side>/mitm.log`；venv 装的版本不匹配就跑 `install-proxy --python` 重装 |
| 端口被占 | `start --port 8082`（`stop` 只清理自己记录的端口） |

## 安全边界

- `flows.jsonl` 里有完整的请求头（含 `auth-token`、cookie）和响应体，**等同登录凭据**：目录 0700、文件 0600，不要提交、不要贴群，排查完可 `flows --clear`。
- 断点等于**实时改写真实流量**：能改金额、改状态、改返回。只在测试账号/QA 环境用，别对着生产账号的会话放行被改过的请求。
- 操作台接口同样要 `~/.mirror/token`（页面地址里的 `?k=`），不要把这个带 token 的地址贴出去。
- Android 代理只听 `127.0.0.1`，设备侧通过 adb reverse 接入，不要把监听地址改成 `0.0.0.0`。iOS 必须监听局域网地址，用完在 iPhone 上关掉 Wi-Fi 代理，Mac 这边 `stop`。
- `start` 会临时修改设备全局代理，`stop` 必须执行；异常退出后按「设备代理有值但没有会话」处置。
- 只用于测试机与 QA 环境；不要对装在自己主力手机上的生产账号做 MITM。
- 安装 CA 是设备级持久变更（用户证书区），换机/重置后要重做。