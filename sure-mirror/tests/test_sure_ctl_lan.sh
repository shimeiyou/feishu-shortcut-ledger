#!/usr/bin/env bash
# sure-ctl.sh 的 SURE_LAN_BIND 解析/白名单离线测试：纯 bash，不调用真实 docker，不读取 ~/.config/sure-ledger.env。
# 用法：bash sure-mirror/tests/test_sure_ctl_lan.sh（失败时退出码非零）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CTL="${HERE}/../sure-ctl.sh"
# shellcheck source=../sure-ctl.sh
source "${CTL}"

TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT
ENV_FILE="${TMP}/test.env"  # 覆盖 sure-ctl 的真实 env 路径

pass=0
fail=0
ok() { pass=$((pass + 1)); echo "PASS  $1"; }
bad() { fail=$((fail + 1)); echo "FAIL  $1${2:+ ($2)}"; }

# write_env <line>...：写入 dummy env（总带一行无关键值）
write_env() {
  printf 'SURE_PORT=3000\n' > "${ENV_FILE}"
  local l
  for l in "$@"; do printf '%s\n' "${l}" >> "${ENV_FILE}"; done
}

# expect_value <name> <expected> <line>...
expect_value() {
  local name="$1" expected="$2" out rc
  shift 2
  write_env "$@"
  out="$(resolve_lan_bind "${ENV_FILE}" 2>/dev/null)"; rc=$?
  if [[ ${rc} -eq 0 && "${out}" == "${expected}" ]]; then ok "${name}"; else bad "${name}" "rc=${rc} out='${out}' want='${expected}'"; fi
}

# expect_reject <value>：SURE_LAN_BIND=<value> 必须报错且 compose 不调用 docker
expect_reject() {
  local v="$1" out err rc
  write_env "SURE_LAN_BIND=${v}"
  out="$(resolve_lan_bind "${ENV_FILE}" 2>"${TMP}/err")"; rc=$?
  err="$(cat "${TMP}/err")"
  if [[ ${rc} -ne 0 && -z "${out}" && "${err}" == *"拒绝 SURE_LAN_BIND"* ]]; then ok "reject ${v}"; else bad "reject ${v}" "rc=${rc} out='${out}'"; fi
  out="$(compose ps 2>/dev/null)"; rc=$?
  if [[ ${rc} -ne 0 && "${out}" != *"DOCKER_CALLED"* ]]; then ok "reject ${v}: docker compose not run"; else bad "reject ${v}: docker compose not run" "rc=${rc} out='${out}'"; fi
}

# docker 桩：记录调用而不真正执行
docker() { printf 'DOCKER_CALLED SURE_LAN_BIND=%s args=%s\n' "${SURE_LAN_BIND-<unset>}" "$*"; }

# --- 接受 / 空值 ---
rm -f "${ENV_FILE}"
out="$(resolve_lan_bind "${ENV_FILE}" 2>/dev/null)"; rc=$?
[[ ${rc} -eq 0 && -z "${out}" ]] && ok "missing env file" || bad "missing env file" "rc=${rc} out='${out}'"
expect_value "unset" ""
expect_value "SURE_LAN_BIND=" "" "SURE_LAN_BIND="
expect_value "SURE_LAN_BIND=''" "" "SURE_LAN_BIND=''"
expect_value 'SURE_LAN_BIND=""' "" 'SURE_LAN_BIND=""'
expect_value "empty with comment" "" "SURE_LAN_BIND= # off"
expect_value "192.168.1.100" "192.168.1.100" "SURE_LAN_BIND=192.168.1.100"
expect_value '"192.168.1.100"' "192.168.1.100" 'SURE_LAN_BIND="192.168.1.100"'
expect_value "'10.0.0.5'" "10.0.0.5" "SURE_LAN_BIND='10.0.0.5'"
expect_value "172.16.0.1" "172.16.0.1" "SURE_LAN_BIND=172.16.0.1"
expect_value "172.31.255.254" "172.31.255.254" "SURE_LAN_BIND=172.31.255.254"
expect_value "trailing comment" "192.168.1.100" "SURE_LAN_BIND=192.168.1.100 # 家里网卡"
expect_value "quoted + trailing comment" "192.168.1.100" 'SURE_LAN_BIND="192.168.1.100"   # lan'
expect_value "surrounding whitespace" "192.168.1.100" "SURE_LAN_BIND=  192.168.1.100  "
expect_value "last wins: valid -> empty" "" "SURE_LAN_BIND=192.168.1.100" "SURE_LAN_BIND="
expect_value "last wins: empty -> valid" "192.168.1.100" "SURE_LAN_BIND=" "SURE_LAN_BIND=192.168.1.100"
expect_value "last wins: valid -> valid" "10.0.0.5" "SURE_LAN_BIND=192.168.1.100" "SURE_LAN_BIND=10.0.0.5"
expect_value "other keys ignored" "" "MY_SURE_LAN_BIND=192.168.1.100" "# SURE_LAN_BIND=192.168.1.100"

# --- 拒绝 ---
for v in 0.0.0.0 0 :: '[::]' '*' 127.0.0.1 localhost 8.8.8.8 172.15.0.1 172.32.0.1 \
         192.168.1.256 192.168.1 192.168.1.1.1 192.168.01.1 +192.168.1.1 -10.0.0.1 \
         10.0.0.1/8 lan.local '"192.168.1.100' "192.168.1.100#x" '192.168.1.100:3000' 'fe80::1' 169.254.1.1 100.64.0.1; do
  expect_reject "${v}"
done
expect_value "last wins: invalid -> empty" "" "SURE_LAN_BIND=0.0.0.0" "SURE_LAN_BIND="
write_env "SURE_LAN_BIND=192.168.1.100" "SURE_LAN_BIND=0.0.0.0"
if resolve_lan_bind "${ENV_FILE}" >/dev/null 2>&1; then bad "last wins: valid -> invalid rejected"; else ok "last wins: valid -> invalid rejected"; fi

# --- compose() 文件叠加与显式传值 ---
write_env "SURE_LAN_BIND='192.168.1.100' # lan"
out="$(compose config 2>&1)"; rc=$?
if [[ ${rc} -eq 0 && "${out}" == *"SURE_LAN_BIND=192.168.1.100 "* && "${out}" == *"compose.lan.yml"* ]]; then ok "compose: valid adds lan file and passes clean value"; else bad "compose: valid adds lan file and passes clean value" "${out}"; fi
write_env "SURE_LAN_BIND=''"
out="$(compose config 2>&1)"; rc=$?
if [[ ${rc} -eq 0 && "${out}" == *"DOCKER_CALLED SURE_LAN_BIND= "* && "${out}" != *"compose.lan.yml"* ]]; then ok "compose: empty skips lan file"; else bad "compose: empty skips lan file" "${out}"; fi

# --- 直接执行仍正常（main guard） ---
unset -f docker
out="$(bash "${CTL}" no-such-cmd 2>&1)"; rc=$?
if [[ ${rc} -eq 1 && "${out}" == *"用法:"* ]]; then ok "executed: usage on unknown command"; else bad "executed: usage on unknown command" "rc=${rc}"; fi
if bash -n "${CTL}"; then ok "bash -n sure-ctl.sh"; else bad "bash -n sure-ctl.sh"; fi

echo "----"
echo "passed=${pass} failed=${fail}"
[[ ${fail} -eq 0 ]]
