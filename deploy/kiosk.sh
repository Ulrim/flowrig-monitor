#!/bin/bash
# 로그인 후 자동 실행: 화면을 가로로 돌리고 Chromium을 전체화면으로 띄운다.
# 설정은 /etc/flowrig/kiosk.conf 에서 바꾼다.
#
# 처음에는 장치 안의 대기 화면(wait.html, "프로그램을 시작하는 중입니다")을 연다. 대기 화면은
# 프로그램이 응답할 때까지 계속 다시 확인하다가 응답하면 본 화면으로 넘어간다. 그래서 프로그램이
# 늦게 뜨거나 잠시 죽어 있어도 브라우저의 영문 오류 화면이 남지 않는다.

APP="${FLOWRIG_APP:-/opt/flowrig}"
ETC="${FLOWRIG_ETC:-/etc/flowrig}"
ROTATE=auto                       # 화면 회전: auto | 90 | 270 | 180 | normal
                                  # auto: 세로형 화면(Touch Display 2)이면 90, 가로형(구형 7인치)이면 그대로
URL=""                            # 비워 두면 설정(config.yaml)의 포트로 이 장치의 프로그램을 연다

# 두 번 실행돼도 하나만 남긴다
exec 9>"${XDG_RUNTIME_DIR:-/tmp}/flowrig-kiosk.lock"
flock -n 9 || exit 0

# 이 스크립트는 로그인한 사용자 권한으로 돈다(root가 아니다)
# shellcheck disable=SC1091
[ -r "$ETC/kiosk.conf" ] && . "$ETC/kiosk.conf"

if [ -z "$URL" ]; then
    PORT=$("$APP/.venv/bin/python" -c 'import sys, yaml; print(int((yaml.safe_load(open(sys.argv[1])).get("server") or {}).get("port", 8080)))' \
        "$ETC/config.yaml" 2>/dev/null) || PORT=8080
    URL="http://127.0.0.1:${PORT:-8080}/"
fi

# 한글 파일명 저장 등을 위해 UTF-8 로캘을 보장한다
case "${LANG:-}" in *UTF-8*|*utf8*) ;; *) export LANG=C.UTF-8 ;; esac

# 화면 회전. 데스크톱에서는 터치 좌표가 함께 돌아간다. (Wayland 데스크톱에서만 한다)
OUTPUT=""
if [ -n "${WAYLAND_DISPLAY:-}" ] && command -v wlr-randr >/dev/null 2>&1; then
    for _ in $(seq 1 20); do
        OUTPUT=$(wlr-randr 2>/dev/null | awk '/^DSI-/ {print $1; exit}')
        [ -n "$OUTPUT" ] && break
        sleep 0.5
    done
    if [ -n "$OUTPUT" ] && [ "$ROTATE" = auto ]; then
        # 지금 해상도가 세로로 길면 가로로 돌린다
        MODE=$(wlr-randr 2>/dev/null | awk -v out="$OUTPUT" '
            $1 == out { on = 1; next } /^[^ ]/ { on = 0 }
            on && /current/ { print $1; exit }')
        W=${MODE%x*}; H=${MODE#*x}
        if [ -n "$MODE" ] && [ "$H" -gt "$W" ] 2>/dev/null; then ROTATE=90; else ROTATE=normal; fi
    fi
    if [ -n "$OUTPUT" ]; then
        wlr-randr --output "$OUTPUT" --transform "$ROTATE"
    fi
fi

BROWSER=$(command -v chromium || command -v chromium-browser)
if [ -z "$BROWSER" ]; then
    echo "chromium을 찾지 못했습니다" >&2
    exit 1
fi

# 대기 화면에 넘겨줄 주소(주소 글자를 안전하게 바꾼다)
ENCODED=$(printf '%s' "$URL" | sed -e 's/%/%25/g' -e 's/&/%26/g' -e 's/#/%23/g' -e 's/?/%3F/g' -e 's/ /%20/g')
START="file://$APP/deploy/wait.html?to=$ENCODED"
[ -r "$APP/deploy/wait.html" ] || START="$URL"

# 데스크톱이 Wayland(labwc)이면 그에 맞추고, X11이면 기본값으로 띄운다
PLATFORM=()
[ -n "${WAYLAND_DISPLAY:-}" ] && PLATFORM=(--ozone-platform=wayland)

PROFILE="$HOME/.config/flowrig-kiosk"
mkdir -p "$PROFILE"

while true; do
    # 비정상 종료 뒤의 '복원하시겠습니까' 창, 번역·내려받기·기본 브라우저 안내가 뜨지 않게 한다.
    # (내려받기 차단은 /etc/chromium/policies/managed/flowrig.json 정책으로 한다)
    "$BROWSER" --kiosk "$START" \
        --user-data-dir="$PROFILE" \
        "${PLATFORM[@]}" \
        --no-first-run --no-default-browser-check --noerrdialogs --disable-infobars \
        --disable-session-crashed-bubble --hide-crash-restore-bubble \
        --disable-features=Translate,TranslateUI \
        --disable-pinch --overscroll-history-navigation=0 \
        --check-for-update-interval=31536000 --disable-component-update \
        --password-store=basic
    [ -n "${FLOWRIG_KIOSK_ONCE:-}" ] && break   # 시험용
    sleep 2   # 브라우저가 죽으면 다시 띄운다
done
