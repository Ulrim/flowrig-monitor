#!/bin/bash
# 프로그램 자동 갱신. flowrig-update.timer가 주기적으로 root로 실행한다.
#
#   update.sh             자동: 설정에서 자동 갱신이 꺼져 있으면 새 판이 있는지만 확인한다
#   update.sh --force     화면의 "지금 갱신"에서 실행: 꺼져 있어도, 전에 실패한 판이어도 갱신한다
#   update.sh --rollback  관리자용: 바로 앞 판으로 되돌린다
#
# 출시된 판만 설치한다: 저장소의 태그 가운데 vX.Y.Z 꼴이고 번호가 가장 높은 것.
# 브랜치에 올라간 작업 중인 내용은 설치하지 않는다. 태그가 하나도 없으면 아무것도 바꾸지 않는다.
# 지금 판보다 옛 판으로는 내리지 않는다(--force도). 태그 없이 설치한 판은 판 번호로, 번호가 같으면
# 저장소의 커밋 순서로 견준다. 일부러 옛 판을 쓰려면 --rollback이나 그 판의 install.sh를 쓴다.
#
# 새 판은 옆 폴더(/opt/flowrig-releases/…)에 파이썬 환경까지 다 만든 뒤 /opt/flowrig 링크를
# 한 번에 바꾼다. 그래서 받는 중·설치 중에 전원이 나가도 쓰던 판은 그대로다.
# 시험 중이거나 펌프가 꺼진 것이 확인되지 않으면 갱신하지 않는다. 바꾼 뒤 프로그램이 응답하지 않으면 이전 판으로 되돌리고,
# 그 판은 기억해 두었다가 자동으로는 다시 시도하지 않는다.
# 설정(/etc/flowrig)과 데이터(/var/lib/flowrig)는 건드리지 않는다.
set -uo pipefail
umask 022

MODE="${1:-auto}"
APP="${FLOWRIG_APP:-/opt/flowrig}"
RELEASES="${FLOWRIG_RELEASES:-/opt/flowrig-releases}"
ETC="${FLOWRIG_ETC:-/etc/flowrig}"
STATE="${FLOWRIG_STATE:-/var/lib/flowrig}"
WORK="${FLOWRIG_UPDATE_WORK:-/var/cache/flowrig-update}"
STATUS="$STATE/update_status.json"
DEFAULT_REPO="https://github.com/ulrim/flowrig-monitor.git"
PY="$APP/.venv/bin/python"
HEALTH_TRIES="${FLOWRIG_HEALTH_TRIES:-60}"   # 새 판이 응답하기를 기다리는 횟수(1초 간격)
RETRY_AFTER_S=86400                           # 꾸러미를 받지 못했을 때 다시 시도하기까지
ALLOW_LOCAL_REPO=0                            # 시험에서만 1 (https가 아닌 저장소 허용)
export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_GLOBAL=/dev/null

# 함께 쓰는 함수는 이 스크립트와 같은 판 폴더에서 읽는다(root 소유)
# shellcheck source=deploy/lib.sh
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/lib.sh"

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
test_running() {   # 시험 중(중단된 채 남은 시험 포함)이거나 펌프가 켜져 있는가. 프로그램이 응답하지 않으면 없다고 본다
    BUSY=$(curl -fs -m 5 "$(server_url)/api/status" 2>/dev/null | busy_kind "$PY")
    [ -n "$BUSY" ]
}
restart_service() { systemctl restart flowrig.service; }
health_ok() {   # health_ok <새 판 커밋>: 새 판의 프로그램이 응답하는가 (꺼지는 중인 옛 프로그램의 응답에 속지 않는다)
    local url; url="$(server_url)/api/status"
    for _ in $(seq 1 "$HEALTH_TRIES"); do
        curl -fs -m 3 "$url" 2>/dev/null \
            | "$PY" -c 'import json, sys; sys.exit(0 if json.load(sys.stdin).get("build") == sys.argv[1] else 1)' "$1" 2>/dev/null \
            && return 0
        sleep 1
    done
    return 1
}
apply_system_files() {   # apply_system_files <판 폴더>: 그 판의 서비스 등록·권한 규칙을 장치에 맞춘다
    local user
    [ -x "$1/deploy/system-files.sh" ] || return 0   # 옛 판에는 없다
    user=$(sed -n 's/^User=//p' "${FLOWRIG_SYSROOT:-}/etc/systemd/system/flowrig.service" 2>/dev/null | head -n 1)
    [ -n "$user" ] || return 0
    "$1/deploy/system-files.sh" "$1" "$user"
}
BUSY=""   # test_running이 채운다: test | pump
wait_text() {   # 무엇이 끝나야 하는가 (안내글의 앞부분)
    if [ "$BUSY" = pump ]; then echo "펌프를 끈 뒤에"; else echo "시험이 끝난 뒤에"; fi
}
# install_deps, own_root 등은 lib.sh에 있다
# shellcheck disable=SC1090
[ -n "${FLOWRIG_UPDATE_HOOKS:-}" ] && . "$FLOWRIG_UPDATE_HOOKS"
# -------------------------------------------------------------------------------

