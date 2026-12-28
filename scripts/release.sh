#!/usr/bin/env bash
set -euo pipefail

# Hakimi Surf local release & operations CLI.
# Standardizes local verification, bottom-up submodule push, single-SSH deploy,
# single-SSH read-only status inspection, and :rollback recovery.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="${HAKIMI_REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
cd "$REPO_ROOT"

REMOTE_HOST="${HAKIMI_REMOTE_HOST:-tencent-cloud-KR}"
REMOTE_DIR="${HAKIMI_REMOTE_DIR:-/root/Document/hakimi-surf}"
BRANCH="${HAKIMI_BRANCH:-main}"
DRY_RUN=0

# Check options
CHECK_MODE="full" # fast | full | targeted
CHECK_TESTS=()
CHECK_DURABLE=0
CHECK_SKIP_ADMIN=0
SHIP_SKIP_CHECK=0

# Deploy / rollback options
SKIP_PULL=0
NO_REV_CHECK=0
DAEMON_RELOAD=0
LOG_LINES=25
STATUS_LOG_LINES=30
STATUS_SERVICE="hakimi-bot"
STATUS_ERRORS_ONLY=0
STATUS_SINCE=""

# Colors when attached to a TTY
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

die() {
    err "$*"
    exit 1
}

usage_err() {
    err "$*"
    printf 'Run "%s --help" for usage.\n' "$0" >&2
    exit 2
}

usage() {
    cat <<'EOF'
Hakimi Surf 标准本地发布与运维脚本 (scripts/release.sh)

用法:
  bash scripts/release.sh <command> [options] [targets...]

子命令:
  check     仅在本地执行静态检查、Admin 构建校验与 pytest 门禁（不碰远端）
  push      按「二级平台子模块 -> 一级 modules -> 主仓」自底向上校验并推送至 origin
            Mac 客户端须独立发布，主仓只验证其 gitlink，不代推客户端
  deploy    通过单次 SSH 完成远端拉取、按需部署受影响服务与健康验收
  ship      端到端一键发布（check -> push -> deploy，全程最多 1 次 SSH）
  status    通过单次 SSH 只读体检（Git 对齐、容器健康、/healthz、Worker、磁盘内存与日志）
  inspect   status 的别名
  rollback  通过单次 SSH 将指定服务回滚至 :rollback 镜像并验收

部署/回滚目标 (targets，可多选组合，deploy/ship 默认 auto):
  auto                自动按改动路径决定是否部署 engine / admin
  engine              仅部署 hakimi-bot（含 smoke_container.py 与 /healthz）
  admin               仅部署 hakimi-admin（引擎不断线）
  all | prod          先部署 engine 并验收健康，再部署 admin
  plugins             部署全部 7 个远程插件容器
  plugin:<name>       仅部署单个远程插件（支持 weather, minecraft, bilibili,
                      web_tools, doc_render, song_finder, telegram, wave3, all）
  plugins:<a,b,...>   批量部署逗号分隔的多个远程插件
  worker              重启宿主机 hakimi-colab-worker.service（仅 deploy/ship）
  voice-gateway       构建并热更 hakimi-voice-gateway（仅 deploy/ship）
  pull-only | none    仅在远端快进拉取代码与子模块并做健康检查，不重启容器

通用选项:
  --host HOST         覆盖 SSH 主机别名（默认: $HAKIMI_REMOTE_HOST 或 tencent-cloud-KR）
  --remote-dir DIR    覆盖远端仓库路径（默认: $HAKIMI_REMOTE_DIR 或 /root/Document/hakimi-surf）
  --branch BRANCH     覆盖分支名（默认: $HAKIMI_BRANCH 或 main）
  -n, --dry-run       仅打印计划与命令，不执行推送、远端变更或 SSH 连接
  -h, --help          显示帮助

check / ship 选项:
  --fast              仅跑静态检查与 admin 构建/CSP 门禁，跳过 pytest
  --full              跑全量回归 bash scripts/test_fast.sh -q（check/ship 默认）
  --tests PATH        定向 pytest 用例路径（可重复传入或用逗号分隔）
  --durable           额外运行 pytest -q -m sqlite_durable
  --skip-admin        跳过 admin/build.py 与 admin/csp.py 校验
  --skip-check        仅 ship 有效：跳过本地 check，直接 push + deploy

deploy / ship / rollback 选项:
  --skip-pull         跳过远端 git pull 与子模块同步，直接部署远端当前 HEAD
  --no-rev-check      跳过远端 HEAD 与本地 HEAD 一致性校验
  --daemon-reload     重启 worker 前执行 systemctl daemon-reload
  --logs N            发布后输出的尾部日志行数（默认 25，0 表示不输出）

status / inspect 选项:
  --service NAME      查看日志的目标服务（默认 hakimi-bot；支持 bot/engine/admin/
                      voice-gateway/worker 及各插件简称）
  --logs N            输出最近 N 行日志（默认 30，0 表示跳过日志）
  --errors-only       仅筛选最近 300 行中的 ERROR/CRITICAL/Traceback/WARNING
  --since DUR         仅查看最近时段日志（如 15m、1h、2d）

常用示例:
  # 1) 本地只跑静态检查 + 定向测试
  bash scripts/release.sh check --tests tests/test_share_resonance.py

  # 2) 本地全量检查 + 自底向上推送 + 仅热更 engine（1 次 SSH 完成拉取+部署+验收）
  bash scripts/release.sh ship engine

  # 3) 本地已测完，直接推送并同时热更 engine + minecraft 插件 + Colab Worker
  bash scripts/release.sh ship --skip-check engine plugin:minecraft worker

  # 4) 仅改了管理后台前端，快速发布 admin（引擎不断线）
  bash scripts/release.sh ship --fast admin

  # 5) 单次 SSH 只读全景体检（查看容器、健康探针、资源与最近 40 行报错日志）
  bash scripts/release.sh status --logs 40 --errors-only

  # 6) 预演完整发布流程（不推送、不连 SSH）
  bash scripts/release.sh ship --dry-run engine plugin:telegram

  # 7) 紧急回滚 engine 到上一版 :rollback 镜像
  bash scripts/release.sh rollback engine
EOF
}

# ---------------------------------------------------------------------------
# Tool resolution & validation helpers (macOS Bash 3.2 safe)
# ---------------------------------------------------------------------------

run_ruff() {
    if [[ -x "$REPO_ROOT/.venv/bin/ruff" ]]; then
        "$REPO_ROOT/.venv/bin/ruff" "$@"
    elif command -v uv >/dev/null 2>&1; then
        uv run ruff "$@"
    elif command -v ruff >/dev/null 2>&1; then
        ruff "$@"
    else
        die "未找到 ruff（.venv/bin/ruff、uv 或 PATH 中均不可用）"
    fi
}

run_python() {
    if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
        "$REPO_ROOT/.venv/bin/python" "$@"
    elif command -v uv >/dev/null 2>&1; then
        uv run python "$@"
    elif command -v python3 >/dev/null 2>&1; then
        python3 "$@"
    else
        die "未找到 Python 解释器"
    fi
}

run_pytest() {
    if [[ -x "$REPO_ROOT/.venv/bin/pytest" ]]; then
        "$REPO_ROOT/.venv/bin/pytest" "$@"
    elif command -v uv >/dev/null 2>&1; then
        uv run pytest "$@"
    else
        die "未找到 pytest（.venv/bin/pytest 与 uv 均不可用）"
    fi
}

