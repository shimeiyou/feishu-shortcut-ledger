#!/usr/bin/env bash
# sure-ctl.sh 与同步器读 env 文件的一致性离线测试：两边都走 config.py。不调用真实 docker/curl，不读取真实 ~/.config。
# 用法：bash sure-mirror/tests/test_sure_ctl_config.sh（失败时退出码非零）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CTL="${HERE}/../sure-ctl.sh"
# shellcheck source=../sure-ctl.sh
source "${CTL}"

TMP="$(mktemp -d)"
trap 'chmod -R u+rwX "${TMP}" 2>/dev/null; rm -rf "${TMP}"' EXIT
ENV_FILE="${TMP}/test.env"  # 覆盖 sure-ctl 的真实 env 路径
export HOME="${TMP}/home"   # config.py 的默认路径也落在临时目录
mkdir -p "${HOME}"

pass=0
fail=0
ok() { pass=$((pass + 1)); echo "PASS  $1"; }
bad() { fail=$((fail + 1)); echo "FAIL  $1${2:+ ($2)}"; }

quoted_dir="${TMP}/mirror's directory"
if ln -s "${SCRIPT_DIR}" "${quoted_dir}" && SCRIPT_DIR="${quoted_dir}" ensure_env && [[ -s "${HOME}/.config/sure-ledger.env" ]]; then
  ok "ensure_env accepts a single quote in SCRIPT_DIR"
else
  bad "ensure_env accepts a single quote in SCRIPT_DIR"
fi

# sync_value <key>：同步器 ensure_sure_env 读到的值（它会补默认值并回写 env 文件）
sync_value() {
  python3 - "${SCRIPT_DIR}" "${ENV_FILE}" "$1" <<'EOF'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import config
config.SURE_ENV_FILE = Path(sys.argv[2])
sys.stdout.write(config.ensure_sure_env().get(sys.argv[3], ""))
EOF
}

# expect_same <key> <expected> <env 内容>：sure-ctl 读到的值 = 同步器读到的值 = 同步器回写后 sure-ctl 再读到的值
expect_same() {
  local key="$1" want="$2" before rc synced after
  printf '%s\n' "$3" > "${ENV_FILE}"
  before="$(cfg_get "${key}")"; rc=$?
  synced="$(sync_value "${key}")"
  after="$(cfg_get "${key}")"
  if [[ ${rc} -eq 0 && "${before}" == "${want}" && "${synced}" == "${want}" && "${after}" == "${want}" ]]; then
    ok "same: ${3//$'\n'/ | }"
  else
    bad "same: ${3//$'\n'/ | }" "before='${before}' sync='${synced}' after='${after}' want='${want}'"
  fi
}

# --- 一致性：grep|cut|tr 曾把行尾注释和多行结果带进端口与邮箱 ---
expect_same SURE_PORT 3000 'SURE_PORT=3000   # web'
expect_same SURE_PORT 3456 'SURE_PORT="3456"'
expect_same SURE_PORT 3456 "SURE_PORT='3456' # lan"
expect_same SURE_PORT 3456 $'SURE_PORT=3000\nSURE_PORT=3456'
expect_same SURE_PORT 3456 $'  SURE_PORT=3456\n# SURE_PORT=9999'
expect_same SURE_ADMIN_EMAIL 'me@x.local' 'SURE_ADMIN_EMAIL=me@x.local'
expect_same SURE_ADMIN_EMAIL 'me@x.local' 'SURE_ADMIN_EMAIL="me@x.local" # note'
expect_same SURE_LAN_BIND 192.168.1.100 'SURE_LAN_BIND=192.168.1.100 # home'
expect_same SURE_LAN_BIND '' 'SURE_LAN_BIND= # off'
expect_same SURE_LAN_BIND '' 'SURE_LAN_BIND=# off'
expect_same SURE_LAN_BIND '' 'SURE_PORT=3000'
expect_same SURE_TEST 'pa#ss' 'SURE_TEST=pa#ss'
expect_same SURE_TEST 'pa # ss' 'SURE_TEST="pa # ss"'
expect_same SURE_TEST 'a b' 'SURE_TEST=  a b  '