# 저장소 주소는 root만 고칠 수 있는 파일에서 읽는다(실행하지 않고 글자로만 읽는다)
REPO="$DEFAULT_REPO"
if trusted_file "$ETC/update.conf"; then
    line=$(grep -m1 '^REPO=' "$ETC/update.conf" || true)
    [ -n "$line" ] && REPO="${line#REPO=}"
elif [ -e "$ETC/update.conf" ]; then
    echo "※ $ETC/update.conf 가 root 소유가 아니어서 쓰지 않습니다(기본 저장소 사용)" >&2
fi

git_net() {   # git_net <제한 시간(초)> <git 인자>...: 망이 멈춰도 끝없이 기다리지 않는다
    local limit="$1"; shift
    timeout "$limit" git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30 "$@"
}

# 결과를 화면(설정 > 시스템 > 프로그램 업데이트)이 읽을 파일에 남긴다.
# 임시 파일은 root만 쓰는 폴더에 만들고 이름 바꾸기로 옮긴다: 서비스 사용자가
# 데이터 폴더에 링크를 놓아도 그 링크를 따라가 다른 파일을 덮어쓰지 않는다.
report() {   # report <결과> <안내글> [새 판 태그]
    local tmp="$WORK/status.tmp"
    rm -f "$tmp"
    if printf '{"checked_at": "%s", "result": "%s", "message": "%s", "version": "%s", "available": "%s"}\n' \
        "$(date -Iseconds)" "$1" "$2" "$(current_version)" "${3:-}" > "$tmp"; then
        mkdir -p "$STATE" 2>/dev/null || true
        mv -T "$tmp" "$STATUS" 2>/dev/null || rm -f "$tmp"
    fi
    echo "[$1] $2"
}

# --- 실패한 판 기억 ---------------------------------------------------------------
# $WORK/failed: "<커밋> <bad|deps> <때(초)>"
#   bad : 바꿔 봤더니 응답하지 않아 되돌린 판. 자동으로는 다시 시도하지 않는다(--force만)
#   deps: 꾸러미를 받지 못한 판(망 문제일 수 있다). 하루 뒤에 다시 시도한다
remember_failure() { echo "$1 $2 $(date +%s)" > "$WORK/failed"; }
forget_failure() { rm -f "$WORK/failed"; }
failure_kind() {   # failure_kind <커밋>: 이 판을 지금 자동으로 시도하면 안 되는 까닭(없으면 빈 값)
    local rev kind at now
    [ -f "$WORK/failed" ] || return 0
    read -r rev kind at < "$WORK/failed" || return 0
    [ "$rev" = "$1" ] || return 0
    if [ "$kind" = deps ]; then
        now=$(date +%s)
        # 시계가 뒤로 갔으면(시계 전지 없음) 기다린 것으로 본다
        { [ "$now" -ge "$at" ] && [ $((now - at)) -lt "$RETRY_AFTER_S" ]; } 2>/dev/null || return 0
    fi
    echo "$kind"
}

