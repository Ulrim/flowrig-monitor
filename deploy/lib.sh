#!/bin/bash
# install.sh, install-pump.sh, update.sh가 함께 쓰는 함수. 직접 실행하지 않는다(source로 읽는다).
#
# 설치 구조
#   /opt/flowrig-releases/<판 폴더>/   판마다 따로 둔 프로그램 + 파이썬 환경(.venv) + VERSION
#   /opt/flowrig -> 위 폴더 중 하나     지금 쓰는 판을 가리키는 링크. 이 링크만 바꿔서 판을 바꾼다
#
# 새 판은 옆 폴더에 끝까지 만들어 놓은 뒤 링크를 한 번에 바꾸므로, 도중에 전원이 나가도
# 쓰던 판은 그대로 남는다. 모두 root 소유라서 서비스 사용자는 고칠 수 없다.
#
# 부르는 쪽에서 정해 둘 변수: APP, RELEASES, WORK

# 복사하지 않는 것
EXCLUDES=(--exclude '.git' --exclude '.venv' --exclude 'data' --exclude '__pycache__'
    --exclude '.pytest_cache' --exclude '.ruff_cache' --exclude 'node_modules'
    --exclude 'config/config.yaml' --exclude 'VERSION')

SEMVER_RE='^v[0-9]+\.[0-9]+\.[0-9]+$'

