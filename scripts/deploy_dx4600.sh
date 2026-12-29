#!/usr/bin/env bash
set -euo pipefail

# Hakimi Surf direct LAN / Tailscale P2P deployment CLI for DX4600.
#
# Replaces the legacy KR build + 1.4 GB image relay flow:
#   1. Auto-selects the fastest direct SSH path:
#        DX4600 (home LAN) -> dx4600-tailscale (Tailscale P2P) -> DX4600-remote (KR fallback)
#   2. Streams a clean, deterministic submodule tarball (~5 MiB full / ~316 KiB admin)
#      produced by scripts/archive_release.sh directly to DX4600.
#   3. Builds natively (linux/amd64) on DX4600 via the isolated `hakimi-builder`
#      buildx container (no dockerd restart, warm BuildKit layer cache).
#   4. Runs native verification on DX4600 (scripts/smoke_container.py for engine,
#      hardened `nginx -t` for admin), tags :rollback, performs rolling hot-update,
#      verifies /healthz, and auto-rolls back on failure.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="${HAKIMI_REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
cd "$REPO_ROOT"

DX4600_SURF_DIR="${HAKIMI_DX4600_SURF_DIR:-/volume2/docker/hakimi/surf}"
DX4600_SONG_FINDER_DIR="${HAKIMI_DX4600_SONG_FINDER_DIR:-/volume2/docker/hakimi/song-finder}"
BUILDER_NAME="${HAKIMI_DX4600_BUILDER:-hakimi-builder}"
HOST_OVERRIDE="${HAKIMI_DX4600_HOST:-}"
REV_ARG="HEAD"
DRY_RUN=0
SKIP_SMOKE=0
NO_PRUNE=0

SURF_PLUGINS="hakimi-plugin-weather hakimi-plugin-minecraft hakimi-plugin-bilibili hakimi-plugin-web-tools hakimi-plugin-doc-render hakimi-plugin-telegram hakimi-plugin-hands"

if [[ -t 1 ]]; then
    C_BOLD=$'\033[1m'
    C_GREEN=$'\033[32m'
    C_YELLOW=$'\033[33m'
    C_RED=$'\033[31m'
    C_CYAN=$'\033[36m'
    C_RESET=$'\033[0m'
else
    C_BOLD=""
    C_GREEN=""
    C_YELLOW=""
    C_RED=""
    C_CYAN=""
    C_RESET=""
fi

