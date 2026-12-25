#!/bin/bash
# 프로그램 자동 갱신. flowrig-update.timer가 주기적으로 root로 실행한다.
#
#   update.sh           자동: 설정에서 자동 갱신이 꺼져 있으면 새 판이 있는지만 확인한다
#   update.sh --force   화면의 "지금 갱신"에서 실행: 꺼져 있어도 갱신한다
#
# 시험 중에는 갱신하지 않는다. 갱신한 뒤 프로그램이 응답하지 않으면 이전 판으로 되돌린다.
# 설정(/etc/flowrig)과 데이터(/var/lib/flowrig)는 건드리지 않는다.
set -uo pipefail

MODE="${1:-auto}"
APP="${FLOWRIG_APP:-/opt/flowrig}"
PREV="${FLOWRIG_PREV:-/opt/flowrig.prev}"
ETC="${FLOWRIG_ETC:-/etc/flowrig}"
STATE="${FLOWRIG_STATE:-/var/lib/flowrig}"
WORK="${FLOWRIG_UPDATE_WORK:-/var/cache/flowrig-update}"
STATUS="$STATE/update_status.json"
REPO="https://github.com/ulrim/flowrig-monitor.git"
# 저장소 주소는 root만 고칠 수 있는 파일에서 읽는다(실행하지 않고 글자로만 읽는다)
if [ -r "$ETC/update.conf" ]; then
    line=$(grep -m1 '^REPO=' "$ETC/update.conf" || true)
    [ -n "$line" ] && REPO="${line#REPO=}"
fi
PY="$APP/.venv/bin/python"

# --- 장치에 손대는 부분 (시험에서는 바꿔 끼운다) ---------------------------------
server_url() {
    local port
    port=$("$PY" -c 'import sys, yaml; print((yaml.safe_load(open(sys.argv[1])).get("server") or {}).get("port", 8080))' \
        "$ETC/config.yaml" 2>/dev/null) || port=8080
    echo "http://127.0.0.1:${port:-8080}"
}
auto_enabled() {   # 설정의 update.auto (없으면 켜짐)
    [ "$("$PY" -c 'import sys, yaml; print((yaml.safe_load(open(sys.argv[1])).get("update") or {}).get("auto", True))' \
        "$ETC/config.yaml" 2>/dev/null)" != "False" ]
}
test_running() {   # 진행 중이거나 중단된 채 남은 시험이 있는가. 프로그램이 응답하지 않으면 없다고 본다
    curl -fs -m 5 "$(server_url)/api/status" 2>/dev/null \
        | "$PY" -c 'import json, sys; d = json.load(sys.stdin); sys.exit(0 if d.get("test") or d.get("interrupted") else 1)' 2>/dev/null
}
install_deps() { "$APP/.venv/bin/pip" install --quiet "$APP"; }
restart_service() { systemctl restart flowrig.service; }
health_ok() {   # health_ok <새 판>: 새 판의 프로그램이 응답하는가 (꺼지는 중인 옛 프로그램의 응답에 속지 않는다)
    local url; url="$(server_url)/api/status"
    for _ in $(seq 1 60); do
        curl -fs -m 3 "$url" 2>/dev/null \
            | "$PY" -c 'import json, sys; sys.exit(0 if json.load(sys.stdin).get("build") == sys.argv[1] else 1)' "$1" 2>/dev/null \
            && return 0
        sleep 1
    done
    return 1
}
# shellcheck disable=SC1090
[ -n "${FLOWRIG_UPDATE_HOOKS:-}" ] && . "$FLOWRIG_UPDATE_HOOKS"
# -------------------------------------------------------------------------------

EXCLUDES=(--exclude '.git' --exclude '.venv' --exclude 'data' --exclude '__pycache__'
    --exclude '.pytest_cache' --exclude '.ruff_cache' --exclude 'config/config.yaml')

