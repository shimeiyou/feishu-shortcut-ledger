#!/usr/bin/env bash
# sure-ctl sync 尊重 sure-ctl down 的离线测试：web 容器未运行时立即跳过并以 0 退出。docker/curl/sleep 全部打桩，不读取真实 ~/.config。
# 用法：bash sure-mirror/tests/test_sure_ctl_sync.sh（失败时退出码非零）
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CTL="${HERE}/../sure-ctl.sh"
# shellcheck source=../sure-ctl.sh
source "${CTL}"

TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT
ENV_FILE="${TMP}/test.env"  # 覆盖 sure-ctl 的真实 env 路径
export HOME="${TMP}/home"
mkdir -p "${HOME}"
printf 'SURE_PORT=3999\n' > "${ENV_FILE}"
CALLS="${TMP}/calls"
SYNC_PY="${TMP}/fake_sync.py"  # 覆盖真实同步器：只记录调用
cat > "${SYNC_PY}" <<EOF
import sys
with open("${CALLS}", "a") as f:
    f.write("SYNC " + " ".join(sys.argv[1:]) + "\n")
EOF

pass=0
fail=0
ok() { pass=$((pass + 1)); echo "PASS  $1"; }
bad() { fail=$((fail + 1)); echo "FAIL  $1${2:+ ($2)}"; }

PS_OUT=""
PS_FAIL=""
ensure_env() { :; }
docker() {
  [[ "$1" == info ]] && return 0
  echo "DOCKER $*" >> "${CALLS}"
  if [[ "$*" == *" ps --all --format "* ]]; then
    [[ -z "${PS_FAIL}" ]] || return 1
    [[ -z "${PS_OUT}" ]] || printf '%s\n' "${PS_OUT}"
  fi
  return 0
}
curl() { echo "CURL $*" >> "${CALLS}"; return 0; }
sleep() { echo "SLEEP $*" >> "${CALLS}"; }

# run_ctl <args>...：与直接执行一样在 set -euo pipefail 下跑 main
run_ctl() {
  : > "${CALLS}"
  OUT="$(set -euo pipefail; main "$@" 2>"${TMP}/err")"; RC=$?
  ERR="$(cat "${TMP}/err")"
  CALLED="$(cat "${CALLS}")"
}

# expect_skip <name> <ps 输出>：web 未运行 → 输出跳过 JSON、退出 0、不等待、不同步
expect_skip() {
  PS_OUT="$2"
  run_ctl sync --prune
  if [[ ${RC} -eq 0 && "${OUT}" == '{"ok":true,"skipped":"sure_stopped"}' && "${CALLED}" != *SYNC* && "${CALLED}" != *CURL* && "${CALLED}" != *SLEEP* ]]; then
    ok "skip: $1"
  else
    bad "skip: $1" "rc=${RC} out='${OUT}' calls='${CALLED//$'\n'/ | }'"
  fi
}

expect_skip "no containers at all (never started or removed)" ""
expect_skip "no web container" $'db running healthy\nredis running healthy'
expect_skip "everything exited after sure-ctl down" $'web exited \nworker exited \ndb exited \nredis exited '
expect_skip "only a service whose name contains web" $'web-old running \ndb running healthy'

# expect_bad <name> <ps 输出> <state> <health>：web 异常 → 退出 1，stdout 单行 JSON 写明容器与状态，不等待、不同步
expect_bad() {
  local want="{\"ok\":false,\"error\":\"sure_unhealthy\",\"container\":\"web\",\"state\":\"$3\",\"health\":\"$4\"}"
  PS_OUT="$2"
  run_ctl sync --prune
  if [[ ${RC} -eq 1 && "${OUT}" == "${want}" && "${CALLED}" != *SYNC* && "${CALLED}" != *CURL* && "${CALLED}" != *SLEEP* ]] \
    && python3 -c 'import json, sys; json.loads(sys.argv[1])' "${OUT}"; then
    ok "bad: $1"
  else
    bad "bad: $1" "rc=${RC} out='${OUT}' calls='${CALLED//$'\n'/ | }'"
  fi
}

