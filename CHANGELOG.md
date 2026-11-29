# CHANGELOG

## 0.2.1 — 2026-11-29（控制台页面优化）

修了操作台 `assets/mirror/interact.html` 的 3 处问题（其余文件未动）：

1. 标题栏挤压：`.bar b` 加 `white-space:nowrap;flex:none`，接口流量面板的标题栏加 `flex-wrap:wrap`。原因：标题是栏里唯一能被压缩的元素，中文最小宽度一个字，窄屏下会被压成一字一行。
2. 页内贴 token：顶部加 token 输入框 +「授权」按钮，贴完存 `localStorage` 后刷新生效；没 token 时才显示。原来只能手动拼 `?k=` 链接，第一次打开满屏是「需要 token」「token 无效」「读取失败」。
3. 画面空状态：画面区加 `.stageempty` 空状态，没取到第一帧时显示「未连接设备」/ 没 token 时显示「需要先授权」（去顶部授权）；有画面或报错时自动藏起，报错盒子优先。原来没 src 的 `<img>` 直接显示裂图图标。

验证：JS 语法检查通过；单元测试 25/25 通过；本地拉起服务器实测两张截图——无 token 时顶部出现 token 输入框、空状态显示「需要先授权」、「接口流量」横排；带 token 时输入框隐藏、空状态按报错让位（显示「取不到画面」+「重新连接」）。真机画面与抓包未实测（无设备）。

## 0.2.0 — 2026-11-28（修订副本）

本轮修订基于上一轮只读分析发现的问题。原始版本未确认版本号，本文件只记录本次改动。

### 代码修复

1. `scripts/bitrise_install.py` — `pick_platform()`：平台未知时由 `return {...}.get(...) or Fail(2, ...)` 改为查不到就 `raise Fail(2, ...)`。原因：`Fail` 是异常类，`return` 会把它当成平台名字串下去，后续流程误进 iOS 安装分支、报错信息错乱。验证：`pick_platform({'platform': 'windows', 'filename_ext': 'msi'}, 'auto')` 现在抛 `Fail(2, '未知平台：windows')`；apk/ipa/显式平台路径不受影响。
2. `scripts/app_capture.py` — `migrate_legacy()`：损坏的 legacy `state.json` 原先直接 `json.loads`，坏文件导致 traceback 退出。现加 `try/except (OSError, ValueError)`：读坏就改名备份为 `state.json.corrupt-<时间戳>` 并打印提示，用默认值继续，不崩；合法但非 dict 的 JSON 也按无状态处理。正常路径不变（死进程状态照旧清理）。
3. `assets/mirror/mirror_server.py` — `Handler._body()`：新增 `MAX_BODY_BYTES = 10MB` 上限。原来按 `Content-Length` 无上限读 body，一次超大 body 能撑爆内存。现超限只读上限内的字节并写 `[warn]` 日志、再抛 `ValueError`（各调用点已统一转 400 JSON），不悄悄用半截数据；`Content-Length` 为负也明确报错。10MB 的取数：点按/打字/剪贴板、断点决策等操作体都是小 JSON，10MB 绰绰有余。
4. `assets/mirror/mirror_server.py` — GET `/api/<side>/shot`：截图失败后仍异常，原先 `raise` 走外层通用处理、回一个 502（异常类名 + 原文）。现直接返回 HTTP 500 + JSON 错误体（`{"error": "截图失败：..."}`），会话重建期内仍回 503。页面按 JSON 读错误信息，不再只有白屏。
5. `scripts/bitrise_install.py` — `install_ios()`：UDID 匹配原先是 `udid == device or udid.startswith(device)`，多台设备前缀相近会静默取第一台。现精确匹配优先；前缀只在唯一匹配时接受；撞车时报错并列出候选 UDID，要求给完整 UDID；找不到照旧报错。

### 脱敏（对外分享用）

包内原有雇主内部标识已全部替换为示例值或参数化；配好 `mirror.env` 后功能不变。以下只写改动后的示例值，不列原值。

