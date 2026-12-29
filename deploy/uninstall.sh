#!/bin/bash
# 수류 시험장치 모니터링 제거
#
#   sudo ./deploy/uninstall.sh            프로그램만 지운다. 설정과 측정 데이터는 남긴다
#   sudo ./deploy/uninstall.sh --purge    설정(/etc/flowrig)과 데이터(/var/lib/flowrig)까지 지운다(한 번 더 묻는다)
#   sudo ./deploy/uninstall.sh --pump     펌프 차단기 통신 프로그램만 지운다. 센서 화면은 그대로 둔다
#
# 지우는 것: 서비스 등록(유닛 4개), 권한 규칙(polkit·udev), 브라우저 정책, 전체화면 자동 실행 항목,
#            /opt/flowrig, /opt/flowrig-releases, /opt/flowrig.prev, /var/cache/flowrig-update,
#            펌프 통신 프로그램(/opt/flowrig-zigbee, flowrig-zigbee 서비스, mosquitto에 넣은 설정)
#            차단기 연결 정보(/var/lib/flowrig-zigbee)와 전용 사용자는 --purge일 때만 지운다
# 되돌리지 않는 것: install.sh가 바꾼 라즈베리파이 설정(자동 로그인, 1-Wire, 화면 꺼짐 방지, 한국어·시간대),
#            설치한 꾸러미(apt), 사용자의 dialout·video 그룹, 파일 관리자의 USB 창 끄기 설정.
#            필요하면 raspi-config에서 직접 바꾼다.
set -uo pipefail

PURGE=0
PUMP_ONLY=0
for arg in "$@"; do
    case "$arg" in
        --purge) PURGE=1 ;;
        --pump) PUMP_ONLY=1 ;;
        -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "모르는 인자입니다: $arg  (--purge, --pump)" >&2; exit 1 ;;
    esac
done
ROOT="${FLOWRIG_SYSROOT:-}"   # 시험에서는 가짜 루트 폴더
if [ -z "$ROOT" ] && [ "$(id -u)" -ne 0 ]; then
    echo "sudo로 실행하세요:  sudo $0" >&2
    exit 1
fi
ETC="$ROOT/etc/flowrig"
DATA="$ROOT/var/lib/flowrig"

if [ "$PURGE" = 1 ] && [ "${FLOWRIG_YES:-0}" != 1 ]; then
    if [ "$PUMP_ONLY" = 1 ]; then
        echo "펌프 통신 프로그램과 차단기 연결 정보를 지웁니다. 다시 쓰려면 차단기를 새로 연결해야 합니다."
    else
        echo "설정($ETC)과 측정 데이터($DATA: 모든 시험 기록)를 지웁니다. 되살릴 수 없습니다."
    fi
    read -r -p "정말 지우려면 '지우기'라고 입력하세요: " answer
    if [ "$answer" != "지우기" ]; then
        echo "그만둡니다. 아무것도 지우지 않았습니다."
        exit 1
    fi
fi

remove_pump() {   # 펌프 차단기 통신 프로그램. 이보다 먼저 flowrig를 멈춰서 펌프 끄기가 전해지게 한다
    local had=0
    if [ -e "$ROOT/opt/flowrig-zigbee" ] || [ -e "$ROOT/etc/systemd/system/flowrig-zigbee.service" ]; then had=1; fi
    systemctl disable --now flowrig-zigbee.service > /dev/null 2>&1 || true
    rm -f "$ROOT/etc/systemd/system/flowrig-zigbee.service" \
        "$ROOT/etc/systemd/system/mosquitto.service.d/flowrig.conf" \
        "$ROOT/etc/systemd/system.conf.d/flowrig-watchdog.conf" \
        "$ROOT/etc/mosquitto/conf.d/flowrig.conf"
    rmdir "$ROOT/etc/systemd/system/mosquitto.service.d" 2> /dev/null || true
    rm -rf "$ROOT/opt/flowrig-zigbee"
    if [ "$PURGE" = 1 ]; then
        rm -rf "$ROOT/var/lib/flowrig-zigbee"
        if [ -z "$ROOT" ] && getent passwd flowrig-zigbee > /dev/null; then userdel flowrig-zigbee || true; fi
    fi
    if [ "$had" = 1 ]; then
        systemctl daemon-reload 2> /dev/null || true
        # 꾸러미(mosquitto)는 남기고 원래 설정으로 되돌린다
        systemctl try-restart mosquitto.service > /dev/null 2>&1 || true
        echo "   ※ 이제 이 장치로는 펌프를 끌 수 없습니다. 펌프가 멈췄는지 보고, 돌고 있으면 차단기를 직접 내리세요."
    fi
}

