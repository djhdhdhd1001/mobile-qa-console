# iOS 真机接入 Appium（XCUITest driver）——前置检查单与故障分诊

把一台 iPhone 接到能跑 Appium 业务会话的状态，按闸门顺序核；哪道闸红了就从哪道修。命令均在 Mac 上执行。

## 前置硬闸（按序）

1. **设备连接与配对**
   - `xcrun devicectl list devices` 目标设备 = `connected`（或 `available (paired)`）。
   - 交叉验证：`appium driver run xcuitest list-real-devices` 能在 usbmux 层看到该 UDID。
   - 口径提醒：`xcrun xctrace list devices` 把设备列在 Offline 区不代表不可用，以 devicectl 与 list-real-devices 为准。

2. **开发者模式**
   - `xcrun devmodectl list` 目标 UDID = `enabled`。
   - 未开则手机上：设置 → 隐私与安全 → 开发者模式 → 开启（开启后设备会重启一次并弹确认）。

3. **工具链体检**
   - `appium driver doctor xcuitest` 要求 0 项必改；输出会确认 `appium-ios-remotexpc` 已装（driver 依赖自带，正常安装即有）。

4. **Xcode 有可用的签名账号**
   - Xcode → Settings → Accounts 列表里有 Apple 账号。
   - `security find-identity -v -p codesigning` 至少 1 枚 Apple Development 证书。
   - 账号在列表但证书 0 枚＝私钥丢失/未生成：走第 5 步在 WDA 工程里触发 Xcode 重建（弹 missing private key 时点 Revoke and recreate）。

5. **WebDriverAgent 首次构建与安装（一次性）**
   - `appium driver run xcuitest open-wda` 打开工程。
   - 工程编辑器 TARGETS 列表选 **WebDriverAgentRunner**（认准该 target；IntegrationApp 等其它 target 不需要配置，scheme 也务必选 WebDriverAgentRunner，跑错 target 会撞无关签名错误）。
   - Signing & Capabilities：勾 Automatically manage signing → Team 选个人 Personal Team（有付费开发者团队账号则选团队，可走自动 profile）。
   - Bundle Identifier 改成唯一反域名式样（如 `com.<标识>.WebDriverAgentRunner`）：默认值 `com.facebook.WebDriverAgentRunner` 已被注册，个人 team 注册不下来，报 "Failed Registering Bundle Identifier" 就是这个原因。
   - 运行 destination 选目标 iPhone（Product → Destination），**Product → Test（⌘R）**跑一次——只有 test 会把 WDA 装进手机，Build（⌘B）不算。
   - 期间弹钥匙串授权（codesign 访问私钥）一律选 **始终允许**，否则自动化上下文里每次都会失败。

6. **设备侧信任开发者证书（一次性）**
   - 症状：会话报 xcodebuild code 65，深层错误 "The application could not be launched because the Developer App Certificate is not trusted"——此时 WDA 已安装成功，仅启动被拦。
   - 处理：手机 设置 → 通用 → VPN 与设备管理 → 开发者 App 区块 → 对应 Apple ID → 信任。该区块只有 WDA 真正装上且尝试过启动后才会出现。
   - 个人签名的 profile 有时效（约 7 天），到期无碍：直接重跑会话即自动续期——driver 带 `-allowProvisioningUpdates` 调 xcodebuild，profile 在构建中自动重签刷新（开发口径 11-19 确认）。自动续路失败（重跑仍报 profile revoked/expired）才回退 GUI：open-wda 工程 ⌘R 刷新。

7. **Remote XPC 隧道（iOS 18+ 推荐常驻）**
   - `sudo appium driver run xcuitest tunnel-creation` 后台常驻，多设备共用一个注册表进程。
   - driver 在会话建立时自动探测注册表；无隧道时走 usbmux 回退，WDA 拉起与主要命令仍可用、日志/监控类功能受限（driver 文档 Feature Availability 表）。

## 会话 caps 要点

