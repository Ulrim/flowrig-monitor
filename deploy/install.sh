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

echo "== 1/8 필요한 꾸러미 설치"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
# 없으면 프로그램이 돌지 않는 것
apt-get install -y -q python3 python3-venv python3-pip rsync curl util-linux git
# 있으면 좋은 것: 하나가 없어도 설치를 멈추지 않는다
for pkg in fonts-noto-cjk fonts-nanum locales tzdata network-manager wlr-randr; do
    apt-get install -y -q "$pkg" || echo "   ※ $pkg 설치 실패 (건너뜁니다)"
done
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "파이썬 3.11 이상이 필요합니다 (지금: $(python3 --version))." >&2
    echo "Raspberry Pi OS (64-bit) Bookworm 이상으로 다시 설치하세요." >&2
    exit 1
fi
if ! command -v chromium >/dev/null && ! command -v chromium-browser >/dev/null; then
    apt-get install -y -q chromium || apt-get install -y -q chromium-browser \
        || echo "   ※ chromium 설치 실패: 화면이 자동으로 뜨지 않습니다"
fi

echo "== 2/8 프로그램 복사: $APP"
mkdir -p "$APP"
rsync -a --delete \
    --exclude '.git' --exclude '.venv' --exclude 'data' --exclude '__pycache__' \
    --exclude '.pytest_cache' --exclude '.ruff_cache' --exclude 'config/config.yaml' \
    "$SRC"/ "$APP"/