# --- 판 정보 -------------------------------------------------------------------
# VERSION 파일: "<커밋> <설치 시각> <태그 또는 ->"  (옛 파일은 앞의 두 칸만 있다)
version_field() {   # version_field <폴더> <칸 번호>
    cut -d' ' -f"$2" "$1/VERSION" 2>/dev/null | head -n 1 || true
}
current_version() { version_field "$APP" 1; }
current_tag() {
    local tag; tag=$(version_field "$APP" 3)
    [[ "$tag" =~ $SEMVER_RE ]] && echo "$tag"
    return 0
}
program_version() {   # program_version <폴더>: 프로그램에 적힌 판 번호(v1.2.3). 읽지 못하면 빈 값
    local num; num=$(sed -n 's/^__version__ = "\([0-9.]*\)".*/v\1/p' "$1/src/flowrig/__init__.py" 2>/dev/null | head -n 1)
    [[ "$num" =~ $SEMVER_RE ]] && echo "$num"
    return 0
}
write_version() {   # write_version <폴더> <커밋> <태그 또는 ->   (판 폴더를 다 만든 뒤 마지막에 쓴다)
    local tmp="$1/.VERSION.tmp"
    echo "$2 $(date -Iseconds) ${3:--}" > "$tmp" && chmod 644 "$tmp" && mv -T "$tmp" "$1/VERSION"
}
version_newer() {   # version_newer <a> <b>: 태그 a가 b보다 높은 판인가
    [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" = "$1" ]
}

# --- 판 폴더 -------------------------------------------------------------------
current_release() {   # 지금 쓰는 판 폴더. 옛 구조(링크가 아닌 폴더)이면 빈 값
    if [ -L "$APP" ]; then readlink -f "$APP"; fi
    return 0
}
new_release_dir() {   # new_release_dir <태그 또는 dev> <커밋>
    # 이미 있는 폴더(지금 쓰는 판일 수 있다)와 절대 겹치지 않게 한다
    local base dir n=1
    base="$RELEASES/${1}-${2:0:12}-$(date +%Y%m%d%H%M%S)"
    dir="$base"
    while [ -e "$dir" ]; do n=$((n + 1)); dir="$base-$n"; done
    echo "$dir"
}
own_root() {   # 서비스 사용자가 고칠 수 없게 한다
    chown -R root:root "$1" && chmod -R go-w "$1"
}
stage_source() {   # stage_source <원본> <새 판 폴더>: 프로그램 파일을 새 폴더에 복사한다
    mkdir -p "$2" || return 1
    # 원본 폴더의 권한이 좁아도(umask 077 등) 서비스 사용자가 읽을 수 있게 맞춘다
    rsync -a --delete --no-owner --no-group --chmod=a+rX,u+w,go-w "${EXCLUDES[@]}" "$1"/ "$2"/ || return 1
    chmod +x "$2"/deploy/*.sh "$2"/tools/*.py 2>/dev/null || true
    own_root "$2"
}

# --- 파이썬 환경 ----------------------------------------------------------------
dep_list() {   # pyproject.toml에 적힌 실행용 꾸러미 목록(한 줄에 하나)
    python3 - "$1/pyproject.toml" <<'PY'
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    print("\n".join(tomllib.load(f)["project"]["dependencies"]))
PY
}
deps_fingerprint() {   # 꾸러미 구성이 같은지 견줄 값: 목록 + 고정 판 + 파이썬 판
    {
        dep_list "$1" || return 1
        grep -v '^[[:space:]]*\(#\|$\)' "$1/deploy/constraints.txt" 2>/dev/null
        python3 -c 'import sys; print(sys.version_info[:2])'
    } | sha256sum | cut -d' ' -f1
}
make_venv() { python3 -m venv "$1"; }
pip_install() {   # pip_install <새 판 폴더>: 고정한 판으로 꾸러미를 받는다
    local dir="$1" deps wheels="${FLOWRIG_WHEELS:-$WORK/wheels}" args=()
    mapfile -t deps < <(dep_list "$dir")
    [ "${#deps[@]}" -gt 0 ] || return 1
    [ -f "$dir/deploy/constraints.txt" ] && args+=(-c "$dir/deploy/constraints.txt")
    # 바퀴 파일을 미리 넣어 둔 폴더가 있으면 인터넷 없이 거기서만 설치한다
    if compgen -G "$wheels/*.whl" > /dev/null; then
        args+=(--no-index --find-links "$wheels")
    fi
    PIP_CACHE_DIR="$WORK/pip-cache" PIP_DISABLE_PIP_VERSION_CHECK=1 \
        "$dir/.venv/bin/python" -m pip install --quiet --no-input --only-binary=:all: \
        "${args[@]}" "${deps[@]}"
}
install_deps() {   # install_deps <새 판 폴더> <지금 판 폴더 또는 빈 값>
    # 새 판 폴더에 파이썬 환경을 만든다. 꾸러미 구성이 지금 판과 같으면 그 환경을 그대로
    # 베껴 쓰므로 인터넷(PyPI)이 필요 없다. 프로그램 자체는 빌드하지 않고 소스 경로를 건다.
    local new="$1" cur="${2:-}" fp site
    fp=$(deps_fingerprint "$new") || return 1
    rm -rf "$new/.venv"
    if [ -n "$cur" ] && [ -x "$cur/.venv/bin/python" ] \
        && [ "$(cat "$cur/.venv/.flowrig-deps" 2>/dev/null)" = "$fp" ]; then
        echo "   꾸러미 구성이 같아 지금 환경을 그대로 씁니다(인터넷 불필요)"
        # 같은 디스크면 파일을 다시 쓰지 않고 이름만 하나 더 붙인다(SD 카드 쓰기를 줄인다)
        cp -al "$cur/.venv" "$new/.venv" 2>/dev/null \
            || { rm -rf "$new/.venv"; cp -a "$cur/.venv" "$new/.venv"; } || return 1
        rm -f "$new/.venv/.flowrig-deps"
    else
        echo "   꾸러미를 새로 받습니다(인터넷 필요)"
        make_venv "$new/.venv" || return 1
        pip_install "$new" || return 1
    fi
    site=$("$new/.venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])') || return 1
    # 프로그램은 이 판 폴더의 src에서 바로 읽는다 (다른 판과 이어진 파일을 고치지 않게 새로 만든다)
    rm -f "$site/flowrig.pth"
    echo "$new/src" > "$site/flowrig.pth" || return 1
    # 서비스 사용자는 이 폴더에 쓸 수 없으므로 미리 번역해 둔다(시작이 빨라진다)
    "$new/.venv/bin/python" -m compileall -q "$new/src" > /dev/null 2>&1 || true
    # 환경이 실제로 쓸 수 있는지 확인한 뒤에만 완성으로 표시한다
    (cd / && "$new/.venv/bin/python" -c \
        'import fastapi, paho.mqtt.client, pydantic, pymodbus, serial, uvicorn, websockets, yaml, flowrig.main') || return 1
    echo "$fp" > "$new/.venv/.flowrig-deps"
}

# --- 판 바꾸기 ------------------------------------------------------------------
exchange_paths() {   # 두 경로를 한 번에 맞바꾼다(리눅스 renameat2). 안 되면 1
    python3 - "$1" "$2" <<'PY' 2>/dev/null
import ctypes, os, sys
libc = ctypes.CDLL(None, use_errno=True)
AT_FDCWD, RENAME_EXCHANGE = -100, 2
a, b = (os.fsencode(p) for p in sys.argv[1:3])
sys.exit(0 if libc.renameat2(AT_FDCWD, a, AT_FDCWD, b, RENAME_EXCHANGE) == 0 else 1)
PY
}
switch_to() {   # switch_to <판 폴더> [옛 구조의 폴더를 옮겨 둘 자리]
    # $APP 링크를 새 판으로 한 번에 바꾼다. 어느 순간에 끊겨도 $APP은 온전한 판을 가리킨다.
    local target="$1" legacy="${2:-}" tmp="$APP.new"
    [ -f "$target/VERSION" ] || return 1
    if [ -L "$tmp" ]; then rm -f "$tmp"; fi
    [ ! -e "$tmp" ] || return 1
    ln -s "$target" "$tmp" || return 1
    if [ -d "$APP" ] && [ ! -L "$APP" ]; then
        # 옛 구조: $APP이 진짜 폴더다. 링크와 맞바꾼 뒤 옛 폴더를 판 폴더 자리로 옮긴다.
        [ -n "$legacy" ] || legacy="$RELEASES/legacy-$(date +%Y%m%d%H%M%S)"
        if exchange_paths "$APP" "$tmp"; then
            mv -T "$tmp" "$legacy"
        else
            mv -T "$APP" "$legacy" && mv -T "$tmp" "$APP"
        fi
    else
        mv -T "$tmp" "$APP"
    fi
    sync -f "$APP" 2>/dev/null || sync
}
prune_releases() {   # prune_releases <남길 폴더>...: 나머지 판 폴더를 지운다
    local d keep k
    for d in "$RELEASES"/*/; do
        [ -d "$d" ] || continue
        d=$(readlink -f "$d"); keep=0
        for k in "$@"; do
            if [ -n "$k" ] && [ "$d" = "$k" ]; then keep=1; fi
        done
        [ "$keep" = 1 ] || rm -rf "$d"
    done
}
remember_previous() { echo "$1" > "$RELEASES/.previous"; }
previous_release() {
    local p; p=$(cat "$RELEASES/.previous" 2>/dev/null || true)
    if [ -n "$p" ] && [ -f "$p/VERSION" ] && [ "$p" != "$(current_release)" ]; then echo "$p"; fi
    return 0
}

# --- 믿을 수 있는 파일인가 --------------------------------------------------------
trusted_file() {   # 이 스크립트를 돌리는 계정(root) 소유이고, 링크가 아니며, 남이 쓸 수 없는 보통 파일
    [ -f "$1" ] && [ ! -L "$1" ] && [ -O "$1" ] && [ -z "$(find "$1" -maxdepth 0 -perm /022)" ]
}

# --- 설정 파일 만들기 (install.sh) ------------------------------------------------
make_config() {   # make_config <예시 파일> <만들 파일> <데이터 폴더> <외부 저장 1|0>
    # 예시 설정에서 장치용 설정을 만든다: 실제 장비 모드, 데이터 폴더, 다른 기기 접속 허용.
    # 외부 저장(인터넷 너머 저장소로 올리기)은 설치하는 사람이 고른 대로 한다.
    # 펌프 묶음(pump:)은 적지 않는다: 없으면 기본값으로 돌고, 차단기를 연결할 때 프로그램이 적는다.
    # 적어 두면 펌프를 모르는 옛 판으로 돌아갈 때 '알 수 없는 항목'이라며 프로그램이 뜨지 않는다.
    local cloud=false
    [ "$4" = 1 ] && cloud=true
    awk '
        /^pump:/ {
            print "# 펌프: 화면의 설정 > 설치·점검 > 펌프 연결에서 차단기를 연결하면 저절로 적힌다."
            print "# 항목과 기본값은 /opt/flowrig/config/config.example.yaml에 있다."
            skip = 1; next
        }
        skip && /^[^ \t]/ { skip = 0; print "" }
        !skip' "$1" | sed -e 's|^mode: sim .*|mode: real            # real \| sim|' \
        -e "s|^data_dir: .*|data_dir: $3|" \
        -e 's|lan_access: false|lan_access: true |' \
        -e "/^cloud:/,/^\$/s|enabled: false|enabled: $cloud|" \
        > "$2"
}
check_config() {   # check_config <파이썬> <설정 파일> <데이터 폴더> <외부 저장 1|0>: 만든 설정이 뜻대로인가
    "$1" - "$2" "$3" "$4" <<'PY'
import sys
from flowrig.config import load_config

cfg = load_config(sys.argv[1])
want_cloud = sys.argv[3] == "1"
problems = []
if cfg.mode != "real":
    problems.append(f"mode가 real이 아니다: {cfg.mode}")
if str(cfg.data_dir) != sys.argv[2]:
    problems.append(f"data_dir가 다르다: {cfg.data_dir}")
if not cfg.server.lan_access:
    problems.append("server.lan_access가 꺼져 있다")
if bool(cfg.cloud.enabled) != want_cloud:
    problems.append(f"cloud.enabled가 고른 값과 다르다: {cfg.cloud.enabled}")
if problems:
    print("\n".join(problems), file=sys.stderr)
    sys.exit(1)
PY
}
set_ini() {   # set_ini <파일> <구역> <키> <값>: ini 파일의 값을 바꾸거나 더한다(다른 줄은 그대로)
    local file="$1" tmp
    tmp=$(mktemp "$file.XXXXXX") || return 1
    [ -f "$file" ] || : > "$file"
    awk -v sec="[$2]" -v key="$3" -v val="$4" '
        function emit() { if (insec && !done) { print key "=" val; done = 1 } }
        /^\[/ { emit(); insec = ($0 == sec); if (insec) seen = 1 }
        insec && index($0, key "=") == 1 { if (!done) { print key "=" val; done = 1 } next }
        { print }
        END { emit(); if (!seen) { print sec; print key "=" val } }' "$file" > "$tmp" \
        && cat "$tmp" > "$file"
    rm -f "$tmp"
}

# --- 진행 기록: 끝에 한눈에 보여 준다 (install.sh, install-pump.sh) ----------------------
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

# --- 지금 멈추면 안 되는 일 -------------------------------------------------------
busy_kind() {   # 표준 입력의 /api/status를 읽어 test(시험 중), pump(펌프가 꺼진 것이 확인되지 않음) 또는 빈 줄을 낸다
    # 읽을 것이 없으면(프로그램이 응답하지 않으면) 빈 줄. pump 항목이 없는 장치·옛 판은 시험만 본다
    "${1:-python3}" -c '
import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
if d.get("test") or d.get("interrupted"):
    print("test")
elif (d.get("pump") or {}).get("blocks_update"):
    print("pump")' 2>/dev/null
}

# --- 펌프 차단기 통신 프로그램 (install-pump.sh로 따로 설치한다) -----------------------
#   /opt/flowrig-zigbee/node -> node-<판>       Node.js (시스템의 node와 따로 둔다)
#   /opt/flowrig-zigbee/app  -> app-<목록 지문>  Zigbee2MQTT와 딸린 꾸러미
pump_home() { echo "${FLOWRIG_SYSROOT:-}/opt/flowrig-zigbee"; }
pump_installed() { [ -e "$(pump_home)/app" ]; }
pump_app_name() {   # pump_app_name <판 폴더>: 그 판이 쓰려는 통신 프로그램 폴더 이름
    echo "app-$(sha256sum "$1/deploy/zigbee/package-lock.json" | cut -c1-12)"
}
pump_current() {   # pump_current <판 폴더>: 설치된 통신 프로그램이 그 판의 고정 목록과 같은가
    [ "$(readlink "$(pump_home)/app" 2>/dev/null)" = "$(pump_app_name "$1" 2>/dev/null)" ]
}
