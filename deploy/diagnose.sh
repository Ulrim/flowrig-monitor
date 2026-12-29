#!/bin/bash
# 진단 자료 모으기: 문제가 생겼을 때 관리자·개발자에게 보낼 자료를 파일 하나로 묶는다.
#
#   sudo /opt/flowrig/deploy/diagnose.sh [저장할 폴더]
#
# 저장할 곳을 적지 않으면 꽂혀 있는 USB 메모리에, 없으면 데이터 폴더의 export에 만든다.
# 파일 이름: flowrig-diag-<장치 이름>-<날짜시각>.tar.gz
#
# 담는 것: 프로그램 판, 서비스 상태, 최근 기록(journal), 설정 파일(비밀 값은 가림), 갱신 결과,
#          저장 공간·메모리·온도·전원 상태, 꽂힌 장치 목록, 망 상태, 시각 동기 상태
#          펌프를 쓰면 차단기 통신(Zigbee2MQTT·mosquitto) 상태와 기록
# 담지 않는 것: 측정 데이터(DB), 외부 저장 등록 정보(cloud_device.json), 와이파이 비밀번호, Zigbee 통신망 암호
# sudo 없이도 돌지만 그때는 읽을 수 있는 것만 담는다.
set -uo pipefail
umask 077

APP="${FLOWRIG_APP:-/opt/flowrig}"
ETC="${FLOWRIG_ETC:-/etc/flowrig}"
STATE="${FLOWRIG_STATE:-/var/lib/flowrig}"
MEDIA="${FLOWRIG_MEDIA:-/media}"
ZIGBEE_HOME="${FLOWRIG_ZIGBEE_HOME:-/opt/flowrig-zigbee}"
ZIGBEE_DATA="${FLOWRIG_ZIGBEE_DATA:-/var/lib/flowrig-zigbee}"
ZIGBEE_RUN="${FLOWRIG_ZIGBEE_RUN:-/run/flowrig-zigbee}"

# 설정에 적힌 데이터 폴더(읽지 못하면 기본값)
DATA_DIR=$(sed -n 's/^data_dir:[[:space:]]*\([^#[:space:]]*\).*/\1/p' "$ETC/config.yaml" 2> /dev/null | head -n 1)
case "$DATA_DIR" in /*) [ -n "${FLOWRIG_STATE:-}" ] || STATE="$DATA_DIR" ;; esac

DEST="${1:-}"
if [ -z "$DEST" ]; then
    # 쓸 수 있는 첫 USB 메모리 (/media/<사용자>/<이름>)
    for d in "$MEDIA"/*/*/; do
        if [ -d "$d" ] && [ -w "$d" ] && mountpoint -q "$d" 2> /dev/null; then DEST="${d%/}"; break; fi
    done
fi
if [ -z "$DEST" ]; then DEST="$STATE/export"; fi
mkdir -p "$DEST" 2> /dev/null || true
if [ ! -d "$DEST" ] || [ ! -w "$DEST" ]; then
    echo "저장할 곳에 쓸 수 없습니다: $DEST" >&2
    exit 1
fi

NAME="flowrig-diag-$(hostname 2> /dev/null || echo device)-$(date +%Y%m%d-%H%M%S)"
TMP=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP"' EXIT
OUT="$TMP/$NAME"
mkdir -p "$OUT"

run() {   # run <파일 이름> <명령>...: 명령 출력을 파일로 남긴다. 없거나 실패해도 계속한다
    local file="$OUT/$1"; shift
    {
        echo "\$ $*"
        if command -v "$1" > /dev/null 2>&1; then
            timeout 20 "$@" 2>&1 || echo "(끝난 값: $?)"
        else
            echo "(이 장치에 없는 명령)"
        fi
        echo
    } >> "$file"
}
redact() {   # 비밀일 수 있는 값을 가린다: key, password, token, secret, psk, code 가 들어간 항목
    sed -E 's/^([[:space:]]*[A-Za-z0-9_-]*(key|password|passwd|token|secret|psk|code)[A-Za-z0-9_-]*[[:space:]]*[:=][[:space:]]*).*/\1"***가림***"/I' "$1"
}

redact_zigbee() {   # Zigbee2MQTT 설정: 통신망 암호와 망 번호를 가린다. 값이 다음 줄들에 목록으로 이어질 수도 있다
    awk '
        skipping && /^[[:space:]]*(-|\]|[0-9])/ { next }
        { skipping = 0 }
        /^[[:space:]]*(network_key|ext_pan_id|pan_id|user|password|auth_token)[[:space:]]*:/ {
            sub(/:.*/, ": \"***가림***\""); print; skipping = 1; next
        }
        { print }' "$1"
}

echo "진단 자료를 모으는 중입니다…"

# --- 판 ------------------------------------------------------------------------
{
    echo "모은 때: $(date -Iseconds)"
    echo "VERSION(커밋 설치시각 태그): $(cat "$APP/VERSION" 2> /dev/null || echo 없음)"
    echo "지금 판 폴더: $(readlink -f "$APP" 2> /dev/null)"
    echo "판 폴더 목록:"; ls -la "$(dirname "$(readlink -f "$APP" 2> /dev/null || echo "$APP")")" 2> /dev/null
    echo
} > "$OUT/version.txt"
run version.txt uname -a
run version.txt cat /etc/os-release
run version.txt cat /proc/device-tree/model
run version.txt "$APP/.venv/bin/python" --version
run version.txt "$APP/.venv/bin/python" -m pip freeze --disable-pip-version-check
run version.txt chromium --version

