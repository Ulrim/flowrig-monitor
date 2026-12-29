#!/bin/bash
# 펌프 차단기(Zigbee) 통신 프로그램 설치. install.sh로 flowrig를 설치한 뒤에 한 번 실행한다.
#
#   sudo /opt/flowrig/deploy/install-pump.sh [--force]
#
# 여러 번 실행해도 된다. 이미 맞는 판이 있으면 다시 받지 않고, 연결해 둔 차단기도 그대로다.
# 설치하는 것
#   mosquitto     이 장치 안에서만 되는 중계(MQTT, 127.0.0.1:1883). 운영체제 꾸러미(apt)
#   Node.js       nodejs.org의 공식 파일. 아래에 적은 SHA-256과 다르면 설치하지 않는다
#   Zigbee2MQTT   차단기와 통신하는 프로그램. deploy/zigbee/package-lock.json에 적은 판 그대로
# Node.js와 Zigbee2MQTT는 /opt/flowrig-zigbee에만 두고(root 소유), 시스템에 있던 node는 건드리지 않는다.
# 전용 사용자 flowrig-zigbee로 돌고, 통신망 암호와 차단기 목록은 /var/lib/flowrig-zigbee에 있다.
#
#   --force | FLOWRIG_FORCE=1   시험이 진행 중이거나 펌프가 켜져 있어도 설치한다(펌프는 꺼진다)
#   FLOWRIG_APT=0               꾸러미(apt) 설치를 건너뛴다(mosquitto를 미리 설치했을 때)
#
# 필요한 것: 인터넷(약 60MB 받기), 저장 공간 약 250MB(설치하는 동안 700MB).
# 동글은 설치할 때 꽂혀 있지 않아도 된다. 자동 갱신은 이 프로그램들을 바꾸지 않는다: 새 판의 flowrig가
# 다른 판의 Zigbee2MQTT를 쓰게 되면 이 명령을 다시 실행한다.
set -euo pipefail
umask 022

# --- 고정한 판 -------------------------------------------------------------------
# 올릴 때: https://nodejs.org/dist/v<판>/SHASUMS256.txt의 값을 옮겨 적고, Zigbee2MQTT의 package.json에 적힌
# engines.node에 맞는지 본다. Zigbee2MQTT는 deploy/zigbee/package.json을 고친 뒤 그 폴더에서
#   npm install --package-lock-only --ignore-scripts
NODE_VERSION=24.24.0
NODE_SHA256_ARM64=1d72b6c0f94bed300f455af7a57c373b1b899cf6768c51176b336a200db5de31
NODE_SHA256_X64=e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17
NEED_MB=700

FORCE="${FLOWRIG_FORCE:-0}"
for arg in "$@"; do
    case "$arg" in
        --force) FORCE=1 ;;
        -h|--help) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "모르는 인자입니다: $arg  (--force)" >&2; exit 1 ;;
    esac
done

ROOT="${FLOWRIG_SYSROOT:-}"   # 시험에서는 가짜 루트 폴더
APP="$ROOT/opt/flowrig"
ETC="$ROOT/etc/flowrig"
# shellcheck disable=SC2034  # lib.sh가 쓴다
RELEASES="$ROOT/opt/flowrig-releases"
WORK="$ROOT/var/cache/flowrig-update"
DOWNLOADS="$WORK/pump"   # 받은 파일을 두는 곳(끝나면 지운다)
# shellcheck source=deploy/lib.sh
. "$(cd "$(dirname "$0")" && pwd)/lib.sh"
ZHOME="$(pump_home)"
ZUSER=flowrig-zigbee

