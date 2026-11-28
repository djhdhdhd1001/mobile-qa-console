// wda_keepalive.mjs —— 通过 RemoteXPC 隧道把 WebDriverAgent 常驻在 iOS 真机上
//
// 由 restart-mirror 以环境变量驱动，不写死设备与路径：
//   MIRROR_UDID_IOS      设备 UDID（必填）
//   MIRROR_IOS_VERSION   iOS 版本号，如 27.2（缺省 0，部分版本探测会跳过）
//   MIRROR_WDA_LIB       appium-xcuitest-driver 的 build/lib 目录
//   MIRROR_WDA_RUNNER    WDA runner bundle 前缀（自建 WDA 时改成自己的，默认 Appium 官方）
//
// 依赖：Xcode 的 xcuitest driver 已安装、设备已通过 tunnel-creation.mjs 建好隧道。

const H = process.env.HOME;
const LIB = process.env.MIRROR_WDA_LIB || `${H}/.appium/node_modules/appium-xcuitest-driver/build/lib`;
const UDID = process.env.MIRROR_UDID_IOS;
const VERSION = process.env.MIRROR_IOS_VERSION || '0';
const RUNNER = process.env.MIRROR_WDA_RUNNER || 'com.facebook.WebDriverAgentRunner';

if (!UDID) {
  console.error('缺少 MIRROR_UDID_IOS，无法启动 WDA');
  process.exit(2);
}

const { RemoteXPCFacade } = await import(`${LIB}/device/remote-xpc/facade.js`);
const { runXCTestViaRemoteXPC } = await import(`${LIB}/device/xctest-remotexpc.js`);

const log = {
  info: (...a) => console.log('[i]', ...a),
  warn: (...a) => console.log('[w]', ...a),
  error: (...a) => console.log('[e]', ...a),
  debug: () => {},
  infoOnce: () => {},
  warnOnce: () => {},
};

const facade = new RemoteXPCFacade(UDID, VERSION, log, true);
await facade.determineAvailability();
const r = await runXCTestViaRemoteXPC(
  UDID,
  `${RUNNER}.xctrunner`,
  `${RUNNER}.xctrunner`,
  RUNNER,
  facade,
  'ui',
  [],
  {},
  43200000,
);
console.log('SESSION-END', JSON.stringify(r).slice(0, 300));