current_version() { cut -d' ' -f1 "$APP/VERSION" 2>/dev/null || true; }

# 결과를 화면(설정 > 프로그램 갱신)이 읽을 파일에 남긴다
report() {   # report <결과> <안내글> [새 판]
    local tmp="$STATUS.tmp"
    mkdir -p "$STATE"
    printf '{"checked_at": "%s", "result": "%s", "message": "%s", "version": "%s", "available": "%s"}\n' \
        "$(date -Iseconds)" "$1" "$2" "$(current_version)" "${3:-}" > "$tmp" && mv "$tmp" "$STATUS"
    chmod 644 "$STATUS" 2>/dev/null || true
    echo "[$1] $2"
}

rollback() {   # rollback <안내글>
    # -c: 시각·크기가 아니라 내용으로 견준다(같은 초에 바뀐 같은 크기 파일도 놓치지 않는다)
    rsync -ac --delete "$PREV"/ "$APP"/
    restart_service 8>&- || true
    report rolled_back "$1"
}

main() {
    mkdir -p "$WORK"
    exec 8>"$WORK/lock"
    flock -n 8 || { echo "이미 갱신 중입니다"; return 0; }

    local remote local_rev
    remote=$(git ls-remote "$REPO" HEAD 2>/dev/null | cut -f1)
    if [ -z "$remote" ]; then
        report failed "갱신 서버에 연결하지 못했습니다. 인터넷을 확인하세요."
        return 0
    fi
    local_rev=$(current_version)
    if [ "$remote" = "$local_rev" ]; then
        report up_to_date "최신 판입니다."
        return 0
    fi
    if [ "$MODE" != "--force" ] && ! auto_enabled; then
        report available "새 판이 있습니다. 자동 갱신이 꺼져 있어 설치하지 않았습니다." "$remote"
        return 0
    fi
    if test_running; then
        report available "새 판이 있습니다. 시험이 끝난 뒤에 설치합니다." "$remote"
        return 0
    fi

    report running "새 판을 받는 중입니다." "$remote"
    rm -rf "$WORK/src"
    if ! git clone --quiet --depth 1 "$REPO" "$WORK/src"; then
        report failed "새 판을 받지 못했습니다. 인터넷을 확인하세요." "$remote"
        return 0
    fi
    local rev; rev=$(git -C "$WORK/src" rev-parse HEAD)

    # 되돌릴 수 있게 지금 판을 통째로 남긴다(파이썬 환경 포함)
    if ! rsync -ac --delete "$APP"/ "$PREV"/; then
        report failed "이전 판을 보관하지 못해 갱신하지 않았습니다. 저장 공간을 확인하세요." "$remote"
        return 0
    fi
    # 받는 사이에 시험이 시작됐으면 미룬다
    if test_running; then
        report available "새 판이 있습니다. 시험이 끝난 뒤에 설치합니다." "$remote"
        return 0
    fi

    report running "새 판을 설치하는 중입니다." "$remote"
    if ! rsync -ac --delete "${EXCLUDES[@]}" --exclude 'VERSION' "$WORK/src"/ "$APP"/; then
        rollback "새 판을 복사하지 못해 이전 판으로 되돌렸습니다."
        return 0
    fi
    chmod +x "$APP"/deploy/*.sh "$APP"/tools/*.py 2>/dev/null || true
    echo "$rev $(date -Iseconds)" > "$APP/VERSION"
    if ! install_deps; then
        rollback "새 판의 구성 요소를 설치하지 못해 이전 판으로 되돌렸습니다."
        return 0
    fi
    restart_service 8>&- || true   # 잠금 파일을 새 프로그램에 물려주지 않는다
    if ! health_ok "$rev"; then
        rollback "새 판이 응답하지 않아 이전 판으로 되돌렸습니다."
        return 0
    fi
    rm -rf "$WORK/src"
    report updated "새 판으로 갱신했습니다."
}

main
