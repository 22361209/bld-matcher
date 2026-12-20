#!/usr/bin/env bash
set +x
set -euo pipefail

# Only the verified local cutover may set a permit, and only on recreate.
export BLD_LOCAL_LEDGER_PERMIT=''
unset cutover_source cutover_sha permit
cutover_source="${BLD_LOCAL_COST_SOURCE-}"
cutover_sha="${BLD_LOCAL_COST_SOURCE_SHA256-}"
unset BLD_LOCAL_COST_SOURCE BLD_LOCAL_COST_SOURCE_SHA256

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
CONTAINER_NAME="bld-matcher-local"
ACTION="${1:-status}"
MANAGED_CONTAINER_EXISTS=false
MANAGED_CONTAINER_RUNNING=false

die() {
  printf '%s\n' "$*" >&2
  exit 1
}

usage() {
  printf '%s\n' \
    '用法：bash tools/docker_local.sh {start|stop|status|logs|quick-update|update}' \
    'quick-update：验证后让正在运行的 5055 加载代码快照，需先用完整更新启用。' \
    'start：启动已经部署的本机容器；不构建镜像。' \
    'update：完整检查、构建、停止本机服务、核验备份门槛、按需备份迁移并启动新版。' \
    'Docker Desktop 中也可直接启动、停止或重启 bld-matcher-local。'
}

case "$ACTION" in
  start|stop|status|logs|quick-update|update) ;;
  help|-h|--help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac
[[ "$#" -le 1 ]] || die '每次只接受一个操作。'

# CLI context takes precedence over ambient DOCKER_HOST/DOCKER_CONTEXT settings.
# Reject a changed desktop-linux context before any daemon operation.
docker_local() {
  docker --context desktop-linux "$@"
}

local_env_digest() {
  shasum -a 256 < "$PROJECT_DIR/.env" | cut -d ' ' -f 1
}

pinned=''
compose_local() {
  if [[ -n "$pinned" ]]; then
    docker_local compose --project-name bld-local --project-directory "$PROJECT_DIR" \
      -f "$PROJECT_DIR/compose.local.yml" -f "$pinned" "$@"
    return
  fi
  docker_local compose --project-name bld-local \
    --project-directory "$PROJECT_DIR" -f "$PROJECT_DIR/compose.local.yml" "$@"
}

cutover_host() {
  BLD_LOCAL_COST_SOURCE="$cutover_source" BLD_LOCAL_COST_SOURCE_SHA256="$cutover_sha" \
    uv run python -m tools.local_cost_cutover "$@"
}

command -v docker >/dev/null || die '未找到 Docker，请先安装并打开 Docker Desktop。'
endpoint="$(docker_local context inspect desktop-linux --format '{{.Endpoints.docker.Host}}')"
case "$endpoint" in
  unix://*) ;;
  *) die 'desktop-linux 没有指向本机 Unix socket，拒绝操作。请检查 Docker Desktop context。' ;;
esac
[[ "$(docker_local info --format '{{.OSType}}')" == linux ]] || \
  die '本机 Linux Docker 引擎不可用，请先打开 Docker Desktop。'

cd "$PROJECT_DIR"
if [[ "$ACTION" == update || "$ACTION" == quick-update || "$ACTION" == start || "$ACTION" == stop ]]; then
  mkdir -p logs
  mkdir logs/local-release.lock || die '已有本机发布或遗留锁，请核对发布状态。'
  trap 'rmdir logs/local-release.lock' EXIT
  release_temp="$(mktemp -d)"
  trap 'rm -rf "$release_temp"; rmdir logs/local-release.lock' EXIT
fi

if metadata="$(docker_local inspect --type container \
  --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}|{{index .Config.Labels "com.docker.compose.project"}}|{{.State.Running}}' \
  "$CONTAINER_NAME" 2>/dev/null)"; then
  case "$metadata" in
    "$PROJECT_DIR|bld-local|true")
      MANAGED_CONTAINER_EXISTS=true
      MANAGED_CONTAINER_RUNNING=true
      ;;
    "$PROJECT_DIR|bld-local|false") MANAGED_CONTAINER_EXISTS=true ;;
    *) die "$CONTAINER_NAME 不属于当前工作区，拒绝操作。" ;;
  esac