# --- 출시된 판 찾기 ---------------------------------------------------------------
find_release() {   # 출력: "<태그> <커밋>" (태그가 없으면 빈 값). 저장소에 닿지 못하면 1
    local out
    out=$(git_net 60 ls-remote --tags "$REPO" 'v*' 2>/dev/null) || return 1
    # 주석 태그는 '^{}' 줄이 실제 커밋이다. vX.Y.Z 꼴만 고른다(v1.0.0-rc1 같은 시험판 제외)
    printf '%s\n' "$out" | awk '
        { name = $2; sub("^refs/tags/", "", name); peeled = sub(/\^\{\}$/, "", name) }
        name ~ /^v[0-9]+\.[0-9]+\.[0-9]+$/ { if (peeled || !(name in rev)) rev[name] = $1 }
        END { for (n in rev) print n, rev[n] }' | sort -k1,1V | tail -n 1
}
compare_release() {   # compare_release <태그> <커밋>: 태그 없이 설치한 지금 판에 견준 출시 판. 저장소에 닿지 못하면 1
    # 출력: newer(출시 판이 더 새 판) | older(지금 판이 더 새 판) | unknown(알 수 없음)
    local tag="$1" remote="$2" num rev history="$WORK/history.git" released built
    num=$(program_version "$APP"); rev=$(current_version)
    if [ -n "$num" ] && version_newer "$tag" "$num"; then echo newer; return 0; fi
    if [ -n "$num" ] && version_newer "$num" "$tag"; then echo older; return 0; fi
    # 번호가 같다(또는 번호를 모른다): 커밋 순서를 본다. 파일 내용 없이 커밋 목록만 받는다
    # (grep -q는 먼저 끝나 pipefail에 걸리므로 -c로 끝까지 읽는다)
    rm -rf "$history"
    git_net 300 clone --quiet --bare --filter=tree:0 --single-branch --branch "$tag" -- "$REPO" "$history" 2>/dev/null \
        || { rm -rf "$history"; return 1; }
    if git -C "$history" rev-list "$remote" 2>/dev/null | grep -cxF -- "${rev:--}" > /dev/null; then
        echo newer   # 지금 판에 커밋을 더해 만든 판이다
    else
        released=$(git -C "$history" log -1 --format=%ct "$remote" 2>/dev/null)
        built=""
        # 지금 판의 커밋이 다른 가지에 있으면 그것도 받아 본다
        if [[ "$rev" =~ ^[0-9a-f]{40,64}$ ]] \
            && git_net 300 -C "$history" fetch --quiet --filter=tree:0 origin "$rev" 2>/dev/null; then
            if git -C "$history" rev-list "$rev" 2>/dev/null | grep -cxF -- "$remote" > /dev/null; then
                rm -rf "$history"; echo older; return 0   # 출시 판에 커밋을 더한 것이 지금 판이다
            fi
            built=$(git -C "$history" log -1 --format=%ct "$rev" 2>/dev/null)   # 갈라진 가지: 커밋한 때로 견준다
        fi
        if [ -n "$released" ] && [ -n "$built" ]; then
            if [ "$released" -gt "$built" ]; then echo newer; else echo older; fi
        else
            # 저장소에 없는 커밋(올리지 않은 내용, 압축 파일로 받은 것): 설치한 뒤에 나온 출시 판만 새 판이 확실하다
            built=$(date -d "$(version_field "$APP" 2)" +%s 2>/dev/null) || built=""
            if [ -n "$released" ] && [ -n "$built" ] && [ "$released" -gt "$built" ]; then echo newer; else echo unknown; fi
        fi
    fi
    rm -rf "$history"
}
verify_signature() {   # verify_signature <받은 폴더> <태그>: 공개키 파일이 있을 때만 태그 서명을 확인한다
    local key="$ETC/release.pub" signers="$WORK/allowed_signers"
    [ -e "$key" ] || return 0
    if ! trusted_file "$key"; then
        echo "※ $key 가 root 소유가 아니어서 서명 확인에 쓰지 않습니다" >&2
        return 0
    fi
    awk '$1 !~ /^#/ && NF >= 2 { print "flowrig-release namespaces=\"git\" " $1 " " $2 }' "$key" > "$signers"
    git -C "$1" -c gpg.ssh.allowedSignersFile="$signers" verify-tag "$2" > /dev/null 2>&1
}

# --- 되돌리기·마무리 -------------------------------------------------------------
NEW=""; PREVIOUS=""; SWITCHED=0; TARGET_REV=""; TARGET_TAG=""

