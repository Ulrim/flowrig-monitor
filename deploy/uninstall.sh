#!/bin/bash
# 수류 시험장치 모니터링 제거
#
#   sudo ./deploy/uninstall.sh            프로그램만 지운다. 설정과 측정 데이터는 남긴다
#   sudo ./deploy/uninstall.sh --purge    설정(/etc/flowrig)과 데이터(/var/lib/flowrig)까지 지운다(한 번 더 묻는다)
#
# 지우는 것: 서비스 등록(유닛 4개), 권한 규칙(polkit·udev), 브라우저 정책, 전체화면 자동 실행 항목,
#            /opt/flowrig, /opt/flowrig-releases, /opt/flowrig.prev, /var/cache/flowrig-update
# 되돌리지 않는 것: install.sh가 바꾼 라즈베리파이 설정(자동 로그인, 1-Wire, 화면 꺼짐 방지, 한국어·시간대),
#            설치한 꾸러미(apt), 사용자의 dialout·video 그룹, 파일 관리자의 USB 창 끄기 설정.
#            필요하면 raspi-config에서 직접 바꾼다.
set -uo pipefail

PURGE=0
for arg in "$@"; do
    case "$arg" in
        --purge) PURGE=1 ;;
        -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "모르는 인자입니다: $arg  (--purge)" >&2; exit 1 ;;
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
    echo "설정($ETC)과 측정 데이터($DATA: 모든 시험 기록)를 지웁니다. 되살릴 수 없습니다."
    read -r -p "정말 지우려면 '지우기'라고 입력하세요: " answer
    if [ "$answer" != "지우기" ]; then
        echo "그만둡니다. 아무것도 지우지 않았습니다."
        exit 1
    fi
fi

echo "== 서비스 중지와 등록 해제"
UNITS=(flowrig-update.timer flowrig-update.service flowrig-update-now.service flowrig.service)
for unit in "${UNITS[@]}"; do
    systemctl disable --now "$unit" > /dev/null 2>&1 || true
    rm -f "$ROOT/etc/systemd/system/$unit"
done
systemctl daemon-reload 2> /dev/null || true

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
