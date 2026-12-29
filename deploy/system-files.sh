#!/bin/bash
# 서비스 등록 파일과 권한 규칙을 장치에 맞춘다. root로 실행한다.
#
#   system-files.sh <판 폴더> <서비스 사용자>
#
# install.sh가 설치할 때, update.sh가 새 판으로 바꾼 직후(되돌릴 때는 이전 판의 것으로) 부른다.
# 그래서 새 판에 필요한 권한 규칙이 자동 갱신으로도 따라 들어간다.
# 내용이 같으면 파일을 다시 쓰지 않는다. 서비스를 켜거나 다시 시작하지는 않는다.
#
# 만드는 파일
#   /etc/systemd/system/flowrig.service, flowrig-update.service, flowrig-update-now.service, flowrig-update.timer
#   /etc/polkit-1/rules.d/50-flowrig.rules        화면에서 하는 일에 필요한 권한(아래 목록)만
#   /etc/udev/rules.d/90-flowrig-backlight.rules  화면 밝기 파일을 video 그룹이 쓸 수 있게
#   /etc/chromium/policies/managed/flowrig.json   전체화면 브라우저에서 내려받기·번역 창이 뜨지 않게
#   /etc/systemd/journald.conf.d/flowrig.conf    시스템 기록 크기 제한(200MB)
# 펌프 통신 프로그램을 설치한 장치(/opt/flowrig-zigbee가 있을 때, install-pump.sh)에만:
#   /etc/systemd/system/flowrig-zigbee.service            Zigbee2MQTT
#   /etc/mosquitto/conf.d/flowrig.conf                    이 장치 안에서만 되는 중계(MQTT)
#   /etc/systemd/system/mosquitto.service.d/flowrig.conf  중계가 멈추면 다시 켠다
#   /etc/systemd/system.conf.d/flowrig-watchdog.conf      장치가 멎으면 15초 뒤 스스로 다시 켠다
set -uo pipefail
umask 022

SRC="${1:?판 폴더}"
RUN_USER="${2:?서비스 사용자}"
ROOT="${FLOWRIG_SYSROOT:-}"   # 시험에서는 가짜 루트 폴더
case "$RUN_USER" in *[!A-Za-z0-9._-]*|'') echo "사용자 이름이 올바르지 않습니다: $RUN_USER" >&2; exit 1 ;; esac

changed_units=0
changed_udev=0

put() {   # put <대상 파일>: 표준 입력의 내용이 지금 파일과 다를 때만 바꿔 쓴다. 바꿨으면 0
    local dest="$1" tmp
    mkdir -p "$(dirname "$dest")" || return 2
    tmp=$(mktemp "$dest.XXXXXX") || return 2
    cat > "$tmp"
    if [ -f "$dest" ] && cmp -s "$tmp" "$dest"; then
        rm -f "$tmp"
        return 1
    fi
    chmod 644 "$tmp" && mv -T "$tmp" "$dest"
}

# --- systemd -------------------------------------------------------------------
UNITS="$ROOT/etc/systemd/system"
if sed "s/@USER@/$RUN_USER/g" "$SRC/deploy/flowrig.service" | put "$UNITS/flowrig.service"; then changed_units=1; fi
for unit in flowrig-update.service flowrig-update-now.service flowrig-update.timer; do
    if put "$UNITS/$unit" < "$SRC/deploy/$unit"; then changed_units=1; fi
done

# --- 펌프를 설치한 장치에만 ----------------------------------------------------------
if [ -e "$ROOT/opt/flowrig-zigbee/app" ] && [ -f "$SRC/deploy/flowrig-zigbee.service" ]; then
    if put "$UNITS/flowrig-zigbee.service" < "$SRC/deploy/flowrig-zigbee.service"; then changed_units=1; fi
    put "$ROOT/etc/mosquitto/conf.d/flowrig.conf" < "$SRC/deploy/zigbee/mosquitto.conf" || true
    if put "$UNITS/mosquitto.service.d/flowrig.conf" <<'BROKER'
# flowrig: 펌프 차단기 통신에 쓰므로 어떻게 멈추든 다시 켠다 (system-files.sh가 만든다)
[Unit]
StartLimitIntervalSec=0
[Service]
Restart=always
RestartSec=2
BROKER
    then changed_units=1; fi
    # 장치가 통째로 멎으면 펌프를 멈출 것이 없다. 다시 켜지면 flowrig가 맨 먼저 펌프 끄기를 보낸다.
    # 라즈베리파이의 감시 장치는 15초가 한계다. 다음 부팅부터 적용된다
    put "$ROOT/etc/systemd/system.conf.d/flowrig-watchdog.conf" <<'WATCHDOG' || true
# flowrig: 장치가 멎으면 15초 뒤 스스로 다시 켠다 (system-files.sh가 만든다)
[Manager]
RuntimeWatchdogSec=15
WATCHDOG
fi

