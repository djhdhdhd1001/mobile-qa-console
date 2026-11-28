#!/usr/bin/env bash
# watchdog.sh —— 双端投屏长期待机守护（由 launchd 常驻）
#
#   每 INTERVAL 秒探一次：投屏服务 → iOS 会话 → Android 会话；
#   哪一环没了就用 restart-mirror 就地重建，重建不了写日志等人工。
#   同时保证 caffeinate 在跑——Mac 空闲睡眠会掐断 iOS 隧道、冻结 Appium。
#
#   ~/.mirror/watchdog.sh                  # 前台跑，Ctrl-C 退出
#   WATCHDOG_INTERVAL=30 ~/.mirror/watchdog.sh
#
#   日志：/private/tmp/mirror-logs/watchdog.log
#
# 设计约束：launchd 里没有 TTY，sudo 必然失败，所以导出 MIRROR_NO_SUDO=1——
# iOS 隧道断掉时只报不做（隧道要 root，人工跑 restart-mirror --ios 输一次密码）。

set -uo pipefail

MIRROR_DIR="$HOME/.mirror"
RUNTIME=/private/tmp
LOGDIR="$RUNTIME/mirror-logs"
LOG="$LOGDIR/watchdog.log"
# 本机配置（设备、路径、要不要兜底 Wi-Fi）统一放在 mirror.env 里
[ -f "$MIRROR_DIR/mirror.env" ] && . "$MIRROR_DIR/mirror.env"
# restart-mirror 位置：PATH 优先，其次 ~/.local/bin，最后 bootstrap 安装的 ~/.mirror/bin
RESTART=$(command -v restart-mirror 2>/dev/null || true)
[ -n "$RESTART" ] || RESTART="$HOME/.local/bin/restart-mirror"
[ -x "$RESTART" ] || RESTART="$HOME/.mirror/bin/restart-mirror"

INTERVAL=${WATCHDOG_INTERVAL:-45}
MAX_LOG=$((100 * 1024 * 1024))     # 单个日志超过 100MB 就地清空（Appium info 日志长得快）

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export MIRROR_NO_SUDO=1

mkdir -p "$LOGDIR"

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$LOG"; }

# ---- 探测 ----
http() { curl -s -o /dev/null -w '%{http_code}' --max-time "${2:-8}" "$1" 2>/dev/null || echo 000; }

sid_of() { [ -f "$RUNTIME/$1" ] && tr -d '\r\n' < "$RUNTIME/$1"; }

side_alive() { # <port> <sid 文件名>
  local sid; sid=$(sid_of "$2")
  [ -n "$sid" ] || return 1
  [ "$(http "http://127.0.0.1:$1/session/$sid/window/rect" 20)" = 200 ]
}

gateway_ok() { [ "$(http "http://127.0.0.1:8899/api/ping" 5)" = 200 ]; }

tunnel_up() {
  curl -s --max-time 5 http://localhost:42314/remotexpc/tunnels 2>/dev/null \
    | grep -Eq '"activeTunnels" *: *[1-9]'
}

# ---- 动作 ----
ensure_caffeinate() {
  pgrep -f "caffeinate -i -s" >/dev/null 2>&1 && return 0
  nohup caffeinate -i -s >/dev/null 2>&1 </dev/null &
  log "caffeinate 已拉起（阻止 Mac 空闲睡眠）"
}

repair() { # <restart-mirror 参数...>
  log "→ 触发修复：restart-mirror $*"
  "$RESTART" "$@" >> "$LOG" 2>&1
  log "← 修复结束（exit=$?）"
}

trim_logs() {
  local f sz
  for f in "$LOGDIR"/*.log; do
    [ -f "$f" ] || continue
    # 看实际占盘而不是逻辑大小：进程还开着这个文件时，: > 截断后它继续按原偏移写，
    # 逻辑大小立刻回到截断前（中间是空洞），只认 stat 会每个循环都报「超 100MB」清一次。
    sz=$(du -k "$f" 2>/dev/null | cut -f1)
    if [ "${sz:-0}" -gt $((MAX_LOG / 1024)) ]; then
      : > "$f"
      log "日志实占超 100MB 已清空：$(basename "$f")"
    fi
  done
}

# ---- 网络兜底 ----
# macOS 会把同一账户下 iPhone 的热点当作已知网络自动加入，而它往往排在首选列表
# 最前面：手机热点一在范围内，Mac 就被拽到 172.20.10.x。这时 iPhone 上配的代理
# （192.168.1.x:8082）整个不可达，表现就是 App「没有网络」。这一步只在
# mirror.env 配了 MIRROR_WIFI_SSID 时启用：发现 en0 落在热点网段就切回测试 Wi-Fi。
# 需要一直用热点时把 mirror.env 里那行注释掉即可。
WIFI_SSID=${MIRROR_WIFI_SSID:-}
_net_last=0
net_guard() {
  [ -n "$WIFI_SSID" ] || return 0
  local now ip
  now=$(date +%s)
  [ $((now - _net_last)) -ge 60 ] || return 0
  _net_last=$now
  ip=$(ipconfig getifaddr en0 2>/dev/null)
  case "$ip" in
    172.20.10.*) ;;                    # iPhone 个人热点的固定网段
    *) return 0 ;;
  esac
  log "Mac 被 iPhone 热点抢连（en0=$ip），切回 $WIFI_SSID"
  /usr/sbin/networksetup -setairportnetwork en0 "$WIFI_SSID" >/dev/null 2>&1
  sleep 5
  ip=$(ipconfig getifaddr en0 2>/dev/null)
  log "切换后 en0=${ip:-（未拿到地址）}"
}

# ---- 主循环 ----
log "watchdog 启动（间隔 ${INTERVAL}s，pid=$$）"
fails=0
while :; do
  ensure_caffeinate
  net_guard

  if ! gateway_ok; then
    log "投屏服务不可达"
    repair --both
    fails=$((fails + 1))
  else
    bad=0
    if ! side_alive 4723 sid.txt; then
      if tunnel_up; then
        log "iOS 会话失联"
        repair --ios
      else
        log "iOS 隧道已断——需人工：restart-mirror --ios（要 sudo 密码）"
      fi
      bad=1
    fi
    if ! side_alive 4724 sid_and.txt; then
      log "Android 会话失联"
      repair --android
      bad=1
    fi
    if [ "$bad" = 1 ]; then fails=$((fails + 1)); else fails=0; fi
  fi

  trim_logs

  wait=$INTERVAL
  if [ "$fails" -gt 0 ]; then
    [ "$fails" -gt 5 ] && fails=5
    wait=$((INTERVAL * (fails + 1)))
  fi
  sleep "$wait"
done