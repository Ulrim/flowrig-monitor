#!/bin/bash
# 수류 시험장치 모니터링 설치 (Raspberry Pi OS 64bit Bookworm 이상, 데스크톱 포함판)
#
#   sudo ./deploy/install.sh [--cloud=on|off] [--force]
#
# 여러 번 실행해도 된다. 기존 설정(/etc/flowrig/config.yaml)과 데이터(/var/lib/flowrig)는 건드리지 않는다.
# 새 판은 옆 폴더에 끝까지 만든 뒤 한 번에 바꾸므로, 도중에 실패하면 쓰던 판이 그대로 남는다.
#
# 고를 수 있는 것 (환경 변수 또는 인자)
#   --cloud=off | FLOWRIG_CLOUD=0   외부 저장(시험 기록을 인터넷 너머 저장소로 올리기)을 끈 채로 설정을 만든다.
#                                   기본은 켬. 설정 파일을 새로 만들 때만 적용된다(나중에는 화면의 설정 > 외부 저장).
#   --force     | FLOWRIG_FORCE=1   시험이 진행 중이어도 설치한다(시험이 '중단됨'으로 남는다).
#   FLOWRIG_USER=이름               화면에 로그인하는 사용자(기본: sudo를 실행한 사용자)
#   FLOWRIG_KOREAN=0                한국어·시간대 설정을 건너뛴다
#   FLOWRIG_APT=0                   꾸러미(apt) 설치를 건너뛴다(인터넷이 없을 때)
#   FLOWRIG_WHEELS=폴더             파이썬 꾸러미를 인터넷 대신 이 폴더의 바퀴(.whl) 파일로 설치한다
#
# 인터넷이 필요한 곳: 1단계(apt), 2단계(파이썬 꾸러미, 구성이 바뀌었을 때만). 나머지는 필요 없다.
set -euo pipefail
umask 022

CLOUD="${FLOWRIG_CLOUD:-1}"
FORCE="${FLOWRIG_FORCE:-0}"
for arg in "$@"; do
    case "$arg" in
        --cloud=on) CLOUD=1 ;;
        --cloud=off) CLOUD=0 ;;
        --force) FORCE=1 ;;
        -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "모르는 인자입니다: $arg  (--cloud=on|off, --force)" >&2; exit 1 ;;
    esac
done
[ "$CLOUD" = 0 ] || CLOUD=1

ROOT="${FLOWRIG_SYSROOT:-}"   # 시험에서는 가짜 루트 폴더
SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP="$ROOT/opt/flowrig"
RELEASES="$ROOT/opt/flowrig-releases"
ETC="$ROOT/etc/flowrig"
DATA="$ROOT/var/lib/flowrig"
WORK="$ROOT/var/cache/flowrig-update"
DATA_PATH="${DATA#"$ROOT"}"   # 설정 파일에 적을 경로
# shellcheck source=deploy/lib.sh
. "$SRC/deploy/lib.sh"

# --- 장치에 손대는 부분 (시험에서는 바꿔 끼운다) ---------------------------------
need_root() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "sudo로 실행하세요:  sudo $0" >&2
        exit 1
    fi
}
detect_user() {   # 화면에 로그인하는 사용자. 서비스도 이 사용자로 돌려야 USB에 CSV를 쓸 수 있다
    RUN_USER="${FLOWRIG_USER:-${SUDO_USER:-}}"
    if [ -z "$RUN_USER" ] || [ "$RUN_USER" = root ]; then
        RUN_USER="$(getent passwd 1000 | cut -d: -f1)"
    fi
    if [ -z "$RUN_USER" ] || ! getent passwd "$RUN_USER" > /dev/null; then
        echo "실행할 사용자를 찾지 못했습니다. FLOWRIG_USER=이름 sudo $0 으로 지정하세요." >&2
        exit 1
    fi
    RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
    RUN_GROUP="$(id -gn "$RUN_USER")"
}
chown_to() { chown "$@"; }
server_port() {   # 설정에 적힌 포트(읽지 못하면 8080)
    local py="$APP/.venv/bin/python" port=""
    if [ -x "$py" ] && [ -f "$ETC/config.yaml" ]; then
        port=$("$py" -c 'import sys, yaml; print((yaml.safe_load(open(sys.argv[1])).get("server") or {}).get("port", 8080))' \
            "$ETC/config.yaml" 2>/dev/null) || port=""
    fi
    case "$port" in ''|*[!0-9]*) port=8080 ;; esac
    echo "$port"
}
status_json() { curl -fs -m 5 "http://127.0.0.1:$(server_port)/api/status" 2>/dev/null; }
test_running() {   # 진행 중이거나 중단된 채 남은 시험이 있는가. 프로그램이 없거나 죽어 있으면 없다고 본다
    status_json | python3 -c 'import json, sys; d = json.load(sys.stdin); sys.exit(0 if d.get("test") or d.get("interrupted") else 1)' 2>/dev/null
}
wait_for_program() {   # wait_for_program <커밋> <초>: 새 판의 프로그램이 응답할 때까지 기다린다
    local i
    for ((i = 0; i < $2; i++)); do
        if status_json | python3 -c 'import json, sys; sys.exit(0 if json.load(sys.stdin).get("build") == sys.argv[1] else 1)' "$1" 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    return 1
}
# shellcheck disable=SC1090
[ -n "${FLOWRIG_INSTALL_HOOKS:-}" ] && . "$FLOWRIG_INSTALL_HOOKS"
# -------------------------------------------------------------------------------