rollback() {   # rollback <안내글>: 링크를 이전 판으로 돌리고 다시 시작한다
    remember_failure "$TARGET_REV" bad
    if [ -n "$PREVIOUS" ] && [ -f "$PREVIOUS/VERSION" ] && switch_to "$PREVIOUS"; then
        apply_system_files "$PREVIOUS" || true
        restart_service 8>&- || true
        rm -rf "$NEW"
        rm -f "$WORK/pending"
        SWITCHED=0; NEW=""
        report rolled_back "$1" "$TARGET_TAG"
    else
        # 되돌릴 판이 없다(있을 수 없는 경우지만 거짓으로 '되돌렸다'고 하지 않는다)
        rm -f "$WORK/pending"
        SWITCHED=0; NEW=""
        report failed "새 판이 응답하지 않는데 되돌릴 이전 판이 없습니다. 관리자에게 알리세요." "$TARGET_TAG"
    fi
}
discard_staging() {   # 아직 바꾸지 않은 새 판 폴더를 치운다. 쓰던 판과 서비스는 건드리지 않는다
    if [ -n "$NEW" ]; then rm -rf "$NEW"; fi
    rm -f "$WORK/pending"
    rm -rf "$WORK/src"
    NEW=""
}
finish() {   # 새 판이 응답했다: 표식을 지우고 옛 폴더를 정리한다
    rm -f "$WORK/pending"
    forget_failure
    if [ -n "$PREVIOUS" ] && [ -d "$PREVIOUS" ]; then remember_previous "$PREVIOUS"; fi
    prune_releases "$(current_release)" "$PREVIOUS"
    rm -rf "$WORK/src" "$APP.prev"   # $APP.prev: 옛 방식이 남긴 보관 폴더
    report updated "$1"
}
on_signal() {   # 시간 제한(systemd)이나 종료 신호로 끊겼을 때
    trap '' TERM INT HUP
    if [ "$SWITCHED" = 1 ]; then
        rollback "갱신이 도중에 끊겨 이전 판으로 되돌렸습니다."
    elif [ -n "$NEW" ]; then
        discard_staging
        report failed "갱신이 도중에 끊겼습니다. 쓰던 판은 그대로입니다. 다음에 다시 시도합니다." "$TARGET_TAG"
    fi
    exit 0
}

# 지난번 갱신이 끊긴 채 남았으면(전원 차단 등) 먼저 바로잡는다. 0: 계속 진행, 1: 이번에는 여기서 끝
repair_interrupted() {
    local cur new prev rev tag
    # 옛 구조에서 옮기던 중 끊긴 자국
    if [ -L "$APP.new" ]; then
        if [ -e "$APP" ]; then rm -f "$APP.new"; else mv -T "$APP.new" "$APP"; fi
    fi
    if [ -f "$WORK/pending" ]; then
        read -r new prev rev tag < "$WORK/pending" || true
        if [ -d "$APP.new" ] && [ ! -L "$APP.new" ] && [ -L "$APP" ] && [ -n "${prev:-}" ] && [ ! -e "$prev" ]; then
            mv -T "$APP.new" "$prev"
        fi
        cur=$(current_release)
        if [ -n "${new:-}" ] && [ "$cur" = "$new" ]; then
            # 링크는 새 판으로 바뀌었는데 응답 확인을 마치지 못했다
            NEW="$new"; PREVIOUS="${prev:-}"; TARGET_REV="${rev:-}"; TARGET_TAG="${tag:-}"; SWITCHED=1
            if test_running; then
                report available "갱신을 마무리하지 못했습니다. $(wait_text) 마무리합니다." "$TARGET_TAG"
                return 1
            fi
            apply_system_files "$NEW" || true
            # 전원이 나갔다 켜진 경우 프로그램은 이미 새 판으로 떠 있다: 그러면 다시 시작하지 않는다
            if HEALTH_TRIES=1 health_ok "$TARGET_REV"; then
                finish "끊겼던 갱신을 마무리했습니다."
                SWITCHED=0; NEW=""
                return 1
            fi
            restart_service 8>&- || true
            if health_ok "$TARGET_REV"; then
                finish "끊겼던 갱신을 마무리했습니다."
            else
                rollback "끊겼던 갱신을 확인해 보니 새 판이 응답하지 않아 이전 판으로 되돌렸습니다."
            fi
            SWITCHED=0; NEW=""
            return 1
        fi
        # 링크를 바꾸기 전에 끊겼다: 만들다 만 폴더만 치우면 된다
        rm -f "$WORK/pending"
    fi
    if [ -d "$APP.new" ] && [ ! -L "$APP.new" ] && [ -L "$APP" ]; then
        mv -T "$APP.new" "$RELEASES/legacy-$(date +%Y%m%d%H%M%S)"
    fi
    # 만들다 만 판 폴더를 치운다(지금 판과 바로 앞 판만 남긴다)
    cur=$(current_release)
    if [ -n "$cur" ]; then prune_releases "$cur" "$(previous_release)"; fi
    return 0
}

