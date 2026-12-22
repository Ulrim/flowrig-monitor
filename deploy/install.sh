#!/bin/bash
# 수류 시험장치 모니터링 설치 (Raspberry Pi OS 64bit Bookworm 이상, 데스크톱 포함판)
#
#   sudo ./deploy/install.sh
#
# 여러 번 실행해도 된다(프로그램 갱신에도 같은 명령을 쓴다). 기존 설정과 데이터는 건드리지 않는다.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "sudo로 실행하세요:  sudo $0" >&2
    exit 1
fi

SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP=/opt/flowrig
ETC=/etc/flowrig
DATA=/var/lib/flowrig
# 화면에 로그인하는 사용자. 서비스도 이 사용자로 돌려야 USB에 CSV를 쓸 수 있다.
RUN_USER="${FLOWRIG_USER:-${SUDO_USER:-}}"
if [ -z "$RUN_USER" ] || [ "$RUN_USER" = root ]; then
    RUN_USER="$(getent passwd 1000 | cut -d: -f1)"
fi
if [ -z "$RUN_USER" ]; then
    echo "실행할 사용자를 찾지 못했습니다. FLOWRIG_USER=이름 sudo $0 으로 지정하세요." >&2
    exit 1
fi
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
echo "== 설치 대상 사용자: $RUN_USER ($RUN_HOME)"

echo "== 1/7 필요한 꾸러미 설치"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv rsync curl fonts-noto-cjk wlr-randr
if ! command -v chromium >/dev/null && ! command -v chromium-browser >/dev/null; then
    apt-get install -y -q chromium || apt-get install -y -q chromium-browser
fi

echo "== 2/7 프로그램 복사: $APP"
mkdir -p "$APP"
rsync -a --delete \
    --exclude '.git' --exclude '.venv' --exclude 'data' --exclude '__pycache__' \
    --exclude '.pytest_cache' --exclude '.ruff_cache' --exclude 'config/config.yaml' \
    "$SRC"/ "$APP"/
chmod +x "$APP"/deploy/*.sh "$APP"/tools/*.py

echo "== 3/7 파이썬 환경 (처음에는 인터넷이 필요하다)"
[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install --quiet --upgrade pip
"$APP/.venv/bin/pip" install --quiet "$APP"

echo "== 4/7 설정과 데이터 폴더"
mkdir -p "$ETC" "$DATA/export"
if [ ! -f "$ETC/config.yaml" ]; then
    sed -e 's|^mode: sim .*|mode: real            # real \| sim|' \
        -e "s|^data_dir: .*|data_dir: $DATA|" \
        -e 's|lan_access: false|lan_access: true |' \
        -e '/^cloud:/,/^$/s|enabled: false|enabled: true|' \
        "$APP/config/config.example.yaml" > "$ETC/config.yaml"
    echo "   새 설정 파일을 만들었습니다: $ETC/config.yaml"
    # RS485 컨버터가 하나만 꽂혀 있으면 포트를 자동으로 적는다
    PORTS=(/dev/serial/by-id/*)
    if [ -e "${PORTS[0]}" ] && [ "${#PORTS[@]}" -eq 1 ]; then
        sed -i "s|port: /dev/serial/by-id/usb-XXXX|port: ${PORTS[0]}|" "$ETC/config.yaml"
        echo "   통신 포트: ${PORTS[0]}"
    else
        echo "   ※ serial.port를 직접 적어야 합니다 (ls /dev/serial/by-id/)"
    fi
else
    echo "   기존 설정을 그대로 둡니다: $ETC/config.yaml"
fi
[ -f "$ETC/kiosk.conf" ] || printf 'ROTATE=auto\nURL=http://127.0.0.1:8080/\n' > "$ETC/kiosk.conf"
# 화면에서 설정을 저장하므로 서비스 사용자가 쓸 수 있어야 한다
chown -R "$RUN_USER:$RUN_USER" "$ETC" "$DATA"
usermod -aG dialout "$RUN_USER"
# 화면(설정 > 망 연결)에서 와이파이를 바꿀 수 있게 서비스 사용자에게 NetworkManager 권한을 준다
cat > /etc/polkit-1/rules.d/50-flowrig-network.rules <<POLKIT
polkit.addRule(function(action, subject) {
    if (action.id.indexOf("org.freedesktop.NetworkManager.") == 0 && subject.user == "$RUN_USER") {
        return polkit.Result.YES;
    }
});
POLKIT

echo "== 5/7 라즈베리파이 설정 (1-Wire, 자동 로그인, 화면 꺼짐 방지)"
if command -v raspi-config >/dev/null; then
    raspi-config nonint do_onewire 0           # GPIO4 1-Wire 켜기 (DS18B20)
    raspi-config nonint do_boot_behaviour B4   # 데스크톱으로 자동 로그인
    raspi-config nonint do_blanking 1          # 화면 꺼짐(blanking) 끄기
else
    echo "   raspi-config가 없습니다. 라즈베리파이가 아니면 이 단계는 건너뜁니다."
fi

echo "== 6/7 서비스 등록"
sed "s/@USER@/$RUN_USER/g" "$APP/deploy/flowrig.service" > /etc/systemd/system/flowrig.service
systemctl daemon-reload
systemctl enable flowrig.service
systemctl restart flowrig.service

echo "== 7/7 전체화면 자동 실행"
install -d -o "$RUN_USER" -g "$RUN_USER" "$RUN_HOME/.config/autostart"
install -o "$RUN_USER" -g "$RUN_USER" -m 644 "$APP/deploy/kiosk.desktop" \
    "$RUN_HOME/.config/autostart/flowrig-kiosk.desktop"
# 데스크톱(labwc)에서는 터치 좌표가 화면 회전을 자동으로 따라간다.

sleep 3
echo
if curl -fs -o /dev/null http://127.0.0.1:8080/api/status; then
    echo "설치 완료: 프로그램이 응답합니다."
else
    echo "설치는 끝났지만 프로그램이 아직 응답하지 않습니다:  journalctl -u flowrig -n 50"
fi
echo "다른 PC·휴대폰 브라우저에서 볼 주소 (같은 망):"
for ip in $(hostname -I); do echo "   http://$ip:8080/"; done
echo "재부팅하면 화면이 자동으로 뜹니다:  sudo reboot"