info()  { printf '%s[INFO]%s %s\n' "$C_CYAN" "$C_RESET" "$*"; }
ok()    { printf '%s[OK]%s   %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn()  { printf '%s[WARN]%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
err()   { printf '%s[ERR]%s  %s\n' "$C_RED" "$C_RESET" "$*" >&2; }
step()  { printf '\n%s==> %s%s\n' "$C_BOLD" "$*" "$C_RESET"; }
die()   { err "$*"; exit 1; }

usage() {
    cat <<'EOF'
Hakimi Surf DX4600 直连（LAN / Tailscale P2P）按需部署脚本

用法:
  bash scripts/deploy_dx4600.sh [options] [target ...]
  bash scripts/deploy_dx4600.sh [options] status
  bash scripts/deploy_dx4600.sh [options] rollback <target ...>

目标 (targets，可多选组合；不传默认 auto):
  auto                  按 DX4600 当前运行 revision 与本地 Git 差异自动决定是否更新 engine / admin
  engine                构建、本机 smoke_container.py 验机并热更 hakimi-bot
  admin                 构建、本机 nginx -t 验机并热更 hakimi-admin（引擎不断线）
  all | prod            先热更并验收 engine，再热更 admin
  voice-gateway         构建并热更 hakimi-voice-gateway
  plugins               构建并热更 surf compose 内的全部 7 个远程插件
  plugin:<name>         仅热更单个远程插件（weather, minecraft, bilibili, web_tools,
                        doc_render, telegram, hands, song_finder, all）
  plugins:<a,b,...>     批量热更逗号分隔的多个远程插件
  status                单次 SSH 只读查看 DX4600 容器健康、revision 对齐与 builder 状态
  rollback <target...>  将指定目标回滚至 :rollback 镜像并复核健康状态

选项:
  --host HOST           强制指定 SSH 主机别名（跳过 DX4600 -> dx4600-tailscale -> DX4600-remote 自动探测）
  --rev REV             指定要打包发布的 Git revision（默认: HEAD）
  --builder NAME        指定 DX4600 buildx 构建器名（默认: hakimi-builder）
  --skip-smoke          跳过 engine/admin 验机（仅紧急排障时使用）
  --no-prune            跳过部署后的旧 :rev-* 镜像与 buildx 缓存清理
  --dry-run             只解析主机与执行计划，不对 DX4600 做任何写操作
  -h, --help            显示帮助

示例:
  bash scripts/deploy_dx4600.sh status
  bash scripts/deploy_dx4600.sh auto
  bash scripts/deploy_dx4600.sh engine admin
  bash scripts/deploy_dx4600.sh plugin:minecraft plugin:hands
  bash scripts/deploy_dx4600.sh --host dx4600-tailscale all
  bash scripts/deploy_dx4600.sh rollback engine
EOF
}

validate_host() {
    local host=$1
    if [[ ! "$host" =~ ^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$ ]]; then
        die "Invalid SSH host alias: $host"
    fi
}

validate_safe_name() {
    local val=$1 label=$2
    if [[ ! "$val" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
        die "Invalid $label: $val"
    fi
}

ssh_run() {
    local host=$1 timeout=$2
    shift 2
    ssh \
        -o BatchMode=yes \
        -o StrictHostKeyChecking=yes \
        -o ConnectTimeout="$timeout" \
        -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 \
        "$host" "$@"
}

RESOLVED_HOST=""
resolve_host() {
    if [[ -n "$HOST_OVERRIDE" ]]; then
        validate_host "$HOST_OVERRIDE"
        if [[ $DRY_RUN -eq 1 ]]; then
            RESOLVED_HOST="$HOST_OVERRIDE"
            info "Using overridden host (dry-run): $RESOLVED_HOST"
            return 0
        fi
        if ssh_run "$HOST_OVERRIDE" 8 "true" >/dev/null 2>&1; then
            RESOLVED_HOST="$HOST_OVERRIDE"
            ok "Connected to DX4600 via $RESOLVED_HOST"
            return 0
        fi
        die "Failed to connect via overridden host: $HOST_OVERRIDE"
    fi

    local entry host timeout
    for entry in "DX4600:2" "dx4600-tailscale:5" "DX4600-remote:8"; do
        host=${entry%%:*}
        timeout=${entry##*:}
        if ssh_run "$host" "$timeout" "true" >/dev/null 2>&1; then
            RESOLVED_HOST="$host"
            ok "Selected DX4600 SSH path: $RESOLVED_HOST"
            return 0
        fi
        info "SSH probe skipped/unreachable: $host (timeout=${timeout}s)"
    done
    die "Unable to reach DX4600 via DX4600, dx4600-tailscale, or DX4600-remote"
}

resolve_version() {
    local ver
    ver=$(sed -nE 's/^version[[:space:]]*=[[:space:]]*"([^"]+)"/\1/p' pyproject.toml | head -n 1)
    if [[ -z "$ver" ]]; then
        die "Could not parse project version from pyproject.toml"
    fi
    printf '%s' "$ver"
}

resolve_single_plugin() {
    case "${1:-}" in
        ""|all) echo "$SURF_PLUGINS" ;;
        weather|hakimi-plugin-weather) echo "hakimi-plugin-weather" ;;
        minecraft|mc|hakimi-plugin-minecraft) echo "hakimi-plugin-minecraft" ;;
        bilibili|bilibili_surf|bili|hakimi-plugin-bilibili) echo "hakimi-plugin-bilibili" ;;
        web_tools|web-tools|hakimi-plugin-web-tools) echo "hakimi-plugin-web-tools" ;;
        doc_render|doc-render|hakimi-plugin-doc-render) echo "hakimi-plugin-doc-render" ;;
        telegram|tg|hakimi-plugin-telegram) echo "hakimi-plugin-telegram" ;;
        hands|hermes|hakimi-plugin-hands) echo "hakimi-plugin-hands" ;;
        song_finder|song-finder|hakimi-plugin-song-finder) echo "hakimi-plugin-song-finder" ;;
        *) die "Unknown plugin target: $1" ;;
    esac
}