# --- 장치에 손대는 부분 (시험에서는 바꿔 끼운다) ---------------------------------
need_root() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "sudo로 실행하세요:  sudo $0" >&2
        exit 1
    fi
}
machine() { uname -m; }
chown_to() { chown "$@"; }
free_mb() { df -Pm "$1" | awk 'NR == 2 { print $4 }'; }
status_json() {
    local port
    port=$("$APP/.venv/bin/python" -c 'import sys, yaml; print((yaml.safe_load(open(sys.argv[1])).get("server") or {}).get("port", 8080))' \
        "$ETC/config.yaml" 2>/dev/null) || port=8080
    curl -fs -m 5 "http://127.0.0.1:${port:-8080}/api/status" 2>/dev/null
}
download() { curl -fsSL --retry 3 --connect-timeout 20 -m 1800 -o "$2" "$1"; }   # download <주소> <파일>
install_packages() {   # install_packages <폴더>: 고정 목록대로 받는다. 꾸러미 안의 설치 스크립트는 실행하지 않는다
    # unix-dgram(고르는 꾸러미)은 장치에서 컴파일해야 하고 systemd 알림에만 쓰므로 뺀다
    (cd "$1" && env -i PATH="$ZHOME/$NODE_NAME/bin:/usr/bin:/bin" HOME="$DOWNLOADS" LANG=C.UTF-8 \
        ${HTTPS_PROXY:+HTTPS_PROXY="$HTTPS_PROXY"} \
        ${NODE_EXTRA_CA_CERTS:+NODE_EXTRA_CA_CERTS="$NODE_EXTRA_CA_CERTS"} \
        npm ci --omit=dev --omit=optional --ignore-scripts --no-audit --no-fund --no-update-notifier \
        --registry=https://registry.npmjs.org/ --cache="$DOWNLOADS/npm-cache")
}
as_zigbee_user() { runuser -u "$ZUSER" -- "$@"; }
broker_answers() { (exec 3<> /dev/tcp/127.0.0.1/1883) 2> /dev/null; }
broker_listeners() { ss -ltnH 'sport = :1883' | awk '{ print $4 }'; }
bridge_state() { mosquitto_sub -h 127.0.0.1 -t zigbee2mqtt/bridge/state -C 1 -W 2 2> /dev/null; }
# shellcheck disable=SC1090
[ -n "${FLOWRIG_PUMP_HOOKS:-}" ] && . "$FLOWRIG_PUMP_HOOKS"
# -------------------------------------------------------------------------------

need_root
trap summary EXIT

step "준비: 설치할 수 있는 장치인지 확인"
if [ ! -f "$APP/deploy/zigbee/start.py" ]; then
    echo "먼저 flowrig를 이 판으로 설치하세요:  sudo ./deploy/install.sh" >&2
    exit 1
fi
SRC="$(readlink -f "$APP")"   # 서비스가 실행하는 파일과 같은 판의 것을 쓴다
case "$(machine)" in
    aarch64) NODE_ARCH=arm64; NODE_SHA256="$NODE_SHA256_ARM64" ;;
    x86_64) NODE_ARCH=x64; NODE_SHA256="$NODE_SHA256_X64" ;;
    *) echo "64비트 운영체제가 필요합니다(지금: $(machine)). Raspberry Pi OS (64-bit)로 다시 설치하세요." >&2; exit 1 ;;
esac
NODE_NAME="node-v$NODE_VERSION"
APP_NAME="$(pump_app_name "$SRC")"
mkdir -p "$WORK"
chmod 700 "$WORK"
if [ "${FLOWRIG_LOCKED:-0}" != 1 ]; then   # install.sh가 부를 때는 이미 잠갔고 시험·펌프도 확인했다
    exec 8>"$WORK/lock"
    if ! flock -n 8; then
        echo "설치나 자동 갱신이 진행 중입니다. 몇 분 뒤에 다시 실행하세요." >&2
        exit 1
    fi
    BUSY="$(status_json | busy_kind || true)"
    if [ -n "$BUSY" ] && [ "$FORCE" != 1 ]; then
        if [ "$BUSY" = pump ]; then
            echo "펌프가 켜져 있거나 꺼진 것이 확인되지 않았습니다. 화면에서 펌프를 끈 뒤에 다시 실행하세요." >&2
        else
            echo "시험이 진행 중입니다. 시험을 끝낸 뒤에 다시 실행하세요." >&2
        fi
        echo "그래도 지금 설치하려면(펌프는 꺼집니다):  sudo $0 --force" >&2
        exit 1
    fi
fi
# mosquitto를 다른 일에 쓰고 있으면 손대지 않는다. 우리 설정은 이 장치 안의 연결을 암호 없이 받으므로
# 다른 연결 설정과 섞이면 그쪽의 암호까지 풀릴 수 있다
OTHER="$(grep -lEs '^[[:space:]]*(listener|port|bind_address|per_listener_settings|allow_anonymous|password_file|acl_file|plugin|auth_plugin|connection)[[:space:]]' \
    "$ROOT/etc/mosquitto/mosquitto.conf" "$ROOT"/etc/mosquitto/conf.d/*.conf | grep -vx "$ROOT/etc/mosquitto/conf.d/flowrig.conf" || true)"
if [ -n "$OTHER" ]; then
    echo "이 장치의 mosquitto에 이미 다른 연결 설정이 있어 멈춥니다: $OTHER" >&2
    echo "펌프 통신은 다른 용도와 함께 쓸 수 없습니다. 그 설정이 필요 없으면 지운 뒤 다시 실행하세요." >&2
    exit 1