fi

check_port() {
  command -v lsof >/dev/null || die '未找到 lsof，无法确认 5055 端口归属。'
  if lsof -nP -iTCP:5055 -sTCP:LISTEN >/dev/null 2>&1 && \
    [[ "$MANAGED_CONTAINER_RUNNING" != true ]]; then
    die '5055 端口已被其他服务占用。请先正常停止该服务；本入口不会终止其他进程。'
  fi
}

probe() {
  compose_local exec -T bld-matcher python -m scripts.runtime_probe \
    --base-url http://127.0.0.1:8000 || return 1
  printf '%s\n' '本机服务已就绪：http://127.0.0.1:5055/'
}

prepare_code_only() {
  [[ "$MANAGED_CONTAINER_RUNNING" == true ]] &&
    compose_local exec -T bld-matcher python -m tools.local_release_gate running > "$release_temp/running.log" &&
    uv run python -m tools.local_release_gate prepare "$release_temp" &&
    [[ -s "$release_temp/previous.json" && -s "$release_temp/candidate.json" && -s "$release_temp/check.json" ]]
}

recreate_and_probe() {
  compose_local up -d --no-build --force-recreate --wait --wait-timeout 180 bld-matcher &&
    uv run python -m tools.local_release_gate verify "$pinned" &&
    probe
}

publish_code_only() {
  printf '%s\n' '仅样式或同版重建，数据库与图片无需变更。跳过备份和迁移，按镜像 ID 发布。'
  pinned="$release_temp/candidate.json"
  if ! recreate_and_probe; then
    printf '%s\n' '新版启动或探针失败，正在恢复原镜像，保留当前业务数据。' >&2
    pinned="$release_temp/previous.json"
    recreate_and_probe || die '原镜像恢复或探针失败，请核对容器状态；未恢复或覆盖数据。'
    die '本次发布失败，已恢复原镜像且探针通过。'
  fi
}