expect_bad "created but never started" $'web created \ndb running healthy' created ""
expect_bad "exited beside created" $'web exited \nweb created ' created ""
expect_bad "crash loop (restarting)" $'web restarting \ndb running healthy' restarting ""
expect_bad "healthcheck failing" $'web running unhealthy' running unhealthy
expect_bad "dead" $'web dead ' dead ""
expect_bad "paused" $'web paused ' paused ""
expect_bad "being removed" $'web removing ' removing ""
expect_bad "unrecognised state" $'web zombie ' zombie ""
expect_bad "one replica crash-looping beside a running one" $'web running healthy\nweb restarting ' restarting ""
expect_bad "odd characters never reach the JSON" $'web "re\\start{ing} ' restarting ""

# expect_sync <name> <ps 输出>：web 在运行（健康检查通过、未配置或仍在 starting）→ 等 /up 后同步
expect_sync() {
  PS_OUT="$2"
  run_ctl sync --prune
  if [[ ${RC} -eq 0 && "${CALLED}" == *"SYNC --prune"* && "${CALLED}" == *"127.0.0.1:3999/up"* && "${OUT}" != *sure_stopped* && "${OUT}" != *sure_unhealthy* ]]; then
    ok "sync: $1"
  else
    bad "sync: $1" "rc=${RC} out='${OUT}' calls='${CALLED//$'\n'/ | }'"
  fi
}

expect_sync "running and healthy" $'db running healthy\nweb running healthy\nredis running healthy'
expect_sync "running without a healthcheck" $'web running '
expect_sync "healthcheck still starting" $'web running starting'
expect_sync "an old exited replica beside a running one" $'web exited \nweb running healthy'
[[ "${CALLED}" == *"--env-file ${ENV_FILE} ps --all --format {{.Service}} {{.State}} {{.Health}}"* ]] \
  && ok "queries every web container's state through compose" || bad "queries every web container's state through compose" "${CALLED//$'\n'/ | }"

PS_FAIL=1
run_ctl sync --prune
[[ ${RC} -eq 1 && "${OUT}" == '{"ok":false,"error":"sure_state_unknown","container":"web"}' && "${CALLED}" != *SYNC* ]] \
  && ok "compose error is a failure with a JSON reason, not a skip" || bad "compose error is a failure with a JSON reason, not a skip" "rc=${RC} out='${OUT}'"
PS_FAIL=""

PS_OUT=""
run_ctl up --prune
[[ ${RC} -eq 0 && "${CALLED}" == *" up -d"* && "${CALLED}" == *"SYNC --prune"* ]] \
  && ok "up still starts the containers and syncs" || bad "up still starts the containers and syncs" "rc=${RC}"

# sync 与 up 交给同步器的参数完全相同：带保护的 prune（每轮上限、--force-prune 放行）两条路径一致
PS_OUT=$'web running healthy'
run_ctl sync --prune --force-prune
SYNC_ARGS="$(grep '^SYNC' <<<"${CALLED}" || true)"
PS_OUT=""
run_ctl up --prune --force-prune
UP_ARGS="$(grep '^SYNC' <<<"${CALLED}" || true)"
[[ "${SYNC_ARGS}" == "SYNC --prune --force-prune" && "${SYNC_ARGS}" == "${UP_ARGS}" ]] \
  && ok "sync passes the same guarded prune flags as up" || bad "sync passes the same guarded prune flags as up" "sync='${SYNC_ARGS}' up='${UP_ARGS}'"

UNIT="${HERE}/../systemd/sure-ledger-sync.service"
grep -qx 'ExecStart=%h/.local/bin/sure-ctl sync --prune' "${UNIT}" && ! grep -q 'sure-ctl up' "${UNIT}" \
  && ok "timer service runs sync, not up" || bad "timer service runs sync, not up"

bash -n "${CTL}" && ok "bash -n sure-ctl.sh" || bad "bash -n sure-ctl.sh"

echo "passed=${pass} failed=${fail}"
[[ ${fail} -eq 0 ]]