validate_uint() {
    local name=$1 val=$2
    local re='^[0-9]+$'
    if [[ ! "$val" =~ $re ]]; then
        usage_err "选项 $name 需要非负整数，收到: $val"
    fi
}

validate_since() {
    local val=$1
    local re='^[0-9]+[smhd]$'
    if [[ ! "$val" =~ $re ]]; then
        usage_err "选项 --since 格式无效（示例: 15m, 1h, 2d），收到: $val"
    fi
}

validate_branch() {
    local val=$1
    local re='^[A-Za-z0-9._/-]+$'
    if [[ -z "$val" || ! "$val" =~ $re || "$val" == -* || "$val" == *".."* ]]; then
        usage_err "非法分支名: $val"
    fi
}

validate_host() {
    local val=$1
    local re='^[A-Za-z0-9._@:-]+$'
    if [[ -z "$val" || ! "$val" =~ $re || "$val" == -* ]]; then
        usage_err "非法 SSH 主机名: $val"
    fi
}

validate_plugin_name() {
    case "$1" in
        all|wave3|weather|minecraft|bilibili|bilibili_surf|web_tools|web-tools|doc_render|doc-render|song_finder|song-finder|telegram|tg)
            return 0
            ;;
        *)
            usage_err "未知插件名: ${1}（允许值: weather, minecraft, bilibili, web_tools, doc_render, song_finder, telegram, wave3, all）"
            ;;
    esac
}

canonical_plugin_name() {
    case "$1" in
        all) echo "all" ;;
        wave3) echo "wave3" ;;
        weather|hakimi-plugin-weather) echo "weather" ;;
        minecraft|hakimi-plugin-minecraft) echo "minecraft" ;;
        bilibili|bilibili_surf|hakimi-plugin-bilibili) echo "bilibili" ;;
        web_tools|web-tools|hakimi-plugin-web-tools) echo "web_tools" ;;
        doc_render|doc-render|hakimi-plugin-doc-render) echo "doc_render" ;;
        song_finder|song-finder|hakimi-plugin-song-finder) echo "song_finder" ;;
        telegram|tg|hakimi-plugin-telegram) echo "telegram" ;;
        *) usage_err "未知插件名: $1" ;;
    esac
}

canonical_status_service() {
    case "$1" in
        bot|engine|hakimi-bot) echo "hakimi-bot" ;;
        admin|hakimi-admin) echo "hakimi-admin" ;;
        voice|voice-gateway|voice_gateway|hakimi-voice-gateway) echo "hakimi-voice-gateway" ;;
        worker|colab-worker|colab_worker|hakimi-colab-worker) echo "worker" ;;
        weather|hakimi-plugin-weather) echo "hakimi-plugin-weather" ;;
        minecraft|mc|hakimi-plugin-minecraft) echo "hakimi-plugin-minecraft" ;;
        bilibili|bilibili_surf|bili|hakimi-plugin-bilibili) echo "hakimi-plugin-bilibili" ;;
        web_tools|web-tools|hakimi-plugin-web-tools) echo "hakimi-plugin-web-tools" ;;
        doc_render|doc-render|hakimi-plugin-doc-render) echo "hakimi-plugin-doc-render" ;;
        song_finder|song-finder|hakimi-plugin-song-finder) echo "hakimi-plugin-song-finder" ;;
        telegram|tg|hakimi-plugin-telegram) echo "hakimi-plugin-telegram" ;;
        *)
            usage_err "未知服务名: ${1}（示例: hakimi-bot, admin, worker, voice-gateway, minecraft, telegram）"
            ;;
    esac
}

build_ssh_cmd() {
    SSH_CMD=(ssh -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=10)
    if [[ -n "${HAKIMI_SSH_OPTS:-}" ]]; then
        local opt
        # Intentionally word-split user-supplied HAKIMI_SSH_OPTS into argv tokens.
        for opt in $HAKIMI_SSH_OPTS; do
            SSH_CMD+=("$opt")
        done
    fi
    SSH_CMD+=("$REMOTE_HOST")
}

REMOTE_BASH_ARGS=()

build_remote_bash_cmd() {
    # OpenSSH joins remote command tokens with spaces before passing them to the
    # remote login shell. POSIX-single-quote every positional arg so empty strings
    # become '' (never disappearing/shifting $1..$N) and metacharacters stay literal.
    REMOTE_BASH_ARGS=(bash -s --)
    local sq="'"
    local repl="'\\''"
    local arg
    for arg in "$@"; do
        REMOTE_BASH_ARGS+=("'${arg//$sq/$repl}'")
    done
}

# ---------------------------------------------------------------------------
# Git & submodule helpers (strict bottom-up discovery + safety guards)
# ---------------------------------------------------------------------------

guard_handbook_untracked() {
    if git -C "$REPO_ROOT" ls-files --error-unmatch "开发手册.md" >/dev/null 2>&1; then
        die "安全拦截：开发手册.md 已被跟踪或暂存！请立刻执行 git rm --cached 开发手册.md，严禁将其提交进 Git。"
    fi
}

SUBMODULE_LIST=()
MAC_CLIENT=clients/sanctuary

# Match by the committed path, not by the section name or a developer's local override.
declared_url() {
    local parent=$1 path=$2 item key="" match
    while IFS= read -r -d '' item; do
        [[ "${item#*$'\n'}" == "$path" ]] || continue
        [[ -z "$key" ]] || return 1
        match=${item%%$'\n'*}
        key="${match%.path}.url"
    done < <(git -C "$parent" config -z --blob HEAD:.gitmodules --get-regexp '^submodule\..*\.path$' 2>/dev/null)
    [[ -n "$key" ]] && git -C "$parent" config --blob HEAD:.gitmodules --get-all "$key"
}