plugin_image_repo() {
    case "$1" in
        hakimi-plugin-doc-render) echo "hakimi-plugin-doc-render" ;;
        hakimi-plugin-song-finder) echo "hakimi-plugin-song-finder" ;;
        *) echo "hakimi-plugin-common" ;;
    esac
}

plugin_dockerfile() {
    case "$1" in
        hakimi-plugin-doc-render) echo "plugins/doc_render/Dockerfile" ;;
        hakimi-plugin-song-finder) echo "plugins/song_finder/Dockerfile" ;;
        *) echo "plugins/Dockerfile" ;;
    esac
}

plugin_compose_dir() {
    case "$1" in
        hakimi-plugin-song-finder) echo "$DX4600_SONG_FINDER_DIR" ;;
        *) echo "$DX4600_SURF_DIR" ;;
    esac
}

ensure_builder_ready() {
    step "Checking DX4600 buildx builder ($BUILDER_NAME)"
    ssh_run "$RESOLVED_HOST" 10 "
        set -euo pipefail
        if ! docker buildx inspect --builder '$BUILDER_NAME' >/dev/null 2>&1; then
            echo 'ERROR: buildx builder $BUILDER_NAME not found on DX4600.' >&2
            echo 'Run setup first (see 开发手册.md Section 4).' >&2
            exit 1
        fi
        docker buildx inspect --builder '$BUILDER_NAME' --bootstrap >/dev/null
    "
    ok "Builder $BUILDER_NAME is ready"
}