# --- 진행 기록: 끝에 한눈에 보여 준다 ----------------------------------------------
DONE=()        # 끝난 단계
WARNINGS=()    # 확인이 필요한 것
STEP=""
step() {   # step <이름>: 앞 단계를 끝난 것으로 적고 새 단계를 시작한다
    [ -z "$STEP" ] || DONE+=("$STEP")
    STEP="$1"
    echo
    echo "== $1"
}
warn() { WARNINGS+=("$1"); echo "   ※ $1"; }
summary() {   # summary [종료 값]
    local code="${1:-$?}" line
    trap - EXIT
    if [ "$code" = 0 ] && [ -n "$STEP" ]; then DONE+=("$STEP"); STEP=""; fi
    echo
    echo "================ 설치 결과 ================"
    for line in "${DONE[@]+"${DONE[@]}"}"; do echo " ✔ $line"; done
    if [ "$code" != 0 ]; then
        echo " ✘ ${STEP:-준비} — 여기서 멈췄습니다. 위의 오류를 확인하세요."
        if [ "${SWITCHED:-0}" != 1 ]; then echo "   쓰던 판과 설정은 그대로입니다. 문제를 고친 뒤 같은 명령을 다시 실행하면 됩니다."; fi
    fi
    for line in "${CHECKS[@]+"${CHECKS[@]}"}"; do echo "$line"; done
    if [ "${#WARNINGS[@]}" -gt 0 ]; then
        echo
        echo "확인이 필요한 항목 ${#WARNINGS[@]}개:"
        for line in "${WARNINGS[@]}"; do echo " ※ $line"; done
    fi
    echo "==========================================="
    if [ "$code" = 0 ]; then
        echo "${RESULT_LINE:-설치를 마쳤습니다.}"
        for line in "${FOOTER[@]+"${FOOTER[@]}"}"; do echo "$line"; done
    fi
    exit "$code"
}
CHECKS=(); FOOTER=(); RESULT_LINE=""; SWITCHED=0
check() {   # check <ok|no|info> <글>
    case "$1" in
        ok) CHECKS+=(" ✔ $2") ;;
        no) CHECKS+=(" ✘ $2"); WARNINGS+=("$2") ;;
        *) CHECKS+=(" · $2") ;;
    esac
}

# ================================================================================
need_root
detect_user
trap summary EXIT
echo "== 설치 대상 사용자: $RUN_USER ($RUN_HOME)"
if [ "$CLOUD" = 1 ]; then
    echo "== 외부 저장: 켬 — 시험 기록·측정값이 인터넷 너머 저장소로 올라갑니다 (끄려면 --cloud=off)"
else
    echo "== 외부 저장: 끔 — 측정 자료가 장치 밖으로 나가지 않습니다"
fi
echo "   (설정 파일을 새로 만들 때만 적용됩니다. 나중에는 화면의 설정 > 외부 저장에서 바꿉니다)"

