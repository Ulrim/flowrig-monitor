#!/bin/bash
# 화면 흐름 점검을 한 번에 돌린다: 모의 프로그램을 빈 포트에 띄우고 → 실제 브라우저(Playwright)로
# 본체 화면 크기(800×480 터치)와 PC 크기(1280×720)에서 눌러 보고 → 프로그램을 내린다.
#
#   tools/run_e2e.sh                정상 상태의 화면 흐름
#   tools/run_e2e.sh --fault        센서 고장 스위치를 켠 상태의 화면 흐름(경보 쪽 확인)
#   tools/run_e2e.sh --pump         펌프 화면(차단기 연결부터 끄기, 자동 정지, 다른 기기까지)
#   tools/run_e2e.sh --all          위 셋을 차례로
#   tools/run_e2e.sh --shots [폴더] 사용설명서 그림(docs/img/*.png)을 다시 만든다
#
# 고를 수 있는 것(환경 변수)
#   PYTHON=…           프로그램을 띄울 파이썬(기본: .venv/bin/python, 없으면 python3)
#   FLOWRIG_E2E_SHOTS=폴더   화면 갈무리를 남길 폴더(점검할 때 화면마다 한 장)
#   ONLY=키보드,시험    화면 흐름의 일부만 돌린다(tests/e2e/screen_flow.js 참고)
#
# 필요한 것: Node.js와 Playwright(chromium).  npm install playwright && npx playwright install chromium
# 설정과 자료는 임시 폴더에 새로 만들고 끝나면 지운다. 쓰던 설정·자료는 건드리지 않는다.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
MODE="${1:-normal}"
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
    if [ -x "$REPO/.venv/bin/python" ]; then PY="$REPO/.venv/bin/python"; else PY=python3; fi
fi
# 한글 파일 이름과 글자를 다루려면 UTF-8 로캘이어야 한다
case "${LANG:-}" in *UTF-8*|*utf8*) ;; *) export LANG=C.UTF-8 ;; esac

case "$MODE" in
    -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    normal|--fault|--pump|--all|--shots) ;;
    *) echo "모르는 인자입니다: $MODE  (--fault, --pump, --all, --shots)" >&2; exit 1 ;;
esac

if ! command -v node > /dev/null; then
    echo "node가 없습니다. Node.js와 Playwright를 설치한 뒤 다시 실행하세요." >&2
    exit 2
fi
if ! node -e 'require("playwright")' 2> /dev/null; then
    echo "Playwright가 없습니다:  npm install playwright && npx playwright install chromium" >&2
    echo "(다른 곳에 설치했으면 NODE_PATH로 알려 주세요)" >&2
    exit 2
fi

free_port() {
    "$PY" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}

if [ "$MODE" = "--shots" ]; then
    # 그림 만들기는 스크립트가 모의 프로그램을 스스로 띄웠다 내린다(정상 → 경보 → 꺼졌다 켜짐 → 펌프)
    PYTHON="$PY" exec node "$REPO/tests/e2e/manual_shots.js" "${2:-$REPO/docs/img}" "$(free_port)"
fi

WORK="$(mktemp -d)"
SIM_PID=""
cleanup() {
    if [ -n "$SIM_PID" ]; then
        kill "$SIM_PID" 2> /dev/null || true
        wait "$SIM_PID" 2> /dev/null || true
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT

APP=(-m flowrig)
run_flow() {   # run_flow <이름> [환경 변수=값 ...]: 새 설정·빈 자료 폴더로 띄우고 화면 흐름을 돌린다
    local name="$1" port dir shots=() code=0
    shift
    port="$(free_port)"
    dir="$WORK/$name"
    mkdir -p "$dir/data"
    sed -e "s|^data_dir:.*|data_dir: $dir/data|" -e "s/port: 8080/port: $port/" \
        -e 's|^  url: ""|  url: "http://127.0.0.1:9"|' \
        -e "s/lan_access: false/lan_access: ${LAN:-false}/" \
        -e "s/min_off_s: 30 /min_off_s: ${MIN_OFF:-30} /" \
        "$REPO/config/config.example.yaml" > "$dir/config.yaml"
    echo "== 화면 흐름 점검 ($name): 모의 프로그램을 포트 $port 에 띄웁니다"
    (cd "$REPO" && exec env "$@" "$PY" "${APP[@]}" --config "$dir/config.yaml") > "$dir/sim.log" 2>&1 &
    SIM_PID=$!
    local i
    for ((i = 0; i < 60; i++)); do
        if "$PY" -c 'import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=1)' \
            "http://127.0.0.1:$port/api/status" 2> /dev/null; then break; fi
        if ! kill -0 "$SIM_PID" 2> /dev/null; then
            echo "모의 프로그램이 뜨지 않았습니다:" >&2
            cat "$dir/sim.log" >&2
            return 1
        fi
        sleep 0.5
    done
    if [ -n "${FLOWRIG_E2E_SHOTS:-}" ]; then
        mkdir -p "$FLOWRIG_E2E_SHOTS/$name"
        shots=("$FLOWRIG_E2E_SHOTS/$name")
    fi
    node "$REPO/tests/e2e/screen_flow.js" "http://127.0.0.1:$port" "${shots[@]}" || code=$?
    kill "$SIM_PID" 2> /dev/null || true
    wait "$SIM_PID" 2> /dev/null || true
    SIM_PID=""
    if [ "$code" != 0 ]; then
        echo "-- 프로그램 기록의 끝부분 ($name)" >&2
        tail -n 20 "$dir/sim.log" >&2
    fi
    return "$code"
}

run_pump() {   # 펌프는 기다리는 시간을 줄인 프로그램으로 확인한다
    local APP=("$REPO/tests/e2e/pump_sim.py")
    LAN=true MIN_OFF=10 E2E_PUMP=1 run_flow pump   # 다른 기기에서 본 화면도 확인하므로 바깥 주소를 연다
}

case "$MODE" in
    normal) run_flow normal ;;
    --pump) run_pump ;;
    --fault) run_flow fault FLOWRIG_SIM_WIRE_BREAK=PT1 FLOWRIG_SIM_NO_RESPONSE=FT1 FLOWRIG_SIM_TEMP_NO_RESPONSE=TT2 ;;
    --all)
        run_flow normal
        run_flow fault FLOWRIG_SIM_WIRE_BREAK=PT1 FLOWRIG_SIM_NO_RESPONSE=FT1 FLOWRIG_SIM_TEMP_NO_RESPONSE=TT2
        run_pump
        ;;
    -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//' ;;
    *) echo "모르는 인자입니다: $MODE  (--fault, --pump, --all, --shots)" >&2; exit 1 ;;
esac