if [ "$PUMP_ONLY" = 1 ]; then
    PORT=$(sed -n '/^server:/,/^[^[:space:]#]/s/^[[:space:]]*port:[[:space:]]*\([0-9]*\).*/\1/p' "$ETC/config.yaml" 2> /dev/null | head -n 1)
    # shellcheck source=deploy/lib.sh
    . "$(dirname "$(readlink -f "$0")")/lib.sh"
    if [ "$(curl -fs -m 5 "http://127.0.0.1:${PORT:-8080}/api/status" 2> /dev/null | busy_kind)" = test ]; then
        echo "시험이 진행 중입니다. 시험을 끝낸 뒤에 다시 실행하세요." >&2
        exit 1
    fi
    echo "== 펌프 차단기 통신 프로그램"
    # flowrig가 다시 시작하며 펌프 끄기를 보낸다. 통신 프로그램은 그 뒤에 지운다
    systemctl try-restart flowrig.service > /dev/null 2>&1 || true
    remove_pump
    [ "$PURGE" = 0 ] || rm -f "$ETC/zigbee.conf"
    echo "제거했습니다. 센서 화면은 그대로입니다. 화면의 펌프 설정이 남아 있으면 설정 > 설치·점검 > 펌프 연결에서 연결을 끊으세요."
    exit 0
fi

echo "== 서비스 중지와 등록 해제"
UNITS=(flowrig-update.timer flowrig-update.service flowrig-update-now.service flowrig.service)
for unit in "${UNITS[@]}"; do
    systemctl disable --now "$unit" > /dev/null 2>&1 || true
    rm -f "$ROOT/etc/systemd/system/$unit"
done
systemctl daemon-reload 2> /dev/null || true

echo "== 펌프 차단기 통신 프로그램"
remove_pump

echo "== 권한 규칙, 브라우저 정책"
rm -f "$ROOT/etc/polkit-1/rules.d/50-flowrig.rules" \
    "$ROOT/etc/polkit-1/rules.d/50-flowrig-network.rules" \
    "$ROOT/etc/polkit-1/rules.d/50-flowrig-update.rules" \
    "$ROOT/etc/udev/rules.d/90-flowrig-backlight.rules" \
    "$ROOT/etc/chromium/policies/managed/flowrig.json" \
    "$ROOT/etc/systemd/journald.conf.d/flowrig.conf" \
    "$ROOT/etc/chromium-browser/policies/managed/flowrig.json"
udevadm control --reload 2> /dev/null || true

echo "== 전체화면 자동 실행 항목"
for home in "$ROOT"/home/* "$ROOT/root"; do
    rm -f "$home/.config/autostart/flowrig-kiosk.desktop"
    rm -rf "$home/.config/flowrig-kiosk"
done

echo "== 프로그램"
rm -rf "$ROOT/opt/flowrig" "$ROOT/opt/flowrig.new" "$ROOT/opt/flowrig.prev" \
    "$ROOT/opt/flowrig-releases" "$ROOT/var/cache/flowrig-update"

if [ "$PURGE" = 1 ]; then
    echo "== 설정과 데이터"
    rm -rf "$ETC" "$DATA"
    echo "제거했습니다(설정과 데이터 포함)."
else
    echo "제거했습니다. 설정과 측정 데이터는 남겨 두었습니다:"
    echo "   설정: ${ETC#"$ROOT"}    데이터: ${DATA#"$ROOT"}"
    echo "   다시 설치하면 그대로 이어서 씁니다. 이것까지 지우려면:  sudo $0 --purge"
fi
echo "화면에 떠 있는 브라우저는 재부팅하면 사라집니다:  sudo reboot"
