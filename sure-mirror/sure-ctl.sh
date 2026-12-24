#!/usr/bin/env bash
# 可被测试脚本 source：只有直接执行时才会运行 main（见文件末尾）。

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
COMPOSE_FILE="${SCRIPT_DIR}/compose.yml"
COMPOSE_LAN_FILE="${SCRIPT_DIR}/compose.lan.yml"
ENV_FILE="${HOME}/.config/sure-ledger.env"
SYNC_PY="${SCRIPT_DIR}/sync_feishu_to_sure.py"
CONFIG_PY="${SCRIPT_DIR}/config.py"

ensure_env() {
  python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import sync_feishu_to_sure as s; s.ensure_sure_env()' "${SCRIPT_DIR}"
}

# cfg_get KEY [env_file]：env 文件中 KEY 的值，与同步器共用 config.py 的唯一解析器（末行生效，去掉包裹引号与行尾 " # 注释"）。
# 未设置或文件不存在时输出空并返回 0；文件读不了时报错返回非零，不当作未设置。
cfg_get() {
  python3 "${CONFIG_PY}" get "$1" --env-file "${2:-${ENV_FILE}}"
}

# 读取 env 文件中的 SURE_LAN_BIND（解析同 cfg_get）。
read_lan_bind() {
  cfg_get SURE_LAN_BIND "$1"
}

# 白名单：只接受 10.0.0.0/8、172.16.0.0/12、192.168.0.0/16 内的点分十进制 IPv4（每段 0-255，无前导零/符号）。
is_private_ipv4() {
  local oct='(0|[1-9][0-9]{0,2})' re a b n
  re="^${oct}\.${oct}\.${oct}\.${oct}$"
  [[ "$1" =~ ${re} ]] || return 1
  for n in 1 2 3 4; do
    (( BASH_REMATCH[n] <= 255 )) || return 1
  done
  a="${BASH_REMATCH[1]}"
  b="${BASH_REMATCH[2]}"
  (( a == 10 )) && return 0
  (( a == 172 && b >= 16 && b <= 31 )) && return 0
  (( a == 192 && b == 168 )) && return 0
  return 1
}

# 输出校验后的 SURE_LAN_BIND（未设置/空则输出空）；不在白名单内则报错并返回非零。
resolve_lan_bind() {
  local env_file="$1" value
  value="$(read_lan_bind "${env_file}")" || return 1
  [[ -z "${value}" ]] && return 0
  if ! is_private_ipv4 "${value}"; then
    echo "拒绝 SURE_LAN_BIND=${value}：只允许 10.0.0.0/8、172.16.0.0/12、192.168.0.0/16 内的具体局域网网卡 IPv4（不要填 0.0.0.0、::、127.x、localhost、公网 IP 或主机名）；不需要局域网直连请留空。" >&2
    return 1
  fi
  printf '%s\n' "${value}"
}

# compose.lan.yml（局域网端口）只在 SURE_LAN_BIND 通过白名单校验后叠加；
# 校验后的值通过 shell 环境显式传给 compose（优先于 --env-file），两者不会不一致。
compose() {
  local lan_bind files=(-f "${COMPOSE_FILE}")
  lan_bind="$(resolve_lan_bind "${ENV_FILE}")" || return 1
  if [[ -n "${lan_bind}" ]]; then
    files+=(-f "${COMPOSE_LAN_FILE}")
  fi
  SURE_LAN_BIND="${lan_bind}" docker compose "${files[@]}" --env-file "${ENV_FILE}" "$@"
}

wait_docker_ready() {
  for _ in $(seq 1 30); do
    if docker info >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  echo "Docker 服务未就绪，请检查 docker.service 状态" >&2
  return 1
}

wait_web_ready() {
  local port
  port="$(cfg_get SURE_PORT)" || return 1
  port="${port:-3000}"
  echo "等待 Sure Web 服务就绪 (http://127.0.0.1:${port}/up)..."
  for _ in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:${port}/up" >/dev/null 2>&1; then
      echo "Sure Web 已就绪。"
      return 0
    fi
    sleep 2
  done
  echo "Sure Web 启动超时，请检查日志：docker compose -f ${COMPOSE_FILE} --env-file ${ENV_FILE} logs web" >&2
  return 1
}

# sync 前检查 compose 中 service=web 的全部容器（含已停止的）：
#   0 可以同步：有 running 的，且健康检查为 healthy、未配置或仍在 starting（starting 交给 wait_web_ready 等待）；
#   1 明确已停止：没有 web 容器，或全部是 exited（sure-ctl down 之后），调用方跳过并以 0 退出；
#   2 异常：created（已创建但从未启动）、restarting（崩溃循环）、dead、paused、removing、running 但 unhealthy、
#     无法识别的状态，或 compose 查询失败。
#     stdout 输出单行 JSON 写明容器与状态（只保留 [a-z_-]），调用方以 1 退出，timer 显示 failed。
check_web() {
  local out svc state health running=0 abnormal=0
  if ! out="$(compose ps --all --format '{{.Service}} {{.State}} {{.Health}}')"; then
    echo '{"ok":false,"error":"sure_state_unknown","container":"web"}'
    return 2
  fi
  while read -r svc state health; do
    [[ "${svc}" == web ]] || continue
    case "${state}:${health}" in
      running:|running:healthy|running:starting) running=1 ;;
      exited:*) ;;
      *) abnormal=1; break ;;
    esac
  done <<<"${out}"
  if [[ ${abnormal} -eq 1 ]]; then
    printf '{"ok":false,"error":"sure_unhealthy","container":"web","state":"%s","health":"%s"}\n' \
      "${state//[!a-z_-]/}" "${health//[!a-z_-]/}"
    return 2
  fi
  if [[ ${running} -eq 1 ]]; then
    return 0
  fi
  return 1
}

main() {
  local cmd email port web
  cmd="${1:-status}"
  shift || true

  case "${cmd}" in
    up)
      wait_docker_ready
      ensure_env
      compose up -d
      wait_web_ready
      python3 "${SYNC_PY}" "$@"
      ;;
    sync)
      wait_docker_ready
      ensure_env
      web=0
      check_web || web=$?
      case ${web} in
        0) ;;
        1)
          # 明确停止（sure-ctl down 之后）：定时器不拉起容器，也不空等
          echo '{"ok":true,"skipped":"sure_stopped"}'
          return 0
          ;;
        *) return 1 ;;  # 状态异常或查询失败：check_web 已在 stdout 写明原因
      esac
      wait_web_ready
      python3 "${SYNC_PY}" "$@"
      ;;
    down|stop)
      ensure_env
      compose stop
      echo "Sure 容器已暂停（数据保留在 Docker 卷中，随时用 'sure-ctl up' 恢复）。"
      ;;
    status)
      ensure_env
      compose ps
      ;;
    login-info)
      ensure_env
      email="$(cfg_get SURE_ADMIN_EMAIL)"
      port="$(cfg_get SURE_PORT)"
      echo "登录邮箱: ${email}"
      echo "密码存放文件 (0600 私密文件，请在终端本机查看): ${ENV_FILE} 中的 SURE_ADMIN_PASSWORD"
      echo "本机访问: http://127.0.0.1:${port}"
      ;;
    *)
      echo "用法: $0 {up|sync|status|down|login-info}"
      exit 1
      ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  main "$@"
fi