fi
mkdir -p "$ZHOME"
if [ ! -f "$ZHOME/$NODE_NAME/.ok" ] || [ ! -f "$ZHOME/$APP_NAME/.ok" ]; then
    FREE="$(free_mb "$ZHOME")"
    if [ "${FREE:-0}" -lt "$NEED_MB" ]; then
        echo "저장 공간이 모자랍니다: ${FREE:-?}MB 남음, ${NEED_MB}MB 필요" >&2
        exit 1
    fi
fi
rm -rf "${DOWNLOADS:?}" "${ZHOME:?}"/*.new   # 끊긴 설치가 남긴 것
mkdir -p "$DOWNLOADS"
trap 'code=$?; rm -rf "${DOWNLOADS:?}"; summary "$code"' EXIT

step "1/5 중계 프로그램(mosquitto) 설치 (인터넷 필요)"
if [ "${FLOWRIG_APT:-1}" = 1 ]; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q || warn "꾸러미 목록을 새로 받지 못했습니다(인터넷 확인). 이미 있는 것으로 계속합니다."
    apt-get install -y -q mosquitto mosquitto-clients curl ca-certificates xz-utils iproute2
else
    echo "   건너뜁니다 (FLOWRIG_APT=0)"
fi

step "2/5 Node.js $NODE_VERSION (이 프로그램 전용)"
if [ -f "$ZHOME/$NODE_NAME/.ok" ]; then
    echo "   이미 있습니다"
else
    FILE="node-v$NODE_VERSION-linux-$NODE_ARCH.tar.xz"
    download "https://nodejs.org/dist/v$NODE_VERSION/$FILE" "$DOWNLOADS/$FILE"
    if ! echo "$NODE_SHA256  $DOWNLOADS/$FILE" | sha256sum -c --status; then
        echo "받은 Node.js 파일이 정해 둔 것과 다릅니다. 설치하지 않습니다. 다시 실행해도 같으면 관리자에게 알리세요." >&2
        exit 1
    fi
    rm -rf "${ZHOME:?}/${NODE_NAME:?}"
    mkdir "$ZHOME/$NODE_NAME.new"
    # 컴파일용 파일(include)과 설명서는 쓰지 않으므로 풀지 않는다(약 70MB)
    tar -xJf "$DOWNLOADS/$FILE" -C "$ZHOME/$NODE_NAME.new" --strip-components=1 --no-same-owner \
        --exclude='node-v*/include' --exclude='node-v*/share' --exclude='node-v*/CHANGELOG.md'
    if [ "$("$ZHOME/$NODE_NAME.new/bin/node" -v)" != "v$NODE_VERSION" ]; then
        echo "받은 Node.js가 이 장치에서 돌지 않습니다." >&2
        exit 1
    fi
    touch "$ZHOME/$NODE_NAME.new/.ok"
    mv -T "$ZHOME/$NODE_NAME.new" "$ZHOME/$NODE_NAME"
fi

step "3/5 Zigbee2MQTT (이 프로그램 전용)"
if ! getent passwd "$ZUSER" > /dev/null; then
    useradd --system --user-group --home-dir "/var/lib/$ZUSER" --no-create-home --shell /usr/sbin/nologin "$ZUSER"
fi
if [ -f "$ZHOME/$APP_NAME/.ok" ]; then
    echo "   이미 있습니다"
else
    rm -rf "${ZHOME:?}/${APP_NAME:?}"
    mkdir "$ZHOME/$APP_NAME.new"
    cp "$SRC/deploy/zigbee/package.json" "$SRC/deploy/zigbee/package-lock.json" "$ZHOME/$APP_NAME.new/"
    # 목록의 지문(integrity)과 다른 꾸러미가 하나라도 있으면 npm이 여기서 멈춘다
    install_packages "$ZHOME/$APP_NAME.new"
    chmod -R go-w,a+rX "$ZHOME/$APP_NAME.new"
    # 통신 포트를 여는 부분은 기계어라 이 장치에서 실제로 불러와 본다
    if ! (cd "$ZHOME/$APP_NAME.new" && as_zigbee_user "$ZHOME/$NODE_NAME/bin/node" -e \
        'require("@serialport/bindings-cpp").autoDetect(); require("zigbee2mqtt/package.json")'); then
        echo "받은 프로그램이 이 장치에서 돌지 않습니다(통신 포트 부분)." >&2
        exit 1
    fi
    touch "$ZHOME/$APP_NAME.new/.ok"
    mv -T "$ZHOME/$APP_NAME.new" "$ZHOME/$APP_NAME"
fi
sync
ln -sfnT "$NODE_NAME" "$ZHOME/node"
ln -sfnT "$APP_NAME" "$ZHOME/app"

step "4/5 설정과 서비스 등록"
RUN_USER="$(sed -n 's/^User=//p' "$ROOT/etc/systemd/system/flowrig.service" 2> /dev/null | head -n 1 || true)"
if [ -z "$RUN_USER" ]; then
    echo "flowrig 서비스가 등록돼 있지 않습니다. 먼저 install.sh를 실행하세요." >&2
    exit 1