do_rollback() {   # 관리자용: 바로 앞 판으로
    local prev cur
    cur=$(current_release); prev=$(previous_release)
    if [ -z "$prev" ]; then
        report failed "되돌릴 이전 판이 없습니다."
        return 0
    fi
    if test_running; then
        report failed "지금은 되돌리지 않습니다. $(wait_text) 다시 하세요."
        return 0
    fi
    TARGET_REV=$(current_version); TARGET_TAG=$(current_tag)
    switch_to "$prev" || { report failed "이전 판으로 바꾸지 못했습니다."; return 0; }
    apply_system_files "$prev" || true
    restart_service 8>&- || true
    remember_previous "$cur"
    # 되돌린 판을 자동 갱신이 곧바로 다시 깔지 않게 기억해 둔다(다시 깔려면 "지금 갱신")
    remember_failure "$TARGET_REV" bad
    report rolled_back "관리자가 이전 판으로 되돌렸습니다."
}

main() {
    mkdir -p "$WORK" "$RELEASES" || return 1
    chmod 700 "$WORK" || return 1   # 임시 파일을 두는 곳: root만 쓴다
    exec 8>"$WORK/lock"
    flock -n 8 || { echo "이미 갱신 중입니다"; return 0; }
    trap on_signal TERM INT HUP

    repair_interrupted || return 0
    if [ "$MODE" = "--rollback" ]; then do_rollback; return 0; fi

    case "$REPO" in
        https://*) ;;
        *) if [ "$ALLOW_LOCAL_REPO" != 1 ]; then
               report failed "갱신 저장소 주소가 올바르지 않습니다(https 주소만 됩니다). 관리자에게 알리세요."
               return 0
           fi ;;
    esac

    local found tag remote local_rev local_tag kind order num
    if ! found=$(find_release); then
        report failed "갱신 서버에 연결하지 못했습니다. 인터넷을 확인하세요."
        return 0
    fi
    if [ -z "$found" ]; then
        report up_to_date "출시된 판이 없습니다."
        return 0
    fi
    tag=${found%% *}; remote=${found##* }
    local_rev=$(current_version); local_tag=$(current_tag)
    # 같은 판이거나, 지금 판이 더 높은 번호이면(낮은 판으로 내리지 않는다) 그대로 둔다
    if [ "$remote" = "$local_rev" ] || { [ -n "$local_tag" ] && version_newer "$local_tag" "$tag"; }; then
        forget_failure
        report up_to_date "최신 판입니다."
        return 0
    fi
    # 태그 없이 설치한 판(시험판)이면 출시된 판이 정말 더 새 판일 때만 바꾼다
    if [ -z "$local_tag" ]; then
        if ! order=$(compare_release "$tag" "$remote"); then
            report failed "갱신 서버에 연결하지 못했습니다. 인터넷을 확인하세요."
            return 0
        fi
        num=$(program_version "$APP"); num="${num:+$num, }출시 태그 없음"
        if [ "$order" = older ]; then
            forget_failure
            report up_to_date "지금 판($num)이 출시된 판($tag)보다 새 판이라 바꾸지 않았습니다. 더 새 판이 출시되면 설치합니다."
            return 0
        elif [ "$order" != newer ]; then
            report failed "지금 판($num)과 출시된 판($tag) 가운데 어느 것이 새 판인지 알 수 없어 바꾸지 않았습니다. 관리자에게 알리세요."
            return 0
        fi
    fi
    TARGET_REV="$remote"; TARGET_TAG="$tag"
    if [ "$MODE" != "--force" ]; then
        kind=$(failure_kind "$remote")
        if [ "$kind" = bad ]; then
            report failed "새 판($tag)은 설치해 보니 동작하지 않아 이전 판을 쓰고 있습니다. 관리자에게 알리세요." "$tag"
            return 0
        elif [ "$kind" = deps ]; then
            report failed "새 판($tag)의 구성 요소를 받지 못했습니다. 하루 뒤에 다시 시도합니다." "$tag"
            return 0
        fi
        if ! auto_enabled; then
            report available "새 판($tag)이 있습니다. 자동 갱신이 꺼져 있어 설치하지 않았습니다." "$tag"
            return 0
        fi
    fi
    if test_running; then
        report available "새 판($tag)이 있습니다. $(wait_text) 설치합니다." "$tag"
        return 0
    fi

    # 1) 받기 -----------------------------------------------------------------
    report running "새 판($tag)을 받는 중입니다." "$tag"
    rm -rf "$WORK/src"
    if ! git_net 900 clone --quiet --depth 1 --branch "$tag" -- "$REPO" "$WORK/src" 2>/dev/null; then
        rm -rf "$WORK/src"
        report failed "새 판을 받지 못했습니다. 인터넷을 확인하세요." "$tag"
        return 0
    fi
    # 받은 것이 확인한 그 태그·그 커밋인지 본다
    if [ "$(git -C "$WORK/src" rev-parse HEAD 2>/dev/null)" != "$remote" ] \
        || [ "$(git -C "$WORK/src" rev-parse "refs/tags/$tag^{commit}" 2>/dev/null)" != "$remote" ]; then
        rm -rf "$WORK/src"
        report failed "받은 판이 출시된 판과 달라 설치하지 않았습니다. 다음에 다시 확인합니다." "$tag"
        return 0
    fi
    if ! verify_signature "$WORK/src" "$tag"; then
        rm -rf "$WORK/src"
        report failed "새 판($tag)의 서명을 확인하지 못해 설치하지 않았습니다. 관리자에게 알리세요." "$tag"
        return 0
    fi

    # 2) 옆 폴더에 새 판을 끝까지 만든다 (쓰던 판과 서비스는 건드리지 않는다) -------
    report running "새 판($tag)을 설치하는 중입니다." "$tag"
    PREVIOUS=$(current_release)
    NEW=$(new_release_dir "$tag" "$remote")
    if ! stage_source "$WORK/src" "$NEW"; then
        discard_staging
        report failed "새 판을 복사하지 못했습니다. 저장 공간을 확인하세요. 쓰던 판은 그대로입니다." "$tag"
        return 0
    fi
    if ! install_deps "$NEW" "$PREVIOUS"; then
        discard_staging
        remember_failure "$remote" deps
        report failed "새 판의 구성 요소를 설치하지 못했습니다. 쓰던 판은 그대로입니다. 인터넷을 확인하세요." "$tag"
        return 0
    fi
    write_version "$NEW" "$remote" "$tag" || { discard_staging; report failed "새 판을 준비하지 못했습니다. 저장 공간을 확인하세요." "$tag"; return 0; }
    sync
    # 만드는 사이에 시험이 시작됐거나 펌프를 켰으면 미룬다
    if test_running; then
        discard_staging
        report available "새 판($tag)이 있습니다. $(wait_text) 설치합니다." "$tag"
        return 0
    fi

    # 3) 바꾸기: 표식을 남기고 링크를 한 번에 바꾼다 ------------------------------
    if [ -z "$PREVIOUS" ]; then PREVIOUS="$RELEASES/legacy-$(date +%Y%m%d%H%M%S)"; fi   # 옛 구조의 폴더가 옮겨질 자리
    echo "$NEW $PREVIOUS $remote $tag" > "$WORK/pending"
    sync
    if ! switch_to "$NEW" "$PREVIOUS"; then
        discard_staging
        report failed "새 판으로 바꾸지 못했습니다. 쓰던 판은 그대로입니다." "$tag"
        return 0
    fi
    SWITCHED=1
    apply_system_files "$NEW" || true
    restart_service 8>&- || true   # 잠금 파일을 새 프로그램에 물려주지 않는다
    if ! health_ok "$remote"; then
        rollback "새 판($tag)이 응답하지 않아 이전 판으로 되돌렸습니다."
        return 0
    fi
    SWITCHED=0
    finish "새 판($tag)으로 갱신했습니다."
    NEW=""
}

main