chmod +x "$APP"/deploy/*.sh "$APP"/tools/*.py
# 설치한 판을 적어 둔다 (자동 갱신이 새 판과 견준다)
REV="$(git -c safe.directory='*' -C "$SRC" rev-parse HEAD 2>/dev/null || echo unknown)"
echo "$REV $(date -Iseconds)" > "$APP/VERSION"

echo "== 3/8 파이썬 환경 (처음에는 인터넷이 필요하다)"
[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install --quiet --upgrade pip || true
"$APP/.venv/bin/pip" install --quiet "$APP"

echo "== 4/8 설정과 데이터 폴더"
mkdir -p "$ETC" "$DATA/export"
if [ ! -f "$ETC/config.yaml" ]; then
    sed -e 's|^mode: sim .*|mode: real            # real \| sim|' \
        -e "s|^data_dir: .*|data_dir: $DATA|" \
        -e 's|lan_access: false|lan_access: true |' \
        -e '/^cloud:/,/^$/s|enabled: false|enabled: true|' \
        "$APP/config/config.example.yaml" > "$ETC/config.yaml"
    echo "   새 설정 파일을 만들었습니다: $ETC/config.yaml"
    echo "   통신 포트는 자동으로 찾습니다(serial.port: auto). 컨버터는 나중에 꽂아도 됩니다."
else
    echo "   기존 설정을 그대로 둡니다: $ETC/config.yaml"
fi
[ -f "$ETC/kiosk.conf" ] || printf 'ROTATE=auto\nURL=http://127.0.0.1:8080/\n' > "$ETC/kiosk.conf"
# 화면에서 설정을 저장하므로 서비스 사용자가 쓸 수 있어야 한다
chown -R "$RUN_USER:$RUN_USER" "$ETC" "$DATA"
usermod -aG dialout "$RUN_USER"
# 화면(설정 > 망 연결)에서 와이파이를 바꿀 수 있게 서비스 사용자에게 NetworkManager 권한을 준다
mkdir -p /etc/polkit-1/rules.d
cat > /etc/polkit-1/rules.d/50-flowrig-network.rules <<POLKIT
polkit.addRule(function(action, subject) {
    if (action.id.indexOf("org.freedesktop.NetworkManager.") == 0 && subject.user == "$RUN_USER") {
        return polkit.Result.YES;
    }
});
POLKIT
# 화면(설정 > 프로그램 갱신)의 "지금 갱신"이 갱신 서비스를 시작할 수 있게 한다
cat > /etc/polkit-1/rules.d/50-flowrig-update.rules <<POLKIT
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        action.lookup("unit") == "flowrig-update-now.service" && subject.user == "$RUN_USER") {
        return polkit.Result.YES;
    }
});
POLKIT
# 갱신을 받아 올 저장소 주소. root만 고칠 수 있게 둔다
REPO_URL="$(git -c safe.directory='*' -C "$SRC" remote get-url origin 2>/dev/null || true)"
case "$REPO_URL" in https://*) ;; *) REPO_URL="https://github.com/ulrim/flowrig-monitor.git" ;; esac
[ -f "$ETC/update.conf" ] || echo "REPO=$REPO_URL" > "$ETC/update.conf"
chown root:root "$ETC/update.conf" && chmod 644 "$ETC/update.conf"

echo "== 5/8 한국어·시간대 (건너뛰려면 FLOWRIG_KOREAN=0)"
if [ "${FLOWRIG_KOREAN:-1}" = 1 ]; then
    if command -v raspi-config >/dev/null; then
        raspi-config nonint do_change_locale ko_KR.UTF-8 || echo "   ※ 한국어 설정 실패 (raspi-config에서 직접 고르세요)"
        raspi-config nonint do_change_timezone Asia/Seoul || echo "   ※ 시간대 설정 실패"
        # 와이파이는 나라를 정해야 켜진다
        raspi-config nonint do_wifi_country KR || echo "   ※ 와이파이 나라 설정 실패"
    else
        sed -i 's/^# *ko_KR.UTF-8 UTF-8/ko_KR.UTF-8 UTF-8/' /etc/locale.gen 2>/dev/null || true
        locale-gen ko_KR.UTF-8 >/dev/null 2>&1 && update-locale LANG=ko_KR.UTF-8 || echo "   ※ 한국어 설정 실패"
        timedatectl set-timezone Asia/Seoul 2>/dev/null || ln -sf /usr/share/zoneinfo/Asia/Seoul /etc/localtime
    fi
    # 인터넷에 연결되면 시각을 자동으로 맞춘다 (라즈베리파이에는 시계 전지가 없다)
    timedatectl set-ntp true 2>/dev/null || true
    echo "   한국어(ko_KR.UTF-8), 시간대 Asia/Seoul, 한글 글꼴"
fi

echo "== 6/8 라즈베리파이 설정 (1-Wire, 자동 로그인, 화면 꺼짐 방지)"
if command -v raspi-config >/dev/null; then
    # 하나가 실패해도 뒤의 서비스 등록까지는 가야 한다
    raspi-config nonint do_onewire 0 || echo "   ※ 1-Wire 켜기 실패 (수온 센서를 쓸 때 raspi-config에서 켜세요)"
    raspi-config nonint do_boot_behaviour B4 || echo "   ※ 자동 로그인 설정 실패 (raspi-config > System > Boot / Auto Login)"
    raspi-config nonint do_blanking 1 || echo "   ※ 화면 꺼짐 방지 설정 실패"
else
    echo "   raspi-config가 없습니다. 라즈베리파이가 아니면 이 단계는 건너뜁니다."
fi

echo "== 7/8 서비스 등록"
sed "s/@USER@/$RUN_USER/g" "$APP/deploy/flowrig.service" > /etc/systemd/system/flowrig.service
install -m 644 "$APP"/deploy/flowrig-update.service "$APP"/deploy/flowrig-update-now.service \
    "$APP"/deploy/flowrig-update.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable flowrig.service
systemctl restart flowrig.service
systemctl enable --now flowrig-update.timer || echo "   ※ 자동 갱신 주기 등록 실패"

echo "== 8/8 전체화면 자동 실행"
install -d -o "$RUN_USER" -g "$RUN_USER" "$RUN_HOME/.config/autostart"
install -o "$RUN_USER" -g "$RUN_USER" -m 644 "$APP/deploy/kiosk.desktop" \
    "$RUN_HOME/.config/autostart/flowrig-kiosk.desktop"
# Raspberry Pi OS의 데스크톱(labwc, X11 모두)은 로그인할 때 이 폴더의 항목을 실행한다.

sleep 3
echo
if curl -fs -o /dev/null http://127.0.0.1:8080/api/status; then
    echo "설치 완료: 프로그램이 응답합니다."
else
    echo "설치는 끝났지만 프로그램이 아직 응답하지 않습니다:  journalctl -u flowrig -n 50"
fi
echo "다른 PC·휴대폰 브라우저에서 볼 주소 (같은 망):"
for ip in $(hostname -I); do echo "   http://$ip:8080/"; done
echo "재부팅하면 한국어가 적용되고 화면이 자동으로 뜹니다:  sudo reboot"