# --- 退出码 ---
rm -f "${ENV_FILE}"
out="$(cfg_get SURE_PORT)"; rc=$?
if [[ ${rc} -eq 0 && -z "${out}" ]]; then ok "missing env file: empty, exit 0"; else bad "missing env file: empty, exit 0" "rc=${rc}"; fi
printf 'SURE_PORT=3000\n' > "${ENV_FILE}"
out="$(cfg_get SURE_LAN_BIND)"; rc=$?
if [[ ${rc} -eq 0 && -z "${out}" ]]; then ok "unset key: empty, exit 0"; else bad "unset key: empty, exit 0" "rc=${rc}"; fi
out="$(cfg_get 'BAD-KEY' 2>/dev/null)"; rc=$?
if [[ ${rc} -ne 0 && -z "${out}" ]]; then ok "invalid key name rejected"; else bad "invalid key name rejected" "rc=${rc}"; fi

# --- wait_web_ready / login-info 用 cfg_get 的值（curl、sleep、ensure_env 打桩） ---
curl() { printf '%s\n' "$*" >> "${TMP}/curl.log"; return 0; }
sleep() { :; }
ensure_env() { :; }
printf 'SURE_PORT="3456" # web\n' > "${ENV_FILE}"; : > "${TMP}/curl.log"
wait_web_ready >/dev/null 2>&1; rc=$?
if [[ ${rc} -eq 0 && "$(cat "${TMP}/curl.log")" == *"http://127.0.0.1:3456/up"* ]]; then ok "wait_web_ready: port from cfg_get"; else bad "wait_web_ready: port from cfg_get" "rc=${rc} $(cat "${TMP}/curl.log")"; fi
printf 'SURE_ADMIN_EMAIL=a@b\n' > "${ENV_FILE}"; : > "${TMP}/curl.log"
wait_web_ready >/dev/null 2>&1; rc=$?
if [[ ${rc} -eq 0 && "$(cat "${TMP}/curl.log")" == *"http://127.0.0.1:3000/up"* ]]; then ok "wait_web_ready: unset port defaults to 3000"; else bad "wait_web_ready: unset port defaults to 3000" "rc=${rc}"; fi
printf 'SURE_ADMIN_EMAIL="me@x.local" # note\nSURE_PORT=3456 # web\n' > "${ENV_FILE}"
out="$(main login-info)"; rc=$?
if [[ ${rc} -eq 0 && "${out}" == *"登录邮箱: me@x.local"$'\n'* && "${out}" == *"http://127.0.0.1:3456" ]]; then ok "login-info: email and port from cfg_get"; else bad "login-info: email and port from cfg_get" "rc=${rc}"; fi

# --- 读不了的 env 文件是错误，不当作未设置（root 无视权限，跳过） ---
if [[ "$(id -u)" -ne 0 ]]; then
  printf 'SURE_PORT=3456\nSURE_LAN_BIND=192.168.1.100\n' > "${ENV_FILE}"; chmod 000 "${ENV_FILE}"; : > "${TMP}/curl.log"
  out="$(cfg_get SURE_PORT 2>/dev/null)"; rc=$?
  if [[ ${rc} -ne 0 && -z "${out}" ]]; then ok "unreadable env file: cfg_get fails"; else bad "unreadable env file: cfg_get fails" "rc=${rc}"; fi
  if resolve_lan_bind "${ENV_FILE}" >/dev/null 2>&1; then bad "unreadable env file: resolve_lan_bind fails"; else ok "unreadable env file: resolve_lan_bind fails"; fi
  wait_web_ready >/dev/null 2>&1; rc=$?
  if [[ ${rc} -ne 0 && ! -s "${TMP}/curl.log" ]]; then ok "unreadable env file: wait_web_ready fails without curl"; else bad "unreadable env file: wait_web_ready fails without curl" "rc=${rc}"; fi
  chmod 600 "${ENV_FILE}"
fi

if bash -n "${CTL}"; then ok "bash -n sure-ctl.sh"; else bad "bash -n sure-ctl.sh"; fi

echo "----"
echo "passed=${pass} failed=${fail}"
[[ ${fail} -eq 0 ]]