step "준비: 다른 작업과 겹치지 않는지 확인"
mkdir -p "$WORK" "$RELEASES"
chmod 700 "$WORK"
exec 8>"$WORK/lock"
if ! flock -n 8; then
    echo "자동 갱신이 진행 중입니다. 몇 분 뒤에 다시 실행하세요." >&2
    exit 1
fi
if test_running; then
    if [ "$FORCE" = 1 ]; then
        warn "시험이 진행 중인데 설치했습니다(--force). 그 시험은 '중단됨'으로 남습니다."
    else
        echo "시험이 진행 중입니다. 시험을 끝낸 뒤에 다시 실행하세요." >&2
        echo "그래도 지금 설치하려면:  sudo FLOWRIG_FORCE=1 $0" >&2
        exit 1
    fi
fi
# 확인해 본 조합(Raspberry Pi OS 64-bit Bookworm)이 아니면 알리기만 하고 계속한다
OS_CODENAME=""
if [ -r "$ROOT/etc/os-release" ]; then
    OS_CODENAME="$(sed -n 's/^VERSION_CODENAME=//p' "$ROOT/etc/os-release" | tr -d '"' | head -n 1 || true)"
fi
if [ -n "$OS_CODENAME" ] && [ "$OS_CODENAME" != bookworm ]; then
    warn "운영체제가 Bookworm이 아닙니다($OS_CODENAME). 이 조합은 확인해 보지 못했습니다. 문제가 있으면 docs/운영.md의 운영체제 고르기를 보세요."
fi
if [ -z "$ROOT" ] && [ "$(uname -m)" != aarch64 ]; then
    warn "64비트 Raspberry Pi OS(aarch64)가 아닙니다($(uname -m)). 이 조합은 확인해 보지 못했습니다."
fi
# 끊긴 갱신이 남긴 자국을 치운다
if [ -L "$APP.new" ]; then
    if [ -e "$APP" ]; then rm -f "$APP.new"; else mv -T "$APP.new" "$APP"; fi
fi
rm -f "$WORK/pending"

step "1/8 필요한 꾸러미 설치 (인터넷 필요)"
if [ "${FLOWRIG_APT:-1}" = 1 ]; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q || warn "꾸러미 목록을 새로 받지 못했습니다(인터넷 확인). 이미 있는 것으로 계속합니다."
    # 없으면 프로그램이 돌지 않는 것
    apt-get install -y -q python3 python3-venv python3-pip rsync curl util-linux git
    # 있으면 좋은 것: 하나가 없어도 설치를 멈추지 않는다
    for pkg in fonts-noto-cjk fonts-nanum locales tzdata network-manager wlr-randr openssh-client zip; do
        apt-get install -y -q "$pkg" || warn "$pkg 설치 실패 (건너뜁니다)"
    done
    if ! command -v chromium > /dev/null && ! command -v chromium-browser > /dev/null; then
        apt-get install -y -q chromium || apt-get install -y -q chromium-browser \
            || warn "chromium 설치 실패: 화면이 자동으로 뜨지 않습니다"
    fi
else
    echo "   건너뜁니다 (FLOWRIG_APT=0)"
fi
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "파이썬 3.11 이상이 필요합니다 (지금: $(python3 --version))." >&2
    echo "Raspberry Pi OS (64-bit) Bookworm 이상으로 다시 설치하세요." >&2
    exit 1
fi

step "2/8 새 판 준비: 프로그램 복사와 파이썬 환경"
REV="$(git -c safe.directory='*' -C "$SRC" rev-parse --verify -q HEAD 2> /dev/null || true)"
[[ "$REV" =~ ^[0-9a-f]{40,64}$ ]] || REV=unknown
TAG="$(git -c safe.directory='*' -C "$SRC" describe --tags --exact-match --match 'v[0-9]*' HEAD 2> /dev/null || true)"
[[ "$TAG" =~ $SEMVER_RE ]] || TAG=""
if [ -n "$TAG" ] && [ -n "$(git -c safe.directory='*' -C "$SRC" status --porcelain 2> /dev/null)" ]; then
    TAG=""   # 태그 뒤에 손댄 내용이 있으면 출시된 판이 아니다