verify_client_pin() {
    local client="$REPO_ROOT/$MAC_CLIENT" pin=$1 url=$2 base origin heads tip ref
    check_repo_clean "$MAC_CLIENT"
    if [[ "$url" == ../* || "$url" == ./* ]]; then
        base=$(git -C "$REPO_ROOT" remote get-url origin)
        while [[ "$url" == ../* ]]; do
            [[ "$base" == */* ]] || die "无法解析 $MAC_CLIENT 相对远端"
            base=${base%/*}
            url=${url#../}
        done
        url="$base/${url#./}"
    fi
    origin=$(git -C "$client" remote get-url origin) || die "$MAC_CLIENT 缺少 origin"
    if [[ "$origin" != "$(git -C "$REPO_ROOT" ls-remote --get-url -- "$url")" ]]; then
        die "$MAC_CLIENT 的 origin 与父仓声明不一致，拒绝推送 gitlink"
    fi
    if [[ $DRY_RUN -eq 1 ]]; then
        # No SSH in dry-run. A cached ref is useful only for planning.
        ref=$(git -C "$client" for-each-ref --contains="$pin" --count=1 \
            --format='%(refname)' refs/remotes/origin/)
        [[ -n "$ref" ]] || die "$MAC_CLIENT 未找到已发布的本地跟踪引用，拒绝悬空 gitlink"
        info "[DRY-RUN] $MAC_CLIENT 仅检查本地跟踪引用，正式推送前将在线核验远端分支"
        return 0
    fi
    heads=$(git -C "$client" ls-remote --heads origin) || die "无法核实 $MAC_CLIENT 远端分支"
    while read -r tip ref; do
        [[ "$ref" == refs/heads/* ]] || continue
        if [[ "$tip" == "$pin" ]] || git -C "$client" merge-base --is-ancestor "$pin" "$tip" 2>/dev/null; then
            ok "$MAC_CLIENT 指针 ${pin:0:12} 已在远端分支中"
            return 0
        fi
    done <<< "$heads"
    die "$MAC_CLIENT 指针 ${pin:0:12} 未证实可达，拒绝悬空 gitlink。请先独立发布并刷新客户端远端引用。"
}

collect_submodules_bottom_up() {
    local parent_rel=$1 parent_abs="$REPO_ROOT"
    local entry header sub_rel full_rel child pinned actual url count=0 registered=0
    [[ "$parent_rel" == "." ]] || parent_abs="$REPO_ROOT/$parent_rel"
    # Walk the tree itself. A missing .gitmodules entry must never hide an orphan gitlink.
    while IFS= read -r -d '' entry; do
        header=${entry%%$'\t'*}
        [[ "$header" == '160000 commit '* ]] || continue
        pinned=${header##* }
        sub_rel=${entry#*$'\t'}
        full_rel=$sub_rel
        [[ "$parent_rel" == "." ]] || full_rel="$parent_rel/$sub_rel"
        url=$(declared_url "$parent_abs" "$sub_rel") || die "未登记或重复的 gitlink：$full_rel"
        [[ -n "$url" && "$url" != *$'\n'* ]] || die "gitlink 远端缺失或不唯一：$full_rel"
        count=$((count+1))
        child="$REPO_ROOT/$full_rel"
        [[ -e "$child/.git" && ! -L "$child" ]] || die "子模块未初始化：$full_rel"
        actual=$(git -C "$child" rev-parse HEAD)
        if [[ "$pinned" != "$actual" ]]; then
            die "子模块指针未对齐：$full_rel 当前 HEAD=${actual:0:8}，但父仓 $parent_rel 记录为 ${pinned:0:8}。"
        fi
        if [[ "$full_rel" == "$MAC_CLIENT" ]]; then
            verify_client_pin "$pinned" "$url"
        else
            collect_submodules_bottom_up "$full_rel"
            SUBMODULE_LIST+=("$full_rel")
        fi
    done < <(git -C "$parent_abs" ls-tree -rz HEAD)
    if [[ -f "$parent_abs/.gitmodules" ]]; then
        registered=$(git -C "$parent_abs" config --blob HEAD:.gitmodules --name-only --list |
            awk '/^submodule\..*\.path$/ {n++} END {print n+0}') || die "$parent_rel 子模块声明无效"
    fi
    [[ "$count" -eq "$registered" ]] || die "$parent_rel 的 gitlink 与 .gitmodules 声明数量不一致"
}

check_repo_clean() {
    local rel=$1
    local abs="$REPO_ROOT"
    if [[ "$rel" != "." ]]; then
        abs="$REPO_ROOT/$rel"
    fi
    local status_out
    status_out=$(git -C "$abs" status --porcelain)
    if [[ -n "$status_out" ]]; then
        err "仓库 [$rel] 存在未提交改动："
        printf '%s\n' "$status_out" >&2
        die "请先提交或暂存 [$rel] 的改动后再推送。"
    fi
}

# ---------------------------------------------------------------------------
# Subcommand: check
# ---------------------------------------------------------------------------

cmd_check() {
    step "本地门禁检查 (mode=$CHECK_MODE)"
    guard_handbook_untracked
    ok "开发手册.md 未被跟踪或暂存"

    local st
    st=$(git -C "$REPO_ROOT" status --short --branch)
    info "工作树状态："
    printf '%s\n' "$st"

    info "运行 Shell 语法检查 (bash -n)..."
    local sh_file
    for sh_file in scripts/release.sh scripts/deploy_prod.sh scripts/deploy_plugins.sh scripts/test_fast.sh; do
        if [[ -f "$REPO_ROOT/$sh_file" ]]; then
            bash -n "$REPO_ROOT/$sh_file"
        fi
    done
    ok "Shell 脚本语法校验通过"

    info "运行 Ruff 静态与格式检查..."
    run_ruff check .
    run_ruff format --check .
    ok "Ruff check & format 通过"

    if [[ $CHECK_SKIP_ADMIN -eq 0 && -f "$REPO_ROOT/admin/build.py" ]]; then
        info "运行 Admin 构建与 CSP 门禁..."
        run_python admin/build.py
        run_python admin/build.py --check --verify-file
        if [[ -f "$REPO_ROOT/admin/csp.py" ]]; then
            run_python admin/csp.py
        fi
        ok "Admin 构建与 CSP 校验通过"
    fi

    case "$CHECK_MODE" in
        fast)
            info "已指定 --fast，跳过 pytest"
            ;;
        targeted)
            info "运行定向 pytest：${CHECK_TESTS[*]}"
            run_pytest -q "${CHECK_TESTS[@]}"
            ok "定向 pytest 通过"
            ;;
        full)
            info "运行全量回归 bash scripts/test_fast.sh -q ..."
            bash "$REPO_ROOT/scripts/test_fast.sh" -q
            ok "全量回归测试通过"
            ;;
    esac

    if [[ $CHECK_DURABLE -eq 1 ]]; then
        info "运行 SQLite 持久性回归 (-m sqlite_durable)..."
        run_pytest -q -m sqlite_durable
        ok "SQLite 持久性回归通过"
    fi
}

# ---------------------------------------------------------------------------
# Subcommand: push
# ---------------------------------------------------------------------------

check_and_plan_repo_push() {
    local rel=$1
    local abs="$REPO_ROOT"
    if [[ "$rel" != "." ]]; then
        abs="$REPO_ROOT/$rel"
    fi
    local cur_branch head_sha remote_ref remote_sha ahead
    cur_branch=$(git -C "$abs" rev-parse --abbrev-ref HEAD)
    head_sha=$(git -C "$abs" rev-parse HEAD)
    remote_ref="refs/remotes/origin/$BRANCH"

    if [[ "$cur_branch" == "HEAD" ]]; then
        # Detached HEAD is normal for untouched submodules; ensure commit already exists on origin.
        if [[ "$rel" == "." ]]; then
            die "主仓处于游离 HEAD（${head_sha:0:8}），请切换回分支 $BRANCH 后再推送。"
        fi
        if git -C "$abs" show-ref --verify --quiet "$remote_ref" &&
            git -C "$abs" merge-base --is-ancestor "$head_sha" "$remote_ref"; then
            ok "[$rel] 无需推送 (detached ${head_sha:0:8} 已在 origin/$BRANCH)"
            return 0
        fi
        if git -C "$abs" branch -r --contains "$head_sha" 2>/dev/null | grep 'origin/' >/dev/null 2>&1; then
            ok "[$rel] 无需推送 (detached ${head_sha:0:8} 已在远端)"
            return 0
        fi
        die "[$rel] 处于游离 HEAD（${head_sha:0:8}）且该提交未推送到 origin，请先检出 $BRANCH 分支并推送。"
    fi

    if [[ "$cur_branch" != "$BRANCH" ]]; then
        die "[$rel] 当前分支为 '$cur_branch'（预期 '$BRANCH'）。如确需推送该分支请显式传入 --branch ${cur_branch}。"
    fi

    if git -C "$abs" show-ref --verify --quiet "$remote_ref"; then
        remote_sha=$(git -C "$abs" rev-parse "$remote_ref")
        if [[ "$head_sha" == "$remote_sha" ]]; then
            ok "[$rel] 已与 origin/$BRANCH 同步 (${head_sha:0:8})"
            return 0
        fi
        if git -C "$abs" merge-base --is-ancestor "$head_sha" "$remote_ref"; then
            die "[$rel] 本地 $BRANCH (${head_sha:0:8}) 落后于 origin/$BRANCH (${remote_sha:0:8})，请先拉取合并。"
        fi
        ahead=$(git -C "$abs" rev-list --count "${remote_ref}..HEAD")
        if [[ $DRY_RUN -eq 1 ]]; then
            info "[DRY-RUN] git -C $rel push origin $BRANCH  (领先 $ahead 个提交 -> ${head_sha:0:8})"
        else
            info "推送 [$rel] -> origin/$BRANCH (领先 $ahead 个提交, ${head_sha:0:8})..."
            git -C "$abs" push --recurse-submodules=no origin "$BRANCH"
            ok "[$rel] 已推送至 origin/$BRANCH (${head_sha:0:8})"
        fi
    else
        if [[ $DRY_RUN -eq 1 ]]; then
            info "[DRY-RUN] git -C $rel push -u origin $BRANCH  (新建远端分支 -> ${head_sha:0:8})"
        else
            info "推送 [$rel] -> origin/$BRANCH (首次推送, ${head_sha:0:8})..."
            git -C "$abs" push --recurse-submodules=no -u origin "$BRANCH"
            ok "[$rel] 已推送至 origin/$BRANCH (${head_sha:0:8})"
        fi
    fi
}

cmd_push() {
    step "自底向上核对与推送 (branch=$BRANCH)"
    guard_handbook_untracked

    SUBMODULE_LIST=()
    collect_submodules_bottom_up "."

    local -a all_repos=()
    local sub
    for sub in "${SUBMODULE_LIST[@]+"${SUBMODULE_LIST[@]}"}"; do
        all_repos+=("$sub")
    done
    all_repos+=(".")

    # Phase 1: Validate all repos BEFORE pushing anything (fail-fast, no half-pushed state).
    local repo
    for repo in "${all_repos[@]}"; do
        check_repo_clean "$repo"
    done
    ok "全部仓库工作树干净且各级子模块指针已对齐"

    # Phase 2: Push strictly bottom-up (level-2 platforms -> level-1 modules -> root).
    for repo in "${all_repos[@]}"; do
        check_and_plan_repo_push "$repo"
    done

    if [[ -f "$REPO_ROOT/.gitmodules" ]]; then
        info "最终子模块指针对齐核查 (git submodule status --recursive)："
        git -C "$REPO_ROOT" submodule status --recursive
    fi
}

# ---------------------------------------------------------------------------
# Target parsing for deploy / ship / rollback
# ---------------------------------------------------------------------------

PROD_MODE=""
PLUGIN_TARGETS=()
RESTART_WORKER=0
DEPLOY_VOICE_GW=0
PULL_ONLY=0

append_unique_plugin() {
    local p=$1 existing
    for existing in "${PLUGIN_TARGETS[@]+"${PLUGIN_TARGETS[@]}"}"; do
        if [[ "$existing" == "$p" ]]; then
            return 0
        fi
    done
    PLUGIN_TARGETS+=("$p")
}

merge_prod_mode() {
    local add=$1
    if [[ -z "$PROD_MODE" ]]; then
        PROD_MODE="$add"
        return 0
    fi
    if [[ "$PROD_MODE" == "$add" ]]; then
        return 0
    fi
    if [[ "$PROD_MODE" == "all" || "$add" == "all" ]]; then
        PROD_MODE="all"
        return 0
    fi
    if [[ ("$PROD_MODE" == "engine" && "$add" == "admin") || ("$PROD_MODE" == "admin" && "$add" == "engine") ]]; then
        # deploy_prod.sh all always deploys engine first, verifies /healthz, then deploys admin.
        PROD_MODE="all"
        return 0
    fi
    if [[ "$PROD_MODE" == "auto" ]]; then
        PROD_MODE="$add"
        return 0
    fi
    if [[ "$add" == "auto" ]]; then
        return 0
    fi
    PROD_MODE="all"
}

parse_deploy_targets() {
    local allow_extended=$1 # 1 for deploy/ship, 0 for rollback
    shift
    PROD_MODE=""
    PLUGIN_TARGETS=()
    RESTART_WORKER=0
    DEPLOY_VOICE_GW=0
    PULL_ONLY=0

    if [[ $# -eq 0 ]]; then
        if [[ $allow_extended -eq 1 ]]; then
            PROD_MODE="auto"
            return 0
        else
            usage_err "rollback 必须显式指定目标（例如: engine, admin, all, plugins, plugin:minecraft）"
        fi
    fi

    local raw p list_part item canon
    for raw in "$@"; do
        case "$raw" in
            auto)
                if [[ $allow_extended -eq 0 ]]; then
                    usage_err "rollback 不支持 auto，请显式指定 engine/admin/all/plugins/plugin:<name>"
                fi
                merge_prod_mode "auto"
                ;;
            engine|bot|hakimi-bot)
                merge_prod_mode "engine"
                ;;
            admin|hakimi-admin)
                merge_prod_mode "admin"
                ;;
            all|prod)
                merge_prod_mode "all"
                ;;
            plugins)
                append_unique_plugin "all"
                ;;
            plugin:*)
                p=${raw#plugin:}
                [[ -n "$p" ]] || usage_err "plugin: 后缺少插件名"
                validate_plugin_name "$p"
                canon=$(canonical_plugin_name "$p")
                append_unique_plugin "$canon"
                ;;
            plugins:*)
                list_part=${raw#plugins:}
                if [[ -z "$list_part" || "$list_part" == ,* || "$list_part" == *, || "$list_part" == *,,* ]]; then
                    usage_err "plugins: 列表格式无效或含空项: $raw"
                fi
                local -a list_items=()
                IFS=',' read -r -a list_items <<<"$list_part"
                for item in "${list_items[@]}"; do
                    [[ -n "$item" ]] || usage_err "plugins: 列表含空项: $raw"
                    validate_plugin_name "$item"
                    canon=$(canonical_plugin_name "$item")
                    append_unique_plugin "$canon"
                done
                ;;
            worker|colab-worker|colab_worker)
                if [[ $allow_extended -eq 0 ]]; then
                    usage_err "rollback 不支持 worker（宿主机 systemd 进程随仓库代码运行，请回退提交后再 deploy worker）"
                fi
                RESTART_WORKER=1
                ;;
            voice-gateway|voice_gateway|hakimi-voice-gateway)
                if [[ $allow_extended -eq 0 ]]; then
                    usage_err "rollback 暂不支持 voice-gateway"
                fi
                DEPLOY_VOICE_GW=1
                ;;
            pull-only|none)
                if [[ $allow_extended -eq 0 ]]; then
                    usage_err "rollback 不支持 $raw"
                fi
                PULL_ONLY=1
                ;;
            *)
                usage_err "未知目标: $raw"
                ;;
        esac
    done

    if [[ $PULL_ONLY -eq 1 && (-n "$PROD_MODE" || ${#PLUGIN_TARGETS[@]} -gt 0 || $RESTART_WORKER -eq 1 || $DEPLOY_VOICE_GW -eq 1) ]]; then
        usage_err "pull-only/none 不能与其他部署目标混用"
    fi

    # If 'all' is in PLUGIN_TARGETS, collapse to just 'all'.
    local x
    for x in "${PLUGIN_TARGETS[@]+"${PLUGIN_TARGETS[@]}"}"; do
        if [[ "$x" == "all" ]]; then
            PLUGIN_TARGETS=("all")
            break
        fi
    done
}

join_by_comma() {
    local out="" item
    for item in "$@"; do
        if [[ -z "$out" ]]; then
            out="$item"
        else
            out="$out,$item"
        fi
    done
    printf '%s' "$out"
}

# ---------------------------------------------------------------------------
# Subcommand: deploy (single SSH session: pull + deploy + verify)
# ---------------------------------------------------------------------------

cmd_deploy() {
    local plugins_csv=""
    if [[ ${#PLUGIN_TARGETS[@]} -gt 0 ]]; then
        plugins_csv=$(join_by_comma "${PLUGIN_TARGETS[@]}")
    fi

    local expected_rev=""
    if [[ $SKIP_PULL -eq 0 && $NO_REV_CHECK -eq 0 ]]; then
        expected_rev=$(git -C "$REPO_ROOT" rev-parse HEAD)
    fi

    step "单次 SSH 远程发布 ($REMOTE_HOST:$REMOTE_DIR)"
    info "发布计划："
    info "  远端主机     : $REMOTE_HOST"
    info "  远端目录     : $REMOTE_DIR (branch=$BRANCH)"
    info "  拉取同步     : $([[ $SKIP_PULL -eq 1 ]] && echo '跳过 (--skip-pull)' || echo 'git pull --ff-only + submodule update')"
    info "  版本对齐校验 : $([[ -n "$expected_rev" ]] && echo "${expected_rev:0:12}" || echo '跳过')"
    info "  主服务部署   : ${PROD_MODE:-无}"
    info "  插件部署     : ${plugins_csv:-无}"
    info "  Colab Worker : $([[ $RESTART_WORKER -eq 1 ]] && echo "重启 (daemon-reload=$DAEMON_RELOAD)" || echo '不变动')"
    info "  Voice GW     : $([[ $DEPLOY_VOICE_GW -eq 1 ]] && echo '构建并热更' || echo '不变动')"
    info "  验收日志行数 : $LOG_LINES"

    if [[ $DRY_RUN -eq 1 ]]; then
        ok "[DRY-RUN] 预演完成，未建立 SSH 连接，未执行远端操作。"
        return 0
    fi

    build_ssh_cmd
    build_remote_bash_cmd \
        "$REMOTE_DIR" \
        "$BRANCH" \
        "$expected_rev" \
        "$SKIP_PULL" \
        "$PROD_MODE" \
        "$plugins_csv" \
        "$RESTART_WORKER" \
        "$DAEMON_RELOAD" \
        "$DEPLOY_VOICE_GW" \
        "$LOG_LINES"
    "${SSH_CMD[@]}" "${REMOTE_BASH_ARGS[@]}" <<'REMOTE_DEPLOY_EOF'
set -euo pipefail

REMOTE_DIR=$1
BRANCH=$2
EXPECTED_REV=$3
SKIP_PULL=$4
PROD_MODE=$5
PLUGINS_CSV=$6
RESTART_WORKER=$7
DAEMON_RELOAD=$8
DEPLOY_VOICE_GW=$9
LOG_LINES=${10}

cd "$REMOTE_DIR"

echo "=== [1/4] Git 同步与版本核对 ==="
server_paths=(. ':(exclude,literal)clients/sanctuary')
if [[ "$SKIP_PULL" -eq 0 ]]; then
    if ! git diff --quiet -- "${server_paths[@]}" || ! git diff --cached --quiet -- "${server_paths[@]}"; then
        echo "ERROR: 远端主仓存在未提交的已跟踪文件改动，拒绝拉取以避免冲突：" >&2
        git status --short -uno -- "${server_paths[@]}" >&2
        exit 1
    fi
    # foreach does not accept pathspecs. Start it inside each checked-out server root.
    while IFS= read -r -d '' entry; do
        [[ "$entry" == '160000 '* ]] || continue
        path=${entry#*$'\t'}
        [[ -e "$path/.git" ]] || continue
        if ! git -C "$path" diff --quiet || ! git -C "$path" diff --cached --quiet ||
            ! git -C "$path" submodule foreach --recursive 'git diff --quiet && git diff --cached --quiet' >/dev/null; then
            echo "ERROR: 远端子模块 $path 存在未提交改动，拒绝拉取。" >&2
            exit 1
        fi
    done < <(git ls-files -z --stage -- "${server_paths[@]}")
    git fetch --no-recurse-submodules origin --prune
    git -c submodule.recurse=false pull --no-recurse-submodules --ff-only origin "$BRANCH"
    git submodule sync --recursive -- "${server_paths[@]}"
    git submodule update --init --recursive -- "${server_paths[@]}"
else
    echo "跳过 git pull（--skip-pull）"
fi

REMOTE_REV=$(git rev-parse HEAD)
echo "远端当前 HEAD: ${REMOTE_REV:0:12} ($(git log -1 --format='%s'))"
if [[ -n "$EXPECTED_REV" && "$REMOTE_REV" != "$EXPECTED_REV" ]]; then
    echo "ERROR: 远端 HEAD (${REMOTE_REV:0:12}) 与本地期望 (${EXPECTED_REV:0:12}) 不一致！请确认本地提交是否已 push 到 origin/${BRANCH}。" >&2
    exit 1
fi
git submodule status --recursive -- "${server_paths[@]}"

echo ""
echo "=== [2/4] 按需部署受影响服务 ==="
DEPLOYED_ANY=0

if [[ -n "$PROD_MODE" ]]; then
    echo "-> bash scripts/deploy_prod.sh $PROD_MODE"
    bash scripts/deploy_prod.sh "$PROD_MODE"
    DEPLOYED_ANY=1
fi

PLUGIN_LIST=()
if [[ -n "$PLUGINS_CSV" ]]; then
    IFS=',' read -r -a PLUGIN_LIST <<<"$PLUGINS_CSV"
    echo "-> bash scripts/deploy_plugins.sh up ${PLUGIN_LIST[*]}"
    bash scripts/deploy_plugins.sh up "${PLUGIN_LIST[@]}"
    DEPLOYED_ANY=1
fi

if [[ "$DEPLOY_VOICE_GW" -eq 1 ]]; then
    if [[ ! -f secrets/voice-gateway.env ]]; then
        echo "ERROR: 缺少 secrets/voice-gateway.env，无法部署 hakimi-voice-gateway" >&2
        exit 1
    fi
    echo "-> 构建并部署 hakimi-voice-gateway"
    docker compose -f compose.yaml -f compose.roaming-oauth.yaml -f compose.voice-gateway.yaml build hakimi-voice-gateway
    docker compose -f compose.yaml -f compose.roaming-oauth.yaml -f compose.voice-gateway.yaml up -d --no-deps --no-build --wait --wait-timeout 60 hakimi-voice-gateway
    DEPLOYED_ANY=1
fi

if [[ "$RESTART_WORKER" -eq 1 ]]; then
    if [[ "$DAEMON_RELOAD" -eq 1 ]]; then
        echo "-> systemctl daemon-reload"
        systemctl daemon-reload
    fi
    echo "-> systemctl restart hakimi-colab-worker.service"
    systemctl restart hakimi-colab-worker.service
    sleep 1
    systemctl is-active hakimi-colab-worker.service
    DEPLOYED_ANY=1
fi

if [[ "$DEPLOYED_ANY" -eq 0 ]]; then
    echo "无容器变更（pull-only），直接进入健康验收。"
fi

echo ""
echo "=== [3/4] 线上健康状态验收 ==="
VERIFY_FAIL=0

echo "[容器状态]"
docker ps -a --filter 'name=hakimi-' --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'

echo ""
echo "[HTTP /healthz 探针]"
if bot_resp=$(curl --noproxy '*' --max-time 5 -fsS http://127.0.0.1:12141/healthz 2>&1); then
    echo "  hakimi-bot   (12141): OK -> $bot_resp"
else
    echo "  hakimi-bot   (12141): FAIL -> $bot_resp" >&2
    VERIFY_FAIL=1
fi

if admin_resp=$(curl --noproxy '*' --max-time 5 -fsS http://127.0.0.1:12143/healthz 2>&1); then
    echo "  hakimi-admin (12143): OK -> $admin_resp"
else
    echo "  hakimi-admin (12143): FAIL -> $admin_resp" >&2
    VERIFY_FAIL=1
fi

vgw_running=$(docker ps --filter 'name=hakimi-voice-gateway' --format '{{.Names}}' 2>/dev/null || true)
if [[ -n "$vgw_running" ]]; then
    if vgw_resp=$(curl --noproxy '*' --max-time 5 -fsS http://127.0.0.1:12145/healthz 2>&1); then
        echo "  voice-gw     (12145): OK -> $vgw_resp"
    else
        echo "  voice-gw     (12145): FAIL -> $vgw_resp" >&2
        if [[ "$DEPLOY_VOICE_GW" -eq 1 ]]; then
            VERIFY_FAIL=1
        fi
    fi
fi

if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files hakimi-colab-worker.service >/dev/null 2>&1; then
    worker_state=$(systemctl is-active hakimi-colab-worker.service 2>/dev/null || true)
    echo "  colab-worker (systemd): ${worker_state:-unknown}"
    if [[ "$RESTART_WORKER" -eq 1 && "$worker_state" != "active" ]]; then
        VERIFY_FAIL=1
    fi
fi

if [[ "$LOG_LINES" -gt 0 ]]; then
    echo ""
    echo "=== [4/4] 启动尾部日志 (最近 ${LOG_LINES} 行) ==="
    if [[ "$PROD_MODE" == "admin" && ${#PLUGIN_LIST[@]} -eq 0 && "$RESTART_WORKER" -eq 0 ]]; then
        docker compose -f compose.yaml -f compose.roaming-oauth.yaml logs --no-color --tail "$LOG_LINES" hakimi-admin || true
    elif [[ "$PROD_MODE" != "" || "$DEPLOYED_ANY" -eq 0 ]]; then
        echo "--- hakimi-bot ---"
        bot_logs=$(docker compose -f compose.yaml -f compose.roaming-oauth.yaml logs --no-color --tail "$LOG_LINES" hakimi-bot 2>&1 || true)
        printf '%s\n' "$bot_logs"
        if printf '%s\n' "$bot_logs" | grep -E 'ERROR|CRITICAL|Traceback' >/dev/null 2>&1; then
            echo "WARN: hakimi-bot 最近日志中检测到 ERROR/CRITICAL/Traceback，请留意上方输出。" >&2
        fi
    fi

    if [[ ${#PLUGIN_LIST[@]} -gt 0 ]]; then
        for p in "${PLUGIN_LIST[@]}"; do
            if [[ "$p" == "all" || "$p" == "wave3" ]]; then
                continue
            fi
            svc="hakimi-plugin-${p//_/-}"
            echo "--- $svc ---"
            docker compose -f compose.yaml -f compose.roaming-oauth.yaml -f compose.plugins.yaml logs --no-color --tail "$LOG_LINES" "$svc" 2>&1 || true
        done
    fi

    if [[ "$RESTART_WORKER" -eq 1 ]] && command -v journalctl >/dev/null 2>&1; then
        echo "--- hakimi-colab-worker.service ---"
        journalctl -u hakimi-colab-worker.service -n "$LOG_LINES" --no-pager || true
    fi
fi

if [[ "$VERIFY_FAIL" -ne 0 ]]; then
    echo "ERROR: 部署后健康检查未完全通过！" >&2
    exit 1
fi
echo ""
echo "DEPLOY_VERIFIED_OK revision=${REMOTE_REV:0:12}"
REMOTE_DEPLOY_EOF
    ok "远程部署与健康验收已完成"
}

# ---------------------------------------------------------------------------
# Subcommand: status / inspect (single SSH read-only snapshot)
# ---------------------------------------------------------------------------

cmd_status() {
    local local_rev
    local_rev=$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo "unknown")

    step "单次 SSH 只读全景体检 ($REMOTE_HOST:$REMOTE_DIR)"
    if [[ $DRY_RUN -eq 1 ]]; then
        info "[DRY-RUN] 将通过单次只读 SSH 检查："
        info "  主机与目录 : $REMOTE_HOST:$REMOTE_DIR"
        info "  本地对比   : ${local_rev:0:12}"
        info "  日志目标   : $STATUS_SERVICE (lines=$STATUS_LOG_LINES, errors_only=$STATUS_ERRORS_ONLY, since=${STATUS_SINCE:-all})"
        ok "[DRY-RUN] 预演完成，未建立 SSH 连接。"
        return 0
    fi

    build_ssh_cmd
    build_remote_bash_cmd \
        "$REMOTE_DIR" \
        "$local_rev" \
        "$STATUS_SERVICE" \
        "$STATUS_LOG_LINES" \
        "$STATUS_ERRORS_ONLY" \
        "$STATUS_SINCE"
    "${SSH_CMD[@]}" "${REMOTE_BASH_ARGS[@]}" <<'REMOTE_STATUS_EOF'
set -euo pipefail

REMOTE_DIR=$1
LOCAL_REV=$2
LOG_SERVICE=$3
LOG_LINES=$4
ERRORS_ONLY=$5
SINCE=$6

cd "$REMOTE_DIR"

echo "=== [1/5] Git 版本与子模块对齐 ==="
REMOTE_REV=$(git rev-parse HEAD)
REMOTE_BRANCH=$(git rev-parse --abbrev-ref HEAD)
echo "远端分支 : $REMOTE_BRANCH"
echo "远端 HEAD: ${REMOTE_REV:0:12} ($(git log -1 --format='%ci | %s'))"
echo "本地 HEAD: ${LOCAL_REV:0:12}"
if [[ "$LOCAL_REV" != "unknown" ]]; then
    if [[ "$REMOTE_REV" == "$LOCAL_REV" ]]; then
        echo "版本对齐 : 一致 (IN SYNC)"
    else
        echo "版本对齐 : 存在差异 (远端 ${REMOTE_REV:0:12} != 本地 ${LOCAL_REV:0:12})"
    fi
fi
server_paths=(. ':(exclude,literal)clients/sanctuary')
dirty=$(git status --short -uno -- "${server_paths[@]}")
if [[ -n "$dirty" ]]; then
    echo "远端已跟踪改动:"
    printf '%s\n' "$dirty"
else
    echo "远端工作树: 干净 (无已跟踪改动)"
fi
git submodule status --recursive -- "${server_paths[@]}"

echo ""
echo "=== [2/5] 容器运行状态 ==="
docker ps -a --filter 'name=hakimi-' --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'

echo ""
echo "=== [3/5] HTTP /healthz 健康探针 ==="
if bot_resp=$(curl --noproxy '*' --max-time 5 -fsS http://127.0.0.1:12141/healthz 2>&1); then
    echo "  hakimi-bot   (12141): OK -> $bot_resp"
else
    echo "  hakimi-bot   (12141): FAIL -> $bot_resp"
fi
if admin_resp=$(curl --noproxy '*' --max-time 5 -fsS http://127.0.0.1:12143/healthz 2>&1); then
    echo "  hakimi-admin (12143): OK -> $admin_resp"
else
    echo "  hakimi-admin (12143): FAIL -> $admin_resp"
fi
vgw_running=$(docker ps --filter 'name=hakimi-voice-gateway' --format '{{.Names}}' 2>/dev/null || true)
if [[ -n "$vgw_running" ]]; then
    if vgw_resp=$(curl --noproxy '*' --max-time 5 -fsS http://127.0.0.1:12145/healthz 2>&1); then
        echo "  voice-gw     (12145): OK -> $vgw_resp"
    else
        echo "  voice-gw     (12145): FAIL -> $vgw_resp"
    fi
fi

echo ""
echo "=== [4/5] 宿主机 Worker 与系统资源 ==="
if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files hakimi-colab-worker.service >/dev/null 2>&1; then
    worker_state=$(systemctl is-active hakimi-colab-worker.service 2>/dev/null || true)
    worker_since=$(systemctl show hakimi-colab-worker.service -p ActiveEnterTimestamp --value 2>/dev/null || true)
    echo "  hakimi-colab-worker.service: ${worker_state:-unknown} (since: ${worker_since:-n/a})"
fi
echo "[磁盘]"
df -h / | sed 's/^/  /'
if command -v free >/dev/null 2>&1; then
    echo "[内存]"
    free -h | sed 's/^/  /'
fi

if [[ "$LOG_LINES" -gt 0 ]]; then
    echo ""
    echo "=== [5/5] 日志检查 ($LOG_SERVICE, lines=$LOG_LINES, errors_only=$ERRORS_ONLY, since=${SINCE:-all}) ==="
    if [[ "$LOG_SERVICE" == "worker" ]]; then
        if command -v journalctl >/dev/null 2>&1; then
            jargs=(-u hakimi-colab-worker.service --no-pager)
            if [[ -n "$SINCE" ]]; then
                jargs+=(--since "-${SINCE}")
            fi
            if [[ "$ERRORS_ONLY" -eq 1 ]]; then
                journalctl "${jargs[@]}" -n 300 | grep -E 'ERROR|CRITICAL|Traceback|WARNING' | tail -n "$LOG_LINES" || echo "(近期无匹配错误/警告)"
            else
                journalctl "${jargs[@]}" -n "$LOG_LINES" || true
            fi
        else
            echo "(宿主机无 journalctl)"
        fi
    else
        cid=$(docker ps -aq --filter "label=com.docker.compose.service=${LOG_SERVICE}" | awk 'NR==1{print}')
        if [[ -z "$cid" ]]; then
            echo "(未找到运行中的服务容器: $LOG_SERVICE)"
        else
            dargs=(logs)
            if [[ -n "$SINCE" ]]; then
                dargs+=(--since "$SINCE")
            fi
            if [[ "$ERRORS_ONLY" -eq 1 ]]; then
                docker "${dargs[@]}" --tail 300 "$cid" 2>&1 | grep -E 'ERROR|CRITICAL|Traceback|WARNING' | tail -n "$LOG_LINES" || echo "(近期无匹配错误/警告)"
            else
                docker "${dargs[@]}" --tail "$LOG_LINES" "$cid" 2>&1 || true
            fi
        fi
    fi
fi
REMOTE_STATUS_EOF
}

# ---------------------------------------------------------------------------
# Subcommand: rollback (single SSH rollback to :rollback tags)
# ---------------------------------------------------------------------------

cmd_rollback() {
    local plugins_csv=""
    if [[ ${#PLUGIN_TARGETS[@]} -gt 0 ]]; then
        plugins_csv=$(join_by_comma "${PLUGIN_TARGETS[@]}")
    fi

    step "单次 SSH 回滚至 :rollback 镜像 ($REMOTE_HOST:$REMOTE_DIR)"
    info "回滚目标："
    info "  主服务回滚 : ${PROD_MODE:-无}"
    info "  插件回滚   : ${plugins_csv:-无}"

    if [[ $DRY_RUN -eq 1 ]]; then
        ok "[DRY-RUN] 预演完成，未建立 SSH 连接，未执行回滚。"
        return 0
    fi

    build_ssh_cmd
    build_remote_bash_cmd \
        "$REMOTE_DIR" \
        "$PROD_MODE" \
        "$plugins_csv"
    "${SSH_CMD[@]}" "${REMOTE_BASH_ARGS[@]}" <<'REMOTE_ROLLBACK_EOF'
set -euo pipefail

REMOTE_DIR=$1
PROD_MODE=$2
PLUGINS_CSV=$3

cd "$REMOTE_DIR"

compose_core=(docker compose -f compose.yaml -f compose.roaming-oauth.yaml)
compose_plugins=(docker compose -f compose.yaml -f compose.roaming-oauth.yaml -f compose.plugins.yaml)

prod_services=()
case "$PROD_MODE" in
    "") ;;
    engine) prod_services=(hakimi-bot) ;;
    admin)  prod_services=(hakimi-admin) ;;
    all)    prod_services=(hakimi-bot hakimi-admin) ;;
    *) echo "ERROR: 无效主服务回滚模式: $PROD_MODE" >&2; exit 2 ;;
esac

plugin_services=()
plugin_repos=()
add_unique_plugin_svc() {
    local svc=$1 ex
    for ex in "${plugin_services[@]+"${plugin_services[@]}"}"; do
        [[ "$ex" == "$svc" ]] && return 0
    done
    plugin_services+=("$svc")
}
add_unique_plugin_repo() {
    local repo=$1 ex
    for ex in "${plugin_repos[@]+"${plugin_repos[@]}"}"; do
        [[ "$ex" == "$repo" ]] && return 0
    done
    plugin_repos+=("$repo")
}

if [[ -n "$PLUGINS_CSV" ]]; then
    IFS=',' read -r -a raw_plugins <<<"$PLUGINS_CSV"
    for t in "${raw_plugins[@]}"; do
        case "$t" in
            all)
                for s in hakimi-plugin-weather hakimi-plugin-minecraft hakimi-plugin-bilibili hakimi-plugin-web-tools hakimi-plugin-doc-render hakimi-plugin-song-finder hakimi-plugin-telegram; do
                    add_unique_plugin_svc "$s"
                done
                ;;
            wave3)
                for s in hakimi-plugin-web-tools hakimi-plugin-doc-render hakimi-plugin-song-finder; do
                    add_unique_plugin_svc "$s"
                done
                ;;
            weather)     add_unique_plugin_svc hakimi-plugin-weather ;;
            minecraft)   add_unique_plugin_svc hakimi-plugin-minecraft ;;
            bilibili)    add_unique_plugin_svc hakimi-plugin-bilibili ;;
            web_tools)   add_unique_plugin_svc hakimi-plugin-web-tools ;;
            doc_render)  add_unique_plugin_svc hakimi-plugin-doc-render ;;
            song_finder) add_unique_plugin_svc hakimi-plugin-song-finder ;;
            telegram)    add_unique_plugin_svc hakimi-plugin-telegram ;;
            *) echo "ERROR: 未知插件回滚目标: $t" >&2; exit 2 ;;
        esac
    done
    for svc in "${plugin_services[@]}"; do
        case "$svc" in
            hakimi-plugin-doc-render)  add_unique_plugin_repo hakimi-plugin-doc-render ;;
            hakimi-plugin-song-finder) add_unique_plugin_repo hakimi-plugin-song-finder ;;
            *)                         add_unique_plugin_repo hakimi-plugin-common ;;
        esac
    done
fi

echo "=== [1/3] 校验 :rollback 镜像是否存在 ==="
for svc in "${prod_services[@]+"${prod_services[@]}"}"; do
    img="hakimi-surf-$svc:rollback"
    if ! docker image inspect "$img" >/dev/null 2>&1; then
        echo "ERROR: 找不到回滚镜像 $img" >&2
        exit 1
    fi
    echo "  已找到 $img"
done
for repo in "${plugin_repos[@]+"${plugin_repos[@]}"}"; do
    img="${repo}:rollback"
    if ! docker image inspect "$img" >/dev/null 2>&1; then
        echo "ERROR: 找不到回滚镜像 $img" >&2
        exit 1
    fi
    echo "  已找到 $img"
done

echo ""
echo "=== [2/3] 恢复 :latest 并重启受影响容器 ==="
for svc in "${prod_services[@]+"${prod_services[@]}"}"; do
    docker tag "hakimi-surf-$svc:rollback" "hakimi-surf-$svc:latest"
    "${compose_core[@]}" up -d --no-deps --no-build --force-recreate --wait --wait-timeout 90 "$svc"
    echo "  已回滚 $svc"
done
for repo in "${plugin_repos[@]+"${plugin_repos[@]}"}"; do
    docker tag "${repo}:rollback" "${repo}:latest"
done
if [[ ${#plugin_services[@]} -gt 0 ]]; then
    "${compose_plugins[@]}" up -d --no-deps --no-build --force-recreate --wait --wait-timeout 60 "${plugin_services[@]}"
    echo "  已回滚插件: ${plugin_services[*]}"
fi

echo ""
echo "=== [3/3] 回滚后健康验收 ==="
docker ps -a --filter 'name=hakimi-' --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'
for svc in "${prod_services[@]+"${prod_services[@]}"}"; do
    port=12141
    [[ "$svc" == "hakimi-admin" ]] && port=12143
    resp=$(curl --noproxy '*' --max-time 5 -fsS "http://127.0.0.1:$port/healthz")
    echo "  $svc ($port): OK -> $resp"
done
echo "ROLLBACK_VERIFIED_OK"
REMOTE_ROLLBACK_EOF
    ok "回滚与健康验收已完成"
}

# ---------------------------------------------------------------------------
# Argument parsing & dispatch
# ---------------------------------------------------------------------------

main() {
    if [[ $# -eq 0 ]]; then
        usage
        exit 0
    fi

    local cmd=""
    local positional=()

    while [[ $# -gt 0 ]]; do
        case "$1" in
            -h|--help)
                usage
                exit 0
                ;;
            --host)
                [[ $# -ge 2 ]] || usage_err "--host 需要参数"
                REMOTE_HOST=$2
                shift 2
                ;;
            --remote-dir)
                [[ $# -ge 2 ]] || usage_err "--remote-dir 需要参数"
                REMOTE_DIR=$2
                shift 2
                ;;
            --branch)
                [[ $# -ge 2 ]] || usage_err "--branch 需要参数"
                BRANCH=$2
                shift 2
                ;;
            -n|--dry-run)
                DRY_RUN=1
                shift
                ;;
            --fast)
                CHECK_MODE="fast"
                shift
                ;;
            --full)
                CHECK_MODE="full"
                shift
                ;;
            --tests)
                [[ $# -ge 2 ]] || usage_err "--tests 需要测试路径参数"
                if [[ -z "$2" || "$2" == ,* || "$2" == *, || "$2" == *,,* ]]; then
                    usage_err "--tests 列表格式无效或含空项: $2"
                fi
                CHECK_MODE="targeted"
                local -a test_items=()
                local t
                IFS=',' read -r -a test_items <<<"$2"
                for t in "${test_items[@]}"; do
                    [[ -n "$t" ]] || usage_err "--tests 参数不能为空"
                    CHECK_TESTS+=("$t")
                done
                shift 2
                ;;
            --durable)
                CHECK_DURABLE=1
                shift
                ;;
            --skip-admin)
                CHECK_SKIP_ADMIN=1
                shift
                ;;
            --skip-check)
                SHIP_SKIP_CHECK=1
                shift
                ;;
            --skip-pull)
                SKIP_PULL=1
                shift
                ;;
            --no-rev-check)
                NO_REV_CHECK=1
                shift
                ;;
            --daemon-reload)
                DAEMON_RELOAD=1
                shift
                ;;
            --logs)
                [[ $# -ge 2 ]] || usage_err "--logs 需要行数参数"
                validate_uint "--logs" "$2"
                LOG_LINES=$2
                STATUS_LOG_LINES=$2
                shift 2
                ;;
            --service)
                [[ $# -ge 2 ]] || usage_err "--service 需要服务名参数"
                STATUS_SERVICE=$(canonical_status_service "$2")
                shift 2
                ;;
            --errors-only)
                STATUS_ERRORS_ONLY=1
                shift
                ;;
            --since)
                [[ $# -ge 2 ]] || usage_err "--since 需要时长参数（如 15m）"
                validate_since "$2"
                STATUS_SINCE=$2
                shift 2
                ;;
            --)
                shift
                while [[ $# -gt 0 ]]; do
                    positional+=("$1")
                    shift
                done
                ;;
            -*)
                usage_err "未知选项: $1"
                ;;
            *)
                if [[ -z "$cmd" ]]; then
                    cmd=$1
                else
                    positional+=("$1")
                fi
                shift
                ;;
        esac
    done

    validate_branch "$BRANCH"
    validate_host "$REMOTE_HOST"
    [[ -n "$REMOTE_DIR" ]] || usage_err "--remote-dir 不能为空"

    if [[ -z "$cmd" ]]; then
        usage_err "缺少子命令（check / push / deploy / ship / status / rollback）"
    fi

    case "$cmd" in
        check)
            if [[ ${#positional[@]} -gt 0 ]]; then
                usage_err "check 不接受位置参数（定向测试请使用 --tests <path>）：${positional[*]}"
            fi
            cmd_check
            ;;
        push)
            if [[ ${#positional[@]} -gt 0 ]]; then
                usage_err "push 不接受位置参数：${positional[*]}"
            fi
            cmd_push
            ;;
        deploy)
            parse_deploy_targets 1 "${positional[@]+"${positional[@]}"}"
            cmd_deploy
            ;;
        ship)
            parse_deploy_targets 1 "${positional[@]+"${positional[@]}"}"
            if [[ $SHIP_SKIP_CHECK -eq 0 ]]; then
                if [[ $DRY_RUN -eq 1 ]]; then
                    step "[DRY-RUN] 跳过实际运行本地 check (mode=$CHECK_MODE, durable=$CHECK_DURABLE)"
                else
                    cmd_check
                fi
            else
                info "已指定 --skip-check，跳过本地门禁检查"
            fi
            cmd_push
            cmd_deploy
            ;;
        status|inspect)
            if [[ ${#positional[@]} -gt 0 ]]; then
                usage_err "$cmd 不接受位置参数（查看指定服务日志请使用 --service NAME）：${positional[*]}"
            fi
            cmd_status
            ;;
        rollback)
            parse_deploy_targets 0 "${positional[@]+"${positional[@]}"}"
            cmd_rollback
            ;;
        *)
            usage_err "未知子命令: ${cmd}（允许值: check, push, deploy, ship, status, inspect, rollback）"
            ;;
    esac
}

main "$@"