# --- polkit: 서비스 사용자가 화면에서 하는 일 ----------------------------------------
#   망 연결(설정 > 망 연결): 와이파이 찾기·연결. NetworkManager 전체가 아니라 필요한 동작만
#   전원 끄기·다시 시작, 날짜·시각 맞추기(시계 전지가 없어 인터넷이 없을 때 필요)
#   "지금 갱신": flowrig-update-now.service 시작만
if put "$ROOT/etc/polkit-1/rules.d/50-flowrig.rules" <<POLKIT
// flowrig: 화면에서 하는 일에 필요한 권한만 서비스 사용자에게 준다 (system-files.sh가 만든다)
polkit.addRule(function(action, subject) {
    if (subject.user != "$RUN_USER") {
        return polkit.Result.NOT_HANDLED;
    }
    var allowed = [
        "org.freedesktop.NetworkManager.wifi.scan",
        "org.freedesktop.NetworkManager.network-control",
        "org.freedesktop.NetworkManager.enable-disable-wifi",
        "org.freedesktop.NetworkManager.settings.modify.system",
        "org.freedesktop.NetworkManager.settings.modify.own",
        "org.freedesktop.login1.power-off",
        "org.freedesktop.login1.power-off-multiple-sessions",
        "org.freedesktop.login1.reboot",
        "org.freedesktop.login1.reboot-multiple-sessions",
        "org.freedesktop.timedate1.set-time",
        "org.freedesktop.timedate1.set-ntp"
    ];
    if (allowed.indexOf(action.id) >= 0) {
        return polkit.Result.YES;
    }
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        action.lookup("unit") == "flowrig-update-now.service" &&
        action.lookup("verb") == "start") {
        return polkit.Result.YES;
    }
    return polkit.Result.NOT_HANDLED;
});
POLKIT
then :; fi
# 예전 판이 만든 규칙(NetworkManager 전체 허용)은 지운다
rm -f "$ROOT/etc/polkit-1/rules.d/50-flowrig-network.rules" "$ROOT/etc/polkit-1/rules.d/50-flowrig-update.rules"

# --- udev: 화면 밝기 ---------------------------------------------------------------
if put "$ROOT/etc/udev/rules.d/90-flowrig-backlight.rules" <<'UDEV'
# flowrig: 화면 밝기를 프로그램(서비스 사용자, video 그룹)이 바꿀 수 있게 한다
SUBSYSTEM=="backlight", ACTION=="add", RUN+="/bin/chgrp video /sys%p/brightness", RUN+="/bin/chmod g+w /sys%p/brightness"
UDEV
then changed_udev=1; fi

# --- Chromium 정책: 전체화면에서 창이 뜨지 않게 ----------------------------------------
# 내려받기는 막는다(본체 화면에서는 USB로 내보낸다. 내려받은 파일은 운영자가 꺼낼 길이 없다).
# 다른 PC·휴대폰의 브라우저에는 영향이 없다.
for dir in "$ROOT/etc/chromium" "$ROOT/etc/chromium-browser"; do
    # 표준 경로(/etc/chromium)에는 늘 만들고, 옛 이름은 그 폴더가 있을 때만 만든다
    if [ "$dir" = "$ROOT/etc/chromium" ] || [ -d "$dir" ]; then
        put "$dir/policies/managed/flowrig.json" <<'JSON' || true
{
  "DownloadRestrictions": 3,
  "PromptForDownloadLocation": false,
  "TranslateEnabled": false,
  "PasswordManagerEnabled": false,
  "AutofillAddressEnabled": false,
  "AutofillCreditCardEnabled": false,
  "DefaultNotificationsSetting": 2,
  "DefaultPopupsSetting": 2,
  "BrowserSignin": 0,
  "MetricsReportingEnabled": false
}
JSON
    fi
done

# --- 시스템 기록(journal) 크기 제한 ---------------------------------------------------
# 기본값은 디스크의 10%(최대 4GB)까지 쓴다. SD 카드는 측정 기록에 남겨 두어야 하므로 줄인다.
# 다음 부팅부터 적용된다(설치 끝에 다시 켜도록 안내한다. 기록 서비스를 여기서 다시 시작하지는 않는다).
put "$ROOT/etc/systemd/journald.conf.d/flowrig.conf" <<'JOURNAL' || true
# flowrig: 시스템 기록이 SD 카드를 채우지 않게 한다 (system-files.sh가 만든다)
[Journal]
SystemMaxUse=200M
JOURNAL

# --- 바뀐 것을 알린다 ----------------------------------------------------------------
if [ "$changed_units" = 1 ]; then
    systemctl daemon-reload || echo "※ systemctl daemon-reload 실패" >&2
fi
if [ "$changed_udev" = 1 ]; then
    udevadm control --reload 2>/dev/null || true
    udevadm trigger --subsystem-match=backlight --action=add 2>/dev/null || true
fi
exit 0