fi
if [ "$REV" = unknown ] && [ -f "$SRC/VERSION" ]; then
    # 이미 설치된 폴더에서 다시 실행한 경우(git 정보가 없다): 그 판 정보를 이어 쓴다
    REV="$(version_field "$SRC" 1)"; REV="${REV:-unknown}"
    TAG="$(version_field "$SRC" 3)"
    [[ "$TAG" =~ $SEMVER_RE ]] || TAG=""
fi
CURRENT="$(current_release)"
NEW="$(new_release_dir "${TAG:-dev}" "$REV")"
cleanup_new() { [ "$SWITCHED" = 1 ] || rm -rf "$NEW"; }
trap 'code=$?; cleanup_new; summary "$code"' EXIT
echo "   판: ${TAG:-출시 태그 없음} (${REV:0:12})  →  ${NEW#"$ROOT"}"
stage_source "$SRC" "$NEW"
install_deps "$NEW" "$CURRENT"
write_version "$NEW" "$REV" "${TAG:--}"

step "3/8 설정과 데이터 폴더"
mkdir -p "$ETC" "$DATA/export"
if [ ! -f "$ETC/config.yaml" ]; then
    make_config "$NEW/config/config.example.yaml" "$ETC/config.yaml" "$DATA_PATH" "$CLOUD"
    if ! check_config "$NEW/.venv/bin/python" "$ETC/config.yaml" "$DATA_PATH" "$CLOUD"; then
        mv -f "$ETC/config.yaml" "$ETC/config.yaml.잘못됨"
        echo "새 설정 파일이 뜻대로 만들어지지 않았습니다(위 내용). 예시 설정의 모양이 바뀐 것 같습니다." >&2
        exit 1
    fi
    echo "   새 설정 파일을 만들었습니다: ${ETC#"$ROOT"}/config.yaml (실제 장비 모드, 다른 기기 접속 허용, 외부 저장 $([ "$CLOUD" = 1 ] && echo 켬 || echo 끔))"
    echo "   통신 포트는 자동으로 찾습니다(serial.port: auto). 컨버터는 나중에 꽂아도 됩니다."
else
    echo "   기존 설정을 그대로 둡니다: ${ETC#"$ROOT"}/config.yaml"
fi
# URL을 적지 않으면 kiosk.sh가 설정의 포트를 읽어 정한다
[ -f "$ETC/kiosk.conf" ] || printf '# 화면 회전: auto | 90 | 270 | 180 | normal\nROTATE=auto\n# 주소를 바꿀 때만 적는다(기본: 이 장치의 프로그램)\n#URL=http://127.0.0.1:8080/\n' > "$ETC/kiosk.conf"
# 갱신을 받아 올 저장소 주소
REPO_URL="$(git -c safe.directory='*' -C "$SRC" remote get-url origin 2> /dev/null || true)"
case "$REPO_URL" in https://*) ;; *) REPO_URL="https://github.com/ulrim/flowrig-monitor.git" ;; esac
if ! trusted_file "$ETC/update.conf"; then
    rm -f "$ETC/update.conf"
    echo "REPO=$REPO_URL" > "$ETC/update.conf"
fi
# 권한: 화면에서 설정을 저장하므로 서비스 사용자가 config.yaml·kiosk.conf를 쓸 수 있어야 한다.
# 하지만 root가 읽는 파일(update.conf, release.pub)은 그 사용자가 바꾸거나 지울 수 없어야 한다.
# 폴더에 '끈적이(sticky)' 표시를 해서 남의(root) 파일은 지우거나 바꿔치기하지 못하게 한다.
chown_to -R "$RUN_USER:$RUN_GROUP" "$ETC" "$DATA"
chown_to root:root "$ETC/update.conf"
chmod 644 "$ETC/update.conf"
if [ -e "$ETC/release.pub" ]; then chown_to root:root "$ETC/release.pub"; chmod 644 "$ETC/release.pub"; fi
chown_to "root:$RUN_GROUP" "$ETC"
chmod 1775 "$ETC"
chmod 750 "$DATA"
[ ! -f "$DATA/cloud_device.json" ] || chmod 600 "$DATA/cloud_device.json"