# --- 서비스와 기록 ----------------------------------------------------------------
run services.txt systemctl status --no-pager -l flowrig.service flowrig-update.service flowrig-update-now.service flowrig-update.timer
run services.txt systemctl list-timers --no-pager flowrig-update.timer
run services.txt systemctl --failed --no-pager
run journal-flowrig.txt journalctl -u flowrig.service -n 2000 --no-pager -o short-iso
run journal-update.txt journalctl -u flowrig-update.service -u flowrig-update-now.service -n 500 --no-pager -o short-iso
run journal-boot-warnings.txt journalctl -b -p warning -n 300 --no-pager -o short-iso

# --- 설정 (비밀 값 가림) ------------------------------------------------------------
for f in config.yaml kiosk.conf update.conf; do
    if [ -r "$ETC/$f" ]; then redact "$ETC/$f" > "$OUT/$f"; fi
done
if [ -e "$ETC/release.pub" ]; then echo "서명 확인용 공개키 있음" > "$OUT/release-pub.txt"; fi
ls -la "$ETC" > "$OUT/etc-listing.txt" 2>&1
cp "$STATE/update_status.json" "$OUT/" 2> /dev/null || true
ls -la "$STATE" "$STATE/export" > "$OUT/data-listing.txt" 2>&1
# 프로그램이 떠 있으면 지금 상태도 담는다(측정값·경보 요약. 비밀 값은 없다)
PORT=$(sed -n '/^server:/,/^[^[:space:]#]/s/^[[:space:]]*port:[[:space:]]*\([0-9]*\).*/\1/p' "$ETC/config.yaml" 2> /dev/null | head -n 1)
run api-status.txt curl -s -m 5 "http://127.0.0.1:${PORT:-8080}/api/status"

# --- 펌프 차단기 통신 (설치한 장치에만) -------------------------------------------------
if [ -e "$ZIGBEE_HOME/app" ]; then
    {
        echo "통신 프로그램: $(readlink "$ZIGBEE_HOME/app") / $(readlink "$ZIGBEE_HOME/node")"
        echo "이 판이 쓰려는 목록: $(sha256sum "$APP/deploy/zigbee/package-lock.json" 2> /dev/null | cut -c1-12)"
        echo
    } > "$OUT/pump.txt"
    run pump.txt cat "$ZIGBEE_RUN/status.json"
    run pump.txt systemctl status --no-pager -l flowrig-zigbee.service mosquitto.service
    run pump.txt systemctl show -p NRestarts,ExecMainStatus,ActiveEnterTimestamp flowrig-zigbee.service mosquitto.service
    # 1883이 127.0.0.1에만 열려 있어야 한다
    run pump.txt ss -ltn
    run pump.txt mosquitto_sub -h 127.0.0.1 -t zigbee2mqtt/bridge/state -C 1 -W 3
    # 같은 동글을 붙잡을 수 있는 다른 프로그램
    run pump.txt systemctl is-active ModemManager.service brltty.service
    run pump.txt ls -la "$ZIGBEE_DATA"
    run journal-zigbee.txt journalctl -u flowrig-zigbee.service -u mosquitto.service -n 1500 --no-pager -o short-iso
    if [ -r "$ETC/zigbee.conf" ]; then cp "$ETC/zigbee.conf" "$OUT/zigbee.conf"; fi
    if [ -r "$ZIGBEE_DATA/configuration.yaml" ]; then
        redact_zigbee "$ZIGBEE_DATA/configuration.yaml" > "$OUT/zigbee2mqtt-configuration.yaml"
    fi
    # database.db와 coordinator_backup.json에는 통신망 암호가 있어 담지 않는다
fi

# --- 장치 --------------------------------------------------------------------------
run system.txt df -h
run system.txt free -m
run system.txt uptime
run system.txt vcgencmd measure_temp
run system.txt vcgencmd get_throttled
run system.txt timedatectl
run devices.txt lsusb
run devices.txt ls -la /dev/serial/by-id
run devices.txt ls /sys/bus/w1/devices
run devices.txt ls -la /sys/class/backlight
run devices.txt lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINT,LABEL
run devices.txt id "$(sed -n 's/^User=//p' /etc/systemd/system/flowrig.service 2> /dev/null | head -n 1)"
run network.txt ip -br addr
run network.txt nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device status
run network.txt nmcli -t -f GENERAL.STATE,IP4.ADDRESS,IP4.GATEWAY device show

# --- 묶기 --------------------------------------------------------------------------
ARCHIVE="$DEST/$NAME.tar.gz"
if tar -C "$TMP" -czf "$ARCHIVE" "$NAME" 2> /dev/null; then
    chmod 644 "$ARCHIVE" 2> /dev/null || true
    sync
    echo "진단 자료를 저장했습니다: $ARCHIVE"
    echo "이 파일을 관리자에게 보내세요. (비밀 값은 가렸고, 측정 데이터는 들어 있지 않습니다)"
else
    echo "진단 자료를 묶지 못했습니다. 저장 공간을 확인하세요: $DEST" >&2
    exit 1
fi