case "$ACTION" in
  start)
    [[ "$MANAGED_CONTAINER_EXISTS" == true ]] || \
      die '本机容器尚未部署，请先运行 bash tools/docker_local.sh update。'
    check_port
    compose_local start --wait --wait-timeout 180 bld-matcher
    probe
    ;;
  stop)
    compose_local stop bld-matcher
    ;;
  status)
    compose_local ps -a
    ;;
  logs)
    compose_local logs --tail=100 --follow bld-matcher
    ;;
  quick-update)
    [[ "$MANAGED_CONTAINER_RUNNING" == true ]] || die '请先启动已部署的本机容器。'
    compose_local exec -T bld-matcher test -f /app/.quick-baseline.json || \
      die '此镜像尚未启用快速更新，请先运行 bash tools/docker_local.sh update。'
    command -v uv >/dev/null || die '未找到 uv，无法运行项目检查。'
    # Hashes only: the build label covers additions, removals, and edits to .env.
    deployed_env="$(docker_local inspect --format '{{index .Config.Labels "bld.local.env-sha256"}}' "$CONTAINER_NAME")"
    [[ "$deployed_env" == "$(local_env_digest)" ]] || die '本机 .env 与部署时不同，请使用完整更新。'
    head_before="$(git rev-parse HEAD)"
    uv run python tools/quick_release.py pack --source "$PROJECT_DIR" --output "$release_temp/source.tar"
    if ! compose_local exec -T bld-matcher python /app/tools/quick_runtime.py verification-snapshot > "$release_temp/deployed.json"; then
      die '当前镜像不支持读取稳定的发布基线。先核对是否有正在运行的发布；如是旧镜像，需要按手册完整更新一次。'
    fi
    active="$(uv run python -c 'import json, sys; print(json.load(open(sys.argv[1]))["version"])' "$release_temp/deployed.json")"
    if ! gate="$(uv run python tools/quick_release.py local-gate --archive "$release_temp/source.tar" --deployed-snapshot "$release_temp/deployed.json")"; then
      gate=full
    fi
    case "$gate" in
      catalog-ui|costing-ui|inquiry-ui)
        printf '发布门槛：%s 定向验收。\n' "$gate"
        uv run python scripts/verify.py "--$gate" --release-snapshot "$release_temp/deployed.json"
        ;;
      none)
        printf '%s\n' '运行内容未变，无需切换本机 5055。'
        probe
        exit 0
        ;;
      rebuild)
        die '候选包含镜像、发布入口或其他受保护改动，须完整更新。'
        ;;
      *)
        printf '%s\n' '发布门槛：全项目回归。'
        uv run python scripts/verify.py --release-snapshot "$release_temp/deployed.json"
        ;;
    esac
    uv run python tools/quick_release.py pack --source "$PROJECT_DIR" --output "$release_temp/after.tar"
    [[ "$(git rev-parse HEAD)" == "$head_before" ]] && cmp -s "$release_temp/source.tar" "$release_temp/after.tar" || \
      die '验证期间代码发生变化，请重新运行快速更新。'
    printf '%s\n' '快速更新不执行迁移或成套备份，沿用原版本切换与失败回退。'
    hash="$(shasum -a 256 < "$release_temp/source.tar")"
    revision="$head_before-${hash:0:12}"
    compose_local exec -T bld-matcher python /app/tools/quick_runtime.py apply "$revision" --expected-current "$active" < "$release_temp/source.tar"
    ;;
  update)
    check_port
    command -v uv >/dev/null || die '未找到 uv，无法执行项目完整检查和运行数据备份。'
    baseline=''
    if [[ -n "$cutover_source" || -n "$cutover_sha" ]]; then
      [[ -n "$cutover_source" && -n "$cutover_sha" && "$MANAGED_CONTAINER_RUNNING" == true ]] || \
        die '仅本机成本切换需要完整的私有输入、校验值和正在运行的受管容器。'
      target="$(git rev-parse HEAD)"
      baseline="$(cutover_host check "$target")"
      [[ "$baseline" =~ ^[a-f0-9]{64}$ ]] || die '本机成本切换基线校验失败。'
    fi
    printf '%s\n' '执行完整项目检查；通过后构建新镜像。'
    uv run python scripts/verify.py
    BLD_LOCAL_ENV_DIGEST="$(local_env_digest)"
    export BLD_LOCAL_ENV_DIGEST
    retained=false
    if [[ -z "$baseline" && "$MANAGED_CONTAINER_RUNNING" == true ]] &&
       uv run python -m tools.local_release_gate retain "$release_temp"; then
      retained=true
    fi
    compose_local build bld-matcher
    if [[ -n "$baseline" ]]; then
      cutover_host recheck "$target" "$baseline"
    fi
    code_only=false
    if [[ "$retained" == true ]] && prepare_code_only; then
      code_only=true
    fi
    printf '%s\n' '停止本机服务并核对备份条件；备份或迁移失败时保持停止。'
    compose_local stop bld-matcher
    permit=''
    if [[ -n "$baseline" ]]; then
      permit="$(cutover_host backup "$target" "$baseline")"
      [[ "$permit" =~ ^[A-Za-z0-9_-]+={0,2}$ ]] || die '本机成本切换授权无效，保持停机。'
      printf '%s\n' '本机成套备份与隔离还原演练通过，私有回执已保存。'
    else
      if [[ "$code_only" == true ]]; then
        uv run python -m tools.local_release_gate before "$release_temp" || die '停机环境无法确认，保持停止，请核对后重新更新。'
        pinned="$release_temp/check.json"
        if ! compose_local run --rm --no-deps --entrypoint python bld-matcher -m tools.local_release_gate actions; then
          code_only=false
        fi
        uv run python -m tools.local_release_gate after "$release_temp" || die '停机状态变化，拒绝沿用预检结果，请核对后重新更新。'
        if [[ "$code_only" == true ]]; then
          publish_code_only
          exit 0
        fi
      fi
      pinned=''
      printf '%s\n' '不能确认无数据变更或精确回退，创建本次全量备份。'
      uv run python tools/backup_local_runtime.py
    fi
    compose_local run --rm --no-deps --name bld-matcher-local-image-migrate \
      bld-matcher sh -c 'python -m scripts.init_database && python tools/migrate_product_images.py --apply'
    BLD_LOCAL_LEDGER_PERMIT="$permit" compose_local up -d --no-build --force-recreate --wait --wait-timeout 180 bld-matcher
    unset permit
    probe
    ;;
esac