step "4/8 권한: 통신 포트·화면 밝기 그룹, 화면에서 쓰는 권한 규칙"
usermod -aG dialout,video "$RUN_USER" || warn "사용자를 dialout·video 그룹에 넣지 못했습니다(통신 포트·화면 밝기)"
FLOWRIG_SYSROOT="$ROOT" "$NEW/deploy/system-files.sh" "$NEW" "$RUN_USER"

step "5/8 한국어·시간대 (건너뛰려면 FLOWRIG_KOREAN=0)"
if [ "${FLOWRIG_KOREAN:-1}" = 1 ]; then
    if command -v raspi-config > /dev/null; then
        raspi-config nonint do_change_locale ko_KR.UTF-8 || warn "한국어 설정 실패 (raspi-config에서 직접 고르세요)"
        raspi-config nonint do_change_timezone Asia/Seoul || warn "시간대 설정 실패"
        # 와이파이는 나라를 정해야 켜진다
        raspi-config nonint do_wifi_country KR || warn "와이파이 나라 설정 실패"
    else
        sed -i 's/^# *ko_KR.UTF-8 UTF-8/ko_KR.UTF-8 UTF-8/' "$ROOT/etc/locale.gen" 2> /dev/null || true
        { locale-gen ko_KR.UTF-8 > /dev/null 2>&1 && update-locale LANG=ko_KR.UTF-8; } || warn "한국어 설정 실패"
        timedatectl set-timezone Asia/Seoul 2> /dev/null || warn "시간대 설정 실패"
    fi
    # 인터넷에 연결되면 시각을 자동으로 맞춘다 (라즈베리파이에는 시계 전지가 없다)
    timedatectl set-ntp true 2> /dev/null || true
    echo "   한국어(ko_KR.UTF-8), 시간대 Asia/Seoul, 한글 글꼴"
else
    echo "   건너뜁니다 (FLOWRIG_KOREAN=0)"
fi

step "6/8 라즈베리파이 설정 (1-Wire, 자동 로그인, 화면 꺼짐 방지)"
if command -v raspi-config > /dev/null; then
    # 하나가 실패해도 뒤의 서비스 등록까지는 가야 한다
    raspi-config nonint do_onewire 0 || warn "1-Wire 켜기 실패 (수온 센서를 쓸 때 raspi-config에서 켜세요)"
    raspi-config nonint do_boot_behaviour B4 || warn "자동 로그인 설정 실패 (raspi-config > System > Boot / Auto Login)"
    raspi-config nonint do_blanking 1 || warn "화면 꺼짐 방지 설정 실패"
else
    warn "raspi-config가 없습니다. 라즈베리파이가 아니면 1-Wire·자동 로그인·화면 꺼짐 방지는 직접 설정하세요."
fi

step "7/8 전체화면 자동 실행, USB를 꽂아도 창이 뜨지 않게"
mkdir -p "$ROOT$RUN_HOME/.config/autostart"
install -m 644 "$NEW/deploy/kiosk.desktop" "$ROOT$RUN_HOME/.config/autostart/flowrig-kiosk.desktop"
# Raspberry Pi OS의 데스크톱(labwc, X11 모두)은 로그인할 때 이 폴더의 항목을 실행한다.
# USB 메모리: 자동으로 붙이기는 그대로 두고, '무엇을 할까요' 창과 파일 관리자 창만 끈다.
for profile in LXDE-pi default; do
    conf="$ROOT$RUN_HOME/.config/pcmanfm/$profile/pcmanfm.conf"
    mkdir -p "$(dirname "$conf")"
    if [ ! -f "$conf" ] && [ -f "$ROOT/etc/xdg/pcmanfm/$profile/pcmanfm.conf" ]; then
        cp "$ROOT/etc/xdg/pcmanfm/$profile/pcmanfm.conf" "$conf"
    fi
    set_ini "$conf" volume mount_on_startup 1
    set_ini "$conf" volume mount_removable 1
    set_ini "$conf" volume autorun 0
done
chown_to -R "$RUN_USER:$RUN_GROUP" "$ROOT$RUN_HOME/.config/autostart" "$ROOT$RUN_HOME/.config/pcmanfm"
chown_to "$RUN_USER:$RUN_GROUP" "$ROOT$RUN_HOME/.config"