- `assets/mirror/mirror_server.py`：默认 bundle / 包名改为示例值 `com.example.app`（3 处，仍走 `MIRROR_IOS_BUNDLE` / `MIRROR_AND_PACKAGE` 环境变量优先）；Deep Link 示例改为 `example://home`；QA 工具面板占位账号、环境 host、默认账号、默认测试环境名改为示例值；日志过滤 docstring 里的示例 bundle 改为 `com.example.app → app`；外部 QA 工具目录引用改为通用名 `qa-tools`（注释、docstring、自探测路径、报错提示）。
- `assets/mirror/interact.html`：Deep Link 占位改为 `example://home`（2 处输入框 + 默认历史 + toast）；「只看 App」提示里的进程名改为通用表述；域名过滤占位改为 `example.com`；QA 工具面板标题与空态提示改为 `qa-tools`，示例路径里的内部团队名一并去掉。
- `scripts/app_capture.py`：`APP_PACKAGE` 由写死的内部包名改为读 `mirror.env` 的 `MIRROR_AND_PACKAGE`，没配时默认 `com.example.app`（新增 `_mirror_env_value()` 辅助函数）。
- `scripts/bitrise_install.py`：版本回读示例注释改为 `ExampleApp com.example.app 1.0.0 1`。
- `scripts/mirror_bootstrap.py`：`DEFAULTS` 里的 bundle / 包名 / Activity 默认值改为示例值（`com.example.app` / `com.example.app.MainActivity`）；QA 工具目录自探测改为 `qa-tools`，相关注释里的内部团队名去掉；「应用标识」注释改为「默认示例 App」。
- `scripts/tests_unit/test_mirror_server_features.py`：测试夹具里的进程名改为 `ExampleApp`、Deep Link 改为 `example://home`、`app_id` 改为 `com.example.app`。
- `SKILL.md`：Deep Link 示例改为 `example://home`；QA 工具面板说明里的内部工具目录名改为「外部 QA 工具目录」，工具举例改为指向 `references/remote-control.md` 的白名单表。
- `references/remote-control.md`：内部工具目录名改为 `qa-tools`；bundle 末段示例改为 `com.example.app → app`。
- `references/mirror-setup.md`：App 标识改为「默认示例 App」。
- `references/bitrise-install.md`：版本回读示例改为 `ExampleApp com.example.app 1.0.0 1`。
- `references/app-capture.md`：规则示例 host 改为 `api.example.com`；域名过滤示例改为 `example.com`。
- 全包扫查：雇主内部标识均已清零（`grep -rni` 无命中）。未发现硬编码密钥、token、密码、设备 UDID（与上一轮结论一致）。

### 新增文件

- `README.md`：包说明、依赖清单与版本、一条命令安装、快速演示、外部 skill 说明、凭据提醒。
- `CHANGELOG.md`：本文件。
- `VERSION`：`0.2.0`（修订副本；原作者版本号未确认）。
- `.gitignore`：`flows.jsonl`、`presets.json`、`*.log`、`__pycache__/`、`*.pyc`（运行期文件含凭据，不要随包发出）。
- `references/README-mirror.md`：mirror 服务端搭建要点（`mirror_server.py` 注释引用的文件原先不存在，现新建；跨机访问走 SSH 端口转发）。
- `scripts/tests_unit/test_core_paths.py`：核心路径单测（见下）。

### 测试

- 新增 `scripts/tests_unit/test_core_paths.py`（12 个用例，标准库 unittest，零新依赖）：tap 坐标换算（比例→像素，含边界 0/1）、token 鉴权（请求头优先、?k=、错 token 拒绝）、录制状态机（无会话 / adb 不可用 / 未在录制都明确报错）、断点决策（`decide_break` 落盘 decisions/<id>.json，文件 0600，mock 决策可往返）。
- 全量：`python3 -m unittest discover -s scripts/tests_unit` → 25/25 通过（原 13 个 + 新 12 个）。
- 全部脚本 `python3 -m py_compile` 通过。

### 改名与补漏（2026-11-29，主助手复核时追加）

- 改名：`qa-device` → `mobile-qa-console`（中文名：真机测试工作台）。改动范围：目录名、SKILL.md 的 name 与标题、README.md、mirror_server.py（含 `_capture_tool()` 里拼 `app_capture.py` 路径的那处，是功能性引用，改名后必须同步改，否则找不到脚本）、mirror_bootstrap.py 生成的配置文本。
- 补漏：`assets/mirror/restart-mirror` 的 4 处默认值在上一轮脱敏中漏掉了，本轮已改成示例值。复核时全包 grep 已清零。