- 目标设备用 `udid` 指定；只连一台时仍建议显式写。
- app 侧二选一：`bundleId`（attach 已装 app，保留登录态与数据，日常首选）或 `app`（指向 ipa 重装，会把 app 数据重置到包内状态）。安装包与 ipa 是两种编译产物，ipa 装不上模拟器、simulator `.app` 装不上真机。
- WDA 签名三件套与 Xcode 工程保持一致：`xcodeOrgId`（Team ID）、`xcodeSigningId`（`Apple Developer`）、`updatedWDABundleId`（第 5 步改的那个 bundle id）。Team ID 取法：`security find-certificate -c "Apple Development: <邮箱>" -p | openssl x509 -noout -subject` 输出里的 OU 字段，或 WDA 产物 `embedded.mobileprovision` 的 `TeamIdentifier`。
- `allowProvisioningDeviceRegistration: true`＝xcodebuild 自动补 `-allowProvisioningUpdates`，新设备自动登记进 profile。
- 会话建立后 `driver.update_settings({"waitForQuiescence": false, "waitForQuiescenceIncludingAnimationsIdle": false})`：带动画的页面里 find/click 不再阻塞等静止，等待节奏交回代码轮询。

## 失败分诊表

| 症状 | 定位 | 处置 |
|---|---|---|
| code 65，build/install 均绿、该环境近期同配置绿过 | 瞬态通道占用（上一会话残尾、端口竞发） | 先原样重试会话一次，顺手 `pgrep -fl xcodebuild` 清残留；重试即过＝结案，省掉整轮取证；重试仍红才进下面三型分诊 |
| code 65，日志停在编译/签名段 | 签名面 | 核对 bundle id 注册、Team 选择、钥匙串 Always Allow；账号证书没了走第 4/5 步重建 |
| code 65，日志含 "Developer App Certificate is not trusted" | 设备信任面（安装已成功） | 第 6 步 Trust |
| code 65，日志含 profile revoked/expired | 个人签名过期 | 直接重跑会话（带 -allowProvisioningUpdates 自动续期）；仍红才 open-wda ⌘R 刷新，刷新后复查 Trust |
| 构建通过、8100 端口 connection refused | 隧道/端口转发面 | 起 tunnel-creation；增大 `wdaLaunchTimeout` |
| 手机上 "Automation running" 横幅常驻不退 | 上一轮会话留了孤儿进程（干净收车同样会留：teardown 的 `driver.quit()` 不回收本地 xcodebuild） | `pgrep -fl xcodebuild` 找残留 kill 掉；每轮跑测末步例行清一遍，否则占住 WDA 通道影响下一轮 |
| 跑错 target 报无关签名错（如 IntegrationApp requires a development team） | scheme 选择 | scheme 与 TARGETS 都回到 WebDriverAgentRunner |

## 取证配方（报错只给笼统 65 时）

- appium 3 的日志参数是 `--log <file>`（短参 `-g`）；配 `--log-level debug`。
- caps 加 `showXcodeLog: true`，xcodebuild 完整 stderr 进 server 日志文件。
- 手动复现用 driver 真实形态：`xcodebuild build-for-testing test-without-building -project WebDriverAgent.xcodeproj -scheme WebDriverAgentRunner -destination "id=<UDID>" -allowProvisioningUpdates DEVELOPMENT_TEAM=<TeamID> CODE_SIGN_IDENTITY="Apple Development"`（在 driver 自带的 appium-webdriveragent 目录内执行）。
- 多会话共享：一个 appium server 支持并发多设备会话（各会话 `udid` 唯一即可），新接入的 iOS 会话与在跑的 Android 会话不互斥；自动化代码里的 server 探测逻辑是「在则复用、不在才起」，不存在抢停对方 server 的路径。

## 与模拟器面的分工

- 模拟器无需签名、账号、隧道，装包体系独立（simulator 产物）；适合并行第二实例与冒烟。
- 正式判定以真机形态为准：推送、生物识别、弹窗时序与性能在模拟器上有系统性差异，红帧需回真机复核。