fi
FLOWRIG_SYSROOT="$ROOT" "$SRC/deploy/system-files.sh" "$SRC" "$RUN_USER"
if [ ! -f "$ETC/zigbee.conf" ]; then
    cat > "$ETC/zigbee.conf" <<'CONF'
# Zigbee 동글을 직접 정할 때만 적는다(보통은 비워 둔다: 꽂힌 동글을 스스로 찾는다)
#   ls -l /dev/serial/by-id/     에서 이름을 볼 수 있다. 고친 뒤:  sudo systemctl restart flowrig-zigbee
#PORT=/dev/serial/by-id/usb-...
# ADAPTER: ZBDongle-P 등 TI 칩은 zstack, ZBDongle-E 등 Silicon Labs 칩은 ember
#ADAPTER=zstack
CONF
    # 화면에서 고를 수 있게 flowrig 서비스 사용자의 것으로 한다(글자로만 읽고 실행하지 않는 파일이다)
    chown_to "$RUN_USER" "$ETC/zigbee.conf"
    chmod 644 "$ETC/zigbee.conf"
fi

step "5/5 서비스 시작"
systemctl daemon-reload
systemctl enable mosquitto.service flowrig-zigbee.service
systemctl restart mosquitto.service
for ((i = 0; i < 10; i++)); do
    if broker_answers; then break; fi
    sleep 1
done
if ! broker_answers; then
    echo "중계(mosquitto)가 응답하지 않습니다. 기록을 보세요:  journalctl -u mosquitto -n 30" >&2
    exit 1
fi
# 이 장치 안(127.0.0.1)에서만 열려 있는지 실제로 본다: 밖에 열리면 다른 기기에서 펌프를 켤 수 있다
if [ "$(broker_listeners | sort -u)" != "127.0.0.1:1883" ]; then
    systemctl disable --now flowrig-zigbee.service || true
    echo "중계(mosquitto)가 이 장치 안에서만 열려 있는지 확인하지 못해 멈춥니다: $(broker_listeners | tr '\n' ' ')" >&2
    exit 1
fi
systemctl restart flowrig-zigbee.service
# 예전 판의 폴더를 치운다
for dir in "${ZHOME:?}"/node-* "${ZHOME:?}"/app-*; do
    case "$(basename "$dir")" in "$NODE_NAME"|"$APP_NAME") ;; *) rm -rf "${dir:?}" ;; esac
done

# --- 마무리 점검 ------------------------------------------------------------------
check ok "중계(mosquitto)가 이 장치 안에서만 응답합니다"
echo "Zigbee 동글과 통신하기를 기다립니다(최대 ${FLOWRIG_WAIT_S:-40}초)…"
field() {   # field <이름>: start.py가 남긴 상태 파일의 값
    python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' \
        "$ROOT/run/flowrig-zigbee/status.json" "$1" 2> /dev/null || true
}
ONLINE=0
for ((i = 0; i < ${FLOWRIG_WAIT_S:-40}; i += 3)); do
    sleep "${FLOWRIG_TICK_S:-1}"
    case "$(field state)" in
        started) case "$(bridge_state || true)" in *'"online"'*) ONLINE=1; break ;; esac ;;
        no_dongle|choose_*|bad_override|no_permission) break ;;
    esac
done
STATE="$(field state)"
if [ "$ONLINE" = 1 ]; then
    check ok "Zigbee 동글과 통신합니다: $(field port) ($(field adapter))"
elif [ "$STATE" = no_dongle ]; then
    check info "Zigbee 동글이 아직 꽂혀 있지 않습니다. 꽂으면 스스로 찾습니다(다시 설치할 필요 없음)."
elif [ "$STATE" = started ] && [ -n "$(field firmware)" ]; then
    check no "$(field firmware)"
elif [ "$STATE" = started ]; then
    check no "Zigbee 동글이 응답하지 않습니다: $(field port) ($(field adapter)). 동글의 종류나 펌웨어를 확인하세요:  journalctl -u flowrig-zigbee -n 50"
else
    check no "Zigbee 통신이 시작되지 않았습니다. $(field message)  기록:  journalctl -u flowrig-zigbee -n 50"
fi
RESULT_LINE="펌프 통신 프로그램 설치를 마쳤습니다."
FOOTER+=("다음: 화면의 설정 > 설치·점검 > 펌프 연결에서 차단기를 연결하고 켜기·끄기를 확인합니다.")
FOOTER+=("장치가 멎었을 때 스스로 다시 켜는 기능은 재부팅한 뒤부터 됩니다:  sudo reboot")