remote_build_image() {
    local context=$1 dockerfile=$2 candidate=$3 rev=$4 ver=$5
    info "Streaming clean archive ($context @ ${rev:0:12}) -> $RESOLVED_HOST ($candidate)"
    if [[ $DRY_RUN -eq 1 ]]; then
        info "[dry-run] archive_release.sh $rev $context | gzip -1 | ssh $RESOLVED_HOST docker buildx build --builder $BUILDER_NAME -f $dockerfile -t $candidate -"
        return 0
    fi
    bash scripts/archive_release.sh "$rev" "$context" | gzip -1 \
        | ssh_run "$RESOLVED_HOST" 15 "
            set -euo pipefail
            MIHOMO_IP=\$(docker inspect openclaw-mihomo-1 --format '{{(index .NetworkSettings.Networks \"openclaw_egress_net\").IPAddress}}' 2>/dev/null || true)
            if [[ -n \"\$MIHOMO_IP\" ]]; then
                export HTTP_PROXY=\"http://\${MIHOMO_IP}:7890\"
                export HTTPS_PROXY=\"http://\${MIHOMO_IP}:7890\"
                export NO_PROXY='localhost,127.0.0.1'
            fi
            gunzip | docker buildx build \
                --builder '$BUILDER_NAME' \
                --platform linux/amd64 \
                --load \
                -f '$dockerfile' \
                --build-arg 'HAKIMI_VERSION=$ver' \
                --label 'org.opencontainers.image.revision=$rev' \
                --label 'org.opencontainers.image.version=$ver' \
                -t '$candidate' -
        "
}

remote_rollout_service() {
    local compose_dir=$1 service=$2 repo=$3 candidate=$4 health_port=${5:-}
    if [[ $DRY_RUN -eq 1 ]]; then
        info "[dry-run] rollout $service ($repo -> $candidate, dir=$compose_dir, port=${health_port:-none})"
        return 0
    fi
    ssh_run "$RESOLVED_HOST" 15 bash -s -- "$compose_dir" "$service" "$repo" "$candidate" "$health_port" <<'REMOTE_EOF'
set -euo pipefail
compose_dir=$1
service=$2
repo=$3
candidate=$4
health_port=${5:-}

cd "$compose_dir"
target_tag=$(awk -v svc="$service" -v repo="$repo" '
    $0 ~ "^  " svc ":" { in_svc=1; next }
    in_svc && /^  [A-Za-z0-9_-]+:/ { in_svc=0 }
    in_svc && $1 == "image:" {
        img=$2
        gsub(/["\047]/, "", img)
        if (index(img, repo ":") == 1) {
            print substr(img, length(repo) + 2)
            exit
        }
    }
' compose.yaml)
if [[ -z "$target_tag" ]]; then
    target_tag="latest"
fi

cid=$(docker compose ps -aq "$service" 2>/dev/null || true)
prev=""
if [[ -n "$cid" ]]; then
    prev=$(docker inspect --format '{{.Image}}' "$cid" 2>/dev/null || true)
fi
if [[ -n "$prev" ]]; then
    docker tag "$prev" "${repo}:rollback"
fi
docker tag "$candidate" "${repo}:${target_tag}"
if [[ "$target_tag" != "latest" ]]; then
    docker tag "$candidate" "${repo}:latest"
fi

ok_rollout=0
if docker compose up -d --no-deps --no-build --wait --wait-timeout 90 "$service"; then
    if [[ -n "$health_port" ]]; then
        if curl --noproxy '*' --max-time 5 -fsS "http://127.0.0.1:${health_port}/healthz" >/dev/null; then
            ok_rollout=1
        fi
    else
        new_cid=$(docker compose ps -aq "$service" 2>/dev/null || true)
        running=$(docker inspect --format '{{.State.Running}}' "$new_cid" 2>/dev/null || echo false)
        health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$new_cid" 2>/dev/null || echo unknown)
        if [[ "$running" == "true" && "$health" != "unhealthy" ]]; then
            ok_rollout=1
        fi
    fi
fi

if [[ $ok_rollout -ne 1 ]]; then
    echo "ERROR: rollout verification failed for $service, attempting rollback..." >&2
    if [[ -n "$prev" ]]; then
        docker tag "$prev" "${repo}:${target_tag}"
        docker compose up -d --no-deps --no-build --wait --wait-timeout 90 "$service" || true
    fi
    exit 1
fi
echo "Deployed $service -> ${repo}:${target_tag} ($candidate)"
REMOTE_EOF
}

deploy_engine() {
    local rev=$1 ver=$2
    local repo="hakimi-surf-hakimi-bot"
    local candidate="${repo}:rev-${rev:0:12}"
    step "Deploying hakimi-bot (${rev:0:12})"
    remote_build_image "." "Dockerfile" "$candidate" "$rev" "$ver"
    if [[ $SKIP_SMOKE -eq 0 ]]; then
        info "Running native smoke_container.py on DX4600 ($candidate)"
        if [[ $DRY_RUN -eq 0 ]]; then
            ssh_run "$RESOLVED_HOST" 15 "timeout 150 python3 - '$candidate'" < scripts/smoke_container.py
        else
            info "[dry-run] timeout 150 python3 - $candidate < scripts/smoke_container.py"
        fi
    else
        warn "Skipping smoke_container.py (--skip-smoke)"
    fi
    remote_rollout_service "$DX4600_SURF_DIR" "hakimi-bot" "$repo" "$candidate" "12141"
    ok "hakimi-bot live and healthy at ${rev:0:12}"
}

deploy_admin() {
    local rev=$1 ver=$2
    local repo="hakimi-surf-hakimi-admin"
    local candidate="${repo}:rev-${rev:0:12}"
    step "Deploying hakimi-admin (${rev:0:12})"
    remote_build_image "admin" "Dockerfile" "$candidate" "$rev" "$ver"
    if [[ $SKIP_SMOKE -eq 0 ]]; then
        info "Running hardened nginx -t on DX4600 ($candidate)"
        if [[ $DRY_RUN -eq 0 ]]; then
            ssh_run "$RESOLVED_HOST" 15 "docker run --rm --network none --read-only --tmpfs /tmp --cap-drop ALL '$candidate' -t"
        else
            info "[dry-run] docker run --rm --network none --read-only --tmpfs /tmp --cap-drop ALL $candidate -t"
        fi
    else
        warn "Skipping nginx -t (--skip-smoke)"
    fi
    remote_rollout_service "$DX4600_SURF_DIR" "hakimi-admin" "$repo" "$candidate" "12143"
    ok "hakimi-admin live and healthy at ${rev:0:12}"
}

deploy_voice_gateway() {
    local rev=$1 ver=$2
    local repo="hakimi-surf-hakimi-voice-gateway"
    local candidate="${repo}:rev-${rev:0:12}"
    step "Deploying hakimi-voice-gateway (${rev:0:12})"
    remote_build_image "." "voice_gateway/Dockerfile" "$candidate" "$rev" "$ver"
    remote_rollout_service "$DX4600_SURF_DIR" "hakimi-voice-gateway" "$repo" "$candidate" "12145"
    ok "hakimi-voice-gateway live and healthy at ${rev:0:12}"
}

deploy_plugins() {
    local rev=$1 ver=$2
    shift 2
    local -a services=()
    local svc existing dup
    for svc in "$@"; do
        dup=0
        for existing in "${services[@]+"${services[@]}"}"; do
            if [[ "$existing" == "$svc" ]]; then
                dup=1
                break
            fi
        done
        if [[ $dup -eq 0 ]]; then
            services+=("$svc")
        fi
    done

    local -a built_repos=()
    local repo df candidate r
    for svc in "${services[@]}"; do
        repo=$(plugin_image_repo "$svc")
        dup=0
        for r in "${built_repos[@]+"${built_repos[@]}"}"; do
            if [[ "$r" == "$repo" ]]; then
                dup=1
                break
            fi
        done
        if [[ $dup -eq 0 ]]; then
            df=$(plugin_dockerfile "$svc")
            candidate="${repo}:rev-${rev:0:12}"
            step "Building plugin image $candidate ($df)"
            remote_build_image "." "$df" "$candidate" "$rev" "$ver"
            built_repos+=("$repo")
        fi
    done

    for svc in "${services[@]}"; do
        repo=$(plugin_image_repo "$svc")
        candidate="${repo}:rev-${rev:0:12}"
        step "Rolling out $svc ($candidate)"
        remote_rollout_service "$(plugin_compose_dir "$svc")" "$svc" "$repo" "$candidate" ""
        ok "$svc live and healthy at ${rev:0:12}"
    done
}

deploy_auto() {
    local rev=$1 ver=$2
    step "Inspecting running DX4600 revisions for auto diff (${rev:0:12})"
    local running_info bot_rev admin_rev plugin_rev
    running_info=$(ssh_run "$RESOLVED_HOST" 10 "
        cd '$DX4600_SURF_DIR'
        for svc in hakimi-bot hakimi-admin hakimi-plugin-minecraft; do
            cid=\$(docker compose ps -aq \"\$svc\" 2>/dev/null || true)
            if [[ -n \"\$cid\" ]]; then
                img=\$(docker inspect --format '{{.Image}}' \"\$cid\" 2>/dev/null || true)
                r=\$(docker image inspect --format '{{index .Config.Labels \"org.opencontainers.image.revision\"}}' \"\$img\" 2>/dev/null || true)
                printf '%s=%s\n' \"\$svc\" \"\$r\"
            else
                printf '%s=\n' \"\$svc\"
            fi
        done
    ")
    bot_rev=$(printf '%s\n' "$running_info" | sed -n 's/^hakimi-bot=//p' | head -n 1)
    admin_rev=$(printf '%s\n' "$running_info" | sed -n 's/^hakimi-admin=//p' | head -n 1)
    plugin_rev=$(printf '%s\n' "$running_info" | sed -n 's/^hakimi-plugin-minecraft=//p' | head -n 1)
    info "Running on DX4600: hakimi-bot=${bot_rev:0:12} hakimi-admin=${admin_rev:0:12} plugins=${plugin_rev:0:12}"

    local need_bot=1 need_admin=1
    if [[ -n "$bot_rev" ]] && git cat-file -e "$bot_rev^{commit}" 2>/dev/null \
        && git diff --quiet "$bot_rev" "$rev" -- src Dockerfile pyproject.toml uv.lock .dockerignore; then
        need_bot=0
        ok "hakimi-bot already current (${bot_rev:0:12})"
    fi
    if [[ -n "$admin_rev" ]] && git cat-file -e "$admin_rev^{commit}" 2>/dev/null \
        && git diff --quiet "$admin_rev" "$rev" -- admin pyproject.toml src/hakimi/__init__.py; then
        need_admin=0
        ok "hakimi-admin already current (${admin_rev:0:12})"
    fi

    if [[ -n "$plugin_rev" ]] && git cat-file -e "$plugin_rev^{commit}" 2>/dev/null \
        && ! git diff --quiet "$plugin_rev" "$rev" -- plugins src/hakimi_plugin_sdk; then
        warn "plugins/ or src/hakimi_plugin_sdk/ changed since ${plugin_rev:0:12}; run 'plugin:<name>' or 'plugins' if needed."
    fi

    if [[ $need_bot -eq 0 && $need_admin -eq 0 ]]; then
        ok "Nothing to deploy in auto mode."
        return 0
    fi
    ensure_builder_ready
    if [[ $need_bot -eq 1 ]]; then
        deploy_engine "$rev" "$ver"
    fi
    if [[ $need_admin -eq 1 ]]; then
        deploy_admin "$rev" "$ver"
    fi
}

cmd_status() {
    local local_rev
    local_rev=$(git rev-parse HEAD)
    step "DX4600 read-only status (host=$RESOLVED_HOST, local HEAD=${local_rev:0:12})"
    ssh_run "$RESOLVED_HOST" 12 bash -s -- "$DX4600_SURF_DIR" <<'REMOTE_EOF'
set -euo pipefail
surf_dir=$1
echo '=== Host ==='
printf 'hostname=%s arch=%s cores=%s\n' "$(hostname)" "$(uname -m)" "$(nproc)"
echo '=== Buildx ==='
docker buildx ls | grep -E 'NAME/NODE|hakimi-builder|default' || true
echo '=== Surf Containers ==='
cd "$surf_dir"
docker compose ps --format 'table {{.Service}}\t{{.Status}}\t{{.Image}}'
echo '=== Running Image Revisions ==='
for svc in hakimi-bot hakimi-admin hakimi-voice-gateway hakimi-plugin-minecraft hakimi-plugin-telegram hakimi-plugin-hands hakimi-plugin-doc-render; do
    cid=$(docker compose ps -aq "$svc" 2>/dev/null || true)
    if [[ -n "$cid" ]]; then
        img=$(docker inspect --format '{{.Image}}' "$cid" 2>/dev/null || true)
        r=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$img" 2>/dev/null || true)
        printf '  %-28s %s\n' "$svc" "${r:-<unlabeled>}"
    fi
done
echo '=== Healthz ==='
for p in 12141 12143 12145; do
    code=$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:${p}/healthz" || echo ERR)
    printf '  127.0.0.1:%s/healthz -> HTTP %s\n' "$p" "$code"
done
REMOTE_EOF
}

cmd_rollback() {
    local target=$1
    local compose_dir="$DX4600_SURF_DIR" service="" repo="" health_port=""
    case "$target" in
        engine|hakimi-bot)
            service="hakimi-bot"; repo="hakimi-surf-hakimi-bot"; health_port="12141" ;;
        admin|hakimi-admin)
            service="hakimi-admin"; repo="hakimi-surf-hakimi-admin"; health_port="12143" ;;
        voice-gateway|hakimi-voice-gateway)
            service="hakimi-voice-gateway"; repo="hakimi-surf-hakimi-voice-gateway"; health_port="12145" ;;
        plugin:*)
            service=$(resolve_single_plugin "${target#plugin:}")
            repo=$(plugin_image_repo "$service")
            compose_dir=$(plugin_compose_dir "$service") ;;
        *)
            service=$(resolve_single_plugin "$target")
            repo=$(plugin_image_repo "$service")
            compose_dir=$(plugin_compose_dir "$service") ;;
    esac
    step "Rolling back $service to ${repo}:rollback"
    if [[ $DRY_RUN -eq 1 ]]; then
        info "[dry-run] rollback $service ($repo:rollback in $compose_dir)"
        return 0
    fi
    ssh_run "$RESOLVED_HOST" 15 bash -s -- "$compose_dir" "$service" "$repo" "$health_port" <<'REMOTE_EOF'
set -euo pipefail
compose_dir=$1
service=$2
repo=$3
health_port=$4

if ! docker image inspect "${repo}:rollback" >/dev/null 2>&1; then
    echo "ERROR: ${repo}:rollback image does not exist on DX4600" >&2
    exit 1
fi
cd "$compose_dir"
target_tag=$(awk -v svc="$service" -v repo="$repo" '
    $0 ~ "^  " svc ":" { in_svc=1; next }
    in_svc && /^  [A-Za-z0-9_-]+:/ { in_svc=0 }
    in_svc && $1 == "image:" {
        img=$2
        gsub(/["\047]/, "", img)
        if (index(img, repo ":") == 1) {
            print substr(img, length(repo) + 2)
            exit
        }
    }
' compose.yaml)
if [[ -z "$target_tag" ]]; then
    target_tag="latest"
fi
docker tag "${repo}:rollback" "${repo}:${target_tag}"
docker compose up -d --no-deps --no-build --wait --wait-timeout 90 "$service"
if [[ -n "$health_port" ]]; then
    curl --noproxy '*' --max-time 5 -fsS "http://127.0.0.1:${health_port}/healthz" >/dev/null
fi
echo "Rolled back $service to ${repo}:rollback"
REMOTE_EOF
    ok "$service rollback complete"
}

prune_dx4600_images() {
    if [[ $NO_PRUNE -eq 1 || $DRY_RUN -eq 1 ]]; then
        return 0
    fi
    step "Pruning old :rev-* tags and capping buildx cache on DX4600"
    ssh_run "$RESOLVED_HOST" 15 "
        python3 - <<'PY' || true
from collections import defaultdict
from datetime import datetime, timezone
import re
import subprocess

KEEP_REV_TAGS = 3

def run_docker(*args: str) -> list[str]:
    proc = subprocess.run(['docker', *args], capture_output=True, text=True, check=False)
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

def parse_created(raw: str) -> float:
    text = raw.strip()
    if not text:
        return 0.0
    iso = re.sub(r'(\.\d{6})\d+', r'\1', text)
    if iso.endswith('Z'):
        iso = iso[:-1] + '+00:00'
    elif re.match(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{4}(?: \S+)?$', iso):
        parts = iso.split()
        iso = f'{parts[0]}T{parts[1]}{parts[2][:3]}:{parts[2][3:]}'
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0

in_use_ids: set[str] = set()
cids = run_docker('ps', '-aq')
if cids:
    in_use_ids.update(run_docker('inspect', '--format', '{{.Image}}', *cids))

rev_entries: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
unique_ids: set[str] = set()
for line in run_docker('image', 'ls', '--no-trunc', '--format', '{{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}'):
    parts = line.split('\t')
    if len(parts) < 3:
        continue
    repo, tag, img_id = parts[0], parts[1], parts[2]
    created_fb = parts[3] if len(parts) >= 4 else ''
    if not (repo.startswith('hakimi-surf-') or repo.startswith('hakimi-plugin-')):
        continue
    if tag in {'latest', 'rollback'} or not tag.startswith('rev-'):
        continue
    rev_entries[repo].append((tag, img_id, created_fb))
    unique_ids.add(img_id)

created_by_id: dict[str, float] = {}
if unique_ids:
    for line in run_docker('image', 'inspect', '--format', '{{.Id}}\t{{.Created}}', *sorted(unique_ids)):
        if '\t' in line:
            img_id, created_raw = line.split('\t', 1)
            created_by_id[img_id.strip()] = parse_created(created_raw)

removed = 0
for repo, entries in rev_entries.items():
    entries.sort(key=lambda item: (created_by_id.get(item[1], parse_created(item[2])), item[0]), reverse=True)
    for tag, img_id, _ in entries[KEEP_REV_TAGS:]:
        if img_id in in_use_ids:
            continue
        res = subprocess.run(['docker', 'image', 'rm', f'{repo}:{tag}'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if res.returncode == 0:
            removed += 1
print(f'Pruned {removed} old :rev-* tags (kept latest {KEEP_REV_TAGS} per repo)')
PY
        docker image prune -f >/dev/null 2>&1 || true
        docker buildx prune --builder '$BUILDER_NAME' -f --keep-storage=4GB >/dev/null 2>&1 || true
    "
}

POSITIONAL=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --host)
            [[ $# -ge 2 ]] || die "--host requires an argument"
            HOST_OVERRIDE="$2"; shift 2 ;;
        --rev)
            [[ $# -ge 2 ]] || die "--rev requires an argument"
            REV_ARG="$2"; shift 2 ;;
        --builder)
            [[ $# -ge 2 ]] || die "--builder requires an argument"
            BUILDER_NAME="$2"; shift 2 ;;
        --skip-smoke)
            SKIP_SMOKE=1; shift ;;
        --no-prune)
            NO_PRUNE=1; shift ;;
        --dry-run)
            DRY_RUN=1; shift ;;
        -h|--help)
            usage; exit 0 ;;
        --)
            shift
            while [[ $# -gt 0 ]]; do POSITIONAL+=("$1"); shift; done ;;
        -*)
            die "Unknown option: $1 (use --help)" ;;
        *)
            POSITIONAL+=("$1"); shift ;;
    esac
done

validate_safe_name "$BUILDER_NAME" "builder name"

if [[ ${#POSITIONAL[@]} -eq 0 ]]; then
    POSITIONAL=("auto")
fi

ACTION="${POSITIONAL[0]}"
resolve_host

if [[ "$ACTION" == "status" || "$ACTION" == "inspect" ]]; then
    cmd_status
    exit 0
fi

if [[ "$ACTION" == "rollback" ]]; then
    [[ ${#POSITIONAL[@]} -ge 2 ]] || die "rollback requires at least one target (e.g. engine, admin, plugin:minecraft)"
    for t in "${POSITIONAL[@]:1}"; do
        cmd_rollback "$t"
    done
    exit 0
fi

REV=$(git rev-parse --verify --end-of-options "${REV_ARG}^{commit}")
VER=$(resolve_version)
info "Target revision: ${REV:0:12} (version=$VER, host=$RESOLVED_HOST, builder=$BUILDER_NAME)"

if [[ ${#POSITIONAL[@]} -eq 1 && "$ACTION" == "auto" ]]; then
    deploy_auto "$REV" "$VER"
    prune_dx4600_images
    exit 0
fi

DO_ENGINE=0
DO_ADMIN=0
DO_VOICE=0
PLUGIN_LIST=()

for t in "${POSITIONAL[@]}"; do
    case "$t" in
        engine|hakimi-bot) DO_ENGINE=1 ;;
        admin|hakimi-admin) DO_ADMIN=1 ;;
        all|prod) DO_ENGINE=1; DO_ADMIN=1 ;;
        voice-gateway|hakimi-voice-gateway) DO_VOICE=1 ;;
        plugins)
            for p in $SURF_PLUGINS; do PLUGIN_LIST+=("$p"); done ;;
        plugin:*)
            for p in $(resolve_single_plugin "${t#plugin:}"); do PLUGIN_LIST+=("$p"); done ;;
        plugins:*)
            IFS=',' read -r -a raw_items <<<"${t#plugins:}"
            for item in "${raw_items[@]}"; do
                for p in $(resolve_single_plugin "$item"); do PLUGIN_LIST+=("$p"); done
            done ;;
        *)
            die "Unknown deploy target: $t (use --help)" ;;
    esac
done

if [[ $DRY_RUN -eq 0 ]]; then
    ensure_builder_ready
fi

if [[ $DO_ENGINE -eq 1 ]]; then
    deploy_engine "$REV" "$VER"
fi
if [[ $DO_ADMIN -eq 1 ]]; then
    deploy_admin "$REV" "$VER"
fi
if [[ $DO_VOICE -eq 1 ]]; then
    deploy_voice_gateway "$REV" "$VER"
fi
if [[ ${#PLUGIN_LIST[@]} -gt 0 ]]; then
    deploy_plugins "$REV" "$VER" "${PLUGIN_LIST[@]}"
fi

prune_dx4600_images
ok "DX4600 direct deployment complete (${REV:0:12} via $RESOLVED_HOST)"