step "8/8 새 판으로 바꾸고 서비스 시작"
switch_to "$NEW"
SWITCHED=1
if [ -n "$CURRENT" ]; then remember_previous "$CURRENT"; fi
prune_releases "$NEW" "$(previous_release)"
rm -rf "$APP.prev"   # 옛 방식이 남긴 보관 폴더
rm -f "$WORK/failed"
systemctl daemon-reload
systemctl enable flowrig.service
systemctl restart flowrig.service
systemctl enable --now flowrig-update.timer || warn "자동 갱신 주기 등록 실패"

# --- 마무리 점검 ----------------------------------------------------------------
echo
echo "프로그램이 응답하기를 기다립니다(최대 60초)…"
PORT="$(server_port)"
if wait_for_program "$REV" "${FLOWRIG_WAIT_S:-60}"; then
    check ok "프로그램이 응답합니다 (포트 $PORT, 판 ${TAG:-${REV:0:12}})"
    RESULT_LINE="설치 완료: 프로그램이 응답합니다."
else
    check no "프로그램이 60초 안에 응답하지 않았습니다 (아래 기록 확인:  journalctl -u flowrig -n 50)"
    RESULT_LINE="설치는 끝났지만 프로그램이 응답하지 않습니다. 위의 기록을 확인하세요."
    journalctl -u flowrig -n 20 --no-pager 2> /dev/null || true
fi
if systemctl is-active --quiet flowrig-update.timer 2> /dev/null; then
    check ok "자동 갱신 주기가 켜져 있습니다 (출시된 판만 설치)"
else
    check no "자동 갱신 주기가 켜지지 않았습니다"
fi
if [ -z "$TAG" ]; then
    check no "출시 태그(vX.Y.Z)가 아닌 판을 설치했습니다. 자동 갱신이 켜져 있으면 출시된 판으로 바뀝니다."
fi
case " $(id -nG "$RUN_USER" 2> /dev/null || true) " in *" dialout "*) IN_DIALOUT=1 ;; *) IN_DIALOUT=0 ;; esac
if [ "$IN_DIALOUT" = 1 ]; then
    check ok "통신 포트 권한(dialout 그룹)"
else
    check no "$RUN_USER 가 dialout 그룹에 없습니다(통신 포트를 열 수 없습니다)"
fi
if compgen -G "/dev/serial/by-id/*" > /dev/null; then
    check ok "USB-RS485 컨버터가 꽂혀 있습니다"
else
    check info "USB-RS485 컨버터가 아직 꽂혀 있지 않습니다(나중에 꽂아도 됩니다)"
fi
if grep -qs '^dtoverlay=w1-gpio' /boot/firmware/config.txt /boot/config.txt; then
    check ok "수온 센서(1-Wire)가 켜져 있습니다(재부팅 뒤 적용)"
else
    check info "수온 센서(1-Wire) 설정을 찾지 못했습니다(수온 센서를 쓸 때만 필요)"
fi
if command -v chromium > /dev/null || command -v chromium-browser > /dev/null; then
    check ok "전체화면 브라우저(chromium)와 자동 실행 등록"
else
    check no "chromium이 없어 화면이 자동으로 뜨지 않습니다"
fi
if [ "$(timedatectl show -p NTPSynchronized --value 2> /dev/null)" = yes ]; then
    check ok "시각이 인터넷으로 맞춰졌습니다"
else
    check info "시각이 아직 인터넷으로 맞춰지지 않았습니다(연결되면 스스로 맞춥니다. 화면에서도 맞출 수 있습니다)"
fi
CLOUD_NOW=$(grep -A1 '^cloud:' "$ETC/config.yaml" 2> /dev/null | grep -c 'enabled: true' || true)
if [ "$CLOUD_NOW" = 1 ]; then
    check info "외부 저장: 켜짐 — 시험 기록이 인터넷 너머 저장소로 올라갑니다(끄려면 화면의 설정 > 외부 저장)"
else
    check info "외부 저장: 꺼짐"
fi
FOOTER+=("다른 PC·휴대폰 브라우저에서 볼 주소 (같은 망):")
for ip in $(hostname -I 2> /dev/null || true); do FOOTER+=("   http://$ip:$PORT/"); done
FOOTER+=("재부팅하면 한국어·그룹 권한이 적용되고 화면이 자동으로 뜹니다:  sudo reboot")
