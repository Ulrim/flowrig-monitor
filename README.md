# flowrig — 수류 시험장치 모니터링

샤워필터 시험용 순환 수류 시험장치의 모니터링 프로그램이다. 라즈베리파이 4와 구형 공식 7인치 터치 화면(800×480)에서 돌며,
센서 값을 1초마다 읽어 저장하고 화면에 보여 준다. Zigbee 차단기를 연결하면 본체 화면에서 **펌프를 켜고 끄고**, 압력이 높거나 물이 끊기면 스스로 멈춘다.
펌프를 연결하지 않으면 보고 기록만 한다. 밸브는 제어하지 않는다.

- 버전 1.0.0. 바뀐 내용은 [`CHANGELOG.md`](CHANGELOG.md)
- **아직 실제 라즈베리파이에서 돌려 보지 못했다.** 모의 장치와 자동 시험으로만 확인했다. 펌프 제어도 진짜 동글·차단기·펌프로는 한 번도 해 보지 않았다. 장치에서 확인할 항목은 [`docs/운영.md`](docs/운영.md)의 출하 전 장치 점검표에 있다.
- 화면의 펌프 정지는 **비상 정지가 아니다.** 기계식 압력 스위치와 비상 정지 단추를 따로 단다([`docs/펌프_제어.md`](docs/펌프_제어.md))
- 라이선스: **정하지 않았다**([`NOTICE`](NOTICE)). 함께 쓰는 남의 소프트웨어는 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)

| 문서 | 볼 사람 | 내용 |
|---|---|---|
| [`docs/빠른안내.md`](docs/빠른안내.md) | 작업자 | 한 장 요약: 켜기, 시험, 기록 꺼내기, 끄기, 경보 |
| [`docs/사용설명서.md`](docs/사용설명서.md) | 작업자 | 화면 사용법(그림 포함) |
| [`docs/펌프_제어.md`](docs/펌프_제어.md) | 작업자·설치 담당자 | 펌프 켜고 끄기, 자동 정지, 준비물, 배선, 차단기 연결하기, 한계 |
| [`docs/운영.md`](docs/운영.md) | 설치 담당자·관리자 | 처음 설치, 센서 연결, 업데이트, 출시 절차, 백업, 문제 해결, 장치 점검표 |
| [`docs/요청서_대비_변경.md`](docs/요청서_대비_변경.md) | 고객·검수자 | 고객 요청서와 달라진 점 |
| [`cloud/README.md`](cloud/README.md) | 저장소 관리자 | 인터넷 저장소(Supabase)와 웹 화면 관리 |
| `모니터링_프로그램_개발_요청서_Claude_Code용.md` | | 처음 받은 고객 요청서(그대로 둠) |

## 설치 (라즈베리파이)

Raspberry Pi OS (Legacy, 64-bit) Bookworm 데스크톱 판에서:

```bash
git clone https://github.com/ulrim/flowrig-monitor.git
cd flowrig-monitor
sudo ./deploy/install.sh
sudo reboot
```

설치하면 **인터넷 저장(시험 기록을 인터넷 너머 저장소로 올리기)과 자동 업데이트가 켜진다.**
인터넷 저장을 끄고 설치하려면 `sudo ./deploy/install.sh --cloud=off`. SD 카드 만들기부터 센서 연결까지의 순서는 [`docs/운영.md`](docs/운영.md) 1절.

펌프를 화면에서 켜고 끄려면 `sudo ./deploy/install.sh --pump`(나중에 더할 때는 `sudo /opt/flowrig/deploy/install-pump.sh`).
배선과 차단기 연결은 [`docs/펌프_제어.md`](docs/펌프_제어.md).

## 개발 실행 방법

Python 3.11 이상. 장치는 3.11이므로 3.11에서도 시험한다. Windows·macOS·Linux 어디서나 모의 모드로 실행된다.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -c deploy/constraints.txt -e ".[dev]"
cp config/config.example.yaml config/config.yaml
```

`deploy/constraints.txt`는 장치에 설치되는 꾸러미 판을 고정한다. 판을 올릴 때는 이 파일을 고치고 모든 시험을 다시 돌린다.

검사와 시험(CI `.github/workflows/ci.yml`이 같은 것을 돌린다):

```bash
ruff check .
ruff format --check .
pytest -q -W error      # 빠른 시험
pytest -m slow          # 60초 주기 오차 시험 (±50 ms 이내)
tools/run_e2e.sh        # 화면 흐름 점검 (아래)
```

- 빠른 시험은 6분쯤 걸린다. `tests/test_pump_mqtt.py`(펌프 통신을 처음부터 끝까지)는 `mosquitto`가 있을 때만 돌고 없으면 건너뛴다: `sudo apt install mosquitto`.
- `tests/test_cloud_sql.py`는 PostgreSQL(`initdb`, `postgres`)이 있을 때만 돌고 없으면 건너뛴다.
- 셸 스크립트 검사(`shellcheck`)는 `shellcheck`가 있을 때만 돈다.

### 화면 흐름 점검 (Playwright)

Node.js와 Playwright(Chromium)가 필요하다: `npm install playwright && npx playwright install chromium`.

```bash
tools/run_e2e.sh            # 정상 상태
tools/run_e2e.sh --fault    # 센서 고장을 켠 상태
tools/run_e2e.sh --pump     # 펌프: 차단기 연결부터 켜고 끄기, 자동 정지까지
tools/run_e2e.sh --all      # 위 셋을 차례로
tools/run_e2e.sh --shots    # 사용설명서 그림(docs/img)을 다시 만든다
```

스크립트가 빈 포트에 모의 프로그램을 새 설정·빈 자료 폴더로 띄우고, 800×480 터치 화면에서 모니터링·경보·화면 자판·시험·기록·설정·처음 설정·설정 잠금·지우기·1280×720·세로 화면·연결 끊김을 차례로 눌러 본 뒤 프로그램을 내린다.
한 번에 3분쯤, `--pump`는 8분쯤 걸린다. `ONLY=키보드,시험 tools/run_e2e.sh`처럼 일부만 돌릴 수 있고, `FLOWRIG_E2E_SHOTS=폴더`를 주면 단계마다 화면을 찍어 둔다.
`FLOWRIG_E2E=1 pytest tests/test_e2e.py`로 pytest에서도 돌릴 수 있다.

화면을 고쳤으면 `tools/run_e2e.sh --shots`로 그림을 다시 만들고 사용설명서의 글을 맞춘다(`tests/test_docs.py`가 그림 파일과 메뉴 이름을 확인한다).

## 모의 모드 실행

`config/config.yaml`의 `mode`가 `sim`이면 실제 장치 없이 동작한다(예시 파일의 값).

```bash
python -m flowrig
```

브라우저에서 <http://127.0.0.1:8080/>을 열면 화면이 보인다. 화면은 가로 1280 기준으로 짜여 있고 다른 크기에서는 통째로 늘거나 줄어든다
(장치는 800×480). 모의 모드에서만 API 문서가 <http://127.0.0.1:8080/docs>에 나온다. 주소 끝에 `?firstrun`을 붙이면 처음 설정 안내가 열린다.

| 인자 | 내용 |
|---|---|
| `--config 경로` | 설정 파일을 직접 지정 |
| `--verbose` | 매 주기 값을 출력. 없으면 60초마다 한 줄 |
| `--duration 초` | 지정한 시간만 실행하고 종료 |

모의 드라이버는 유량 8 L/min 근처, 전단 압력 2.5 bar, 차압이 서서히 증가(필터 막힘), 수온이 서서히 상승하는 값을 만든다.
물리량을 변환 모듈의 원시값으로 되돌려 내보내므로 환산·보정·단선 판정이 실제 장치와 같은 경로를 탄다.

### 오류 재현 스위치

설정 파일의 `sim:` 항목이나 환경 변수로 켠다. 환경 변수가 설정 파일보다 우선한다.

| 설정 | 환경 변수 | 내용 |
|---|---|---|
| `sim.wire_break: [PT1]` | `FLOWRIG_SIM_WIRE_BREAK=PT1` | 해당 채널 전류를 0 mA로(단선). 쉼표로 여러 채널 |
| `sim.no_response: [FT1]` | `FLOWRIG_SIM_NO_RESPONSE=FT1` | 해당 채널 모듈이 응답하지 않음 |
| `sim.over_range: [PT1]` | `FLOWRIG_SIM_OVER_RANGE=PT1` | 해당 채널 전류를 범위 초과로 |
| `sim.temp_no_response: [TT1]` | `FLOWRIG_SIM_TEMP_NO_RESPONSE=TT1` | 해당 수온 센서가 응답하지 않음 |
| `sim.flow_low: true` | `FLOWRIG_SIM_FLOW_LOW=1` | 유량이 경보 기준 아래로 |
| `sim.dp_high: true` | `FLOWRIG_SIM_DP_HIGH=1` | 차압이 경보 기준 위로 |
| `sim.p_in_high: true` | `FLOWRIG_SIM_P_IN_HIGH=1` | 전단 압력이 경보 기준 위로 |
| `sim.temp_spike: true` | `FLOWRIG_SIM_TEMP_SPIKE=1` | 수온이 초당 0.5 ℃씩 최대 30 ℃ 더 오름 |
| `sim.read_delay_ms: 20` | | 모듈 한 번 읽는 데 걸리는 시간 흉내(실제 장치는 약 20 ms) |

펌프를 연결하면(모의 모드에서도 설정 > 설치·점검 > 펌프 연결에서 한다) 프로그램 안의 가짜 차단기가 물의 흐름을 따라 움직이게 한다.
차단기의 고장은 설정 파일의 `pump.sim:` 항목이나, 도는 중에 `POST /api/sim/pump`로 켠다.

| 설정 | 내용 |
|---|---|
| `pump.sim.unreachable` | 차단기가 대답하지 않음 |
| `pump.sim.ignore_commands` | 대답은 하지만 켜고 끄는 명령을 따르지 않음 |
| `pump.sim.keeps_running` | 꺼졌다고 하는데 전력과 물이 계속 흐름(접점이 붙음) |
| `pump.sim.dry_run` | 펌프는 도는데 물이 흐르지 않음 |
| `pump.sim.standby` | 전원은 켜졌는데 펌프가 쉼(대기) |
| `pump.sim.delay_s: 0.2` | 명령이 전해지는 데 걸리는 시간(초) |
| `pump.sim.firmware: standard` | 차단기 자체 타이머의 동작: `standard`, `tuya`(끝나면 거꾸로 켜짐), `none`(없음) |

```bash
curl -X POST -H 'Content-Type: application/json' -d '{"dry_run": true}' http://127.0.0.1:8080/api/sim/pump
```

`toggle`(손잡이를 움직임: `true`/`false`)과 `power_cut`(차단기 전기가 1초 나감)은 이 API에만 있다.
`FLOWRIG_SIM_PUMP=mqtt`를 주면 모의 모드에서도 펌프 통신만은 진짜 MQTT 중계(`pump.mqtt`)로 한다(개발용).

```bash
FLOWRIG_SIM_WIRE_BREAK=PT1 FLOWRIG_SIM_NO_RESPONSE=FT1 python -m flowrig --verbose
```

모의 모드에서는 인터넷 저장을 켜도 프로그램에 들어 있는 실제 저장소 주소로는 올리지 않는다(가짜 장치가 진짜 장치의 자리를 차지하지 않게).
화면에는 「모의 모드라 올리지 않음」으로 나온다. `cloud.url`에 적은 다른 주소(시험용 저장소)는 그대로 쓴다.
꼭 실제 저장소에 올려야 할 때만 `FLOWRIG_SIM_CLOUD=1`을 준다.

## 수집과 환산

- 주기(기본 1초)마다 변환 모듈(압력 2, 유량 1)을 차례로 읽는다. 모듈마다 `reads_per_sample`회 읽어 평균한다.
  모듈 하나가 실패해도 나머지는 계속 읽는다
- 수온은 별도 스레드가 계속 읽어 최신값을 유지한다
- 환산: `mA = (raw − 30000) / 249` → `mA × cal_gain + cal_offset_mA` → `(mA − 4) / 16 × (max − min) + min + zero`. 압력은 bar로 통일해 저장한다
- 보정 후 전류가 `wire_break_mA` 미만이면 단선, `over_range_mA` 초과면 범위 초과이고 값은 빈 값이 된다
- 유량이 `channels.FT1.low_cut`(기본 0.05 L/min) 미만이면 0으로 본다
- 적산 유량은 유량을 실제 흐른 시간으로 적분한다(시계가 아니라 단조 시계 기준). 수집이 오래 멈춘 구간은 최대 5초(또는 3주기) 분량만 더한다
- `mode: real`이면 RS485 모듈과 `/sys/bus/w1/devices`의 DS18B20을 읽는다. 장치가 없어도 멈추지 않고 값이 `--`로 나온다.
  USB-RS485 변환기는 `serial.port: auto`면 스스로 찾고, 뽑혔다 꽂혀도 다시 잡는다

## 펌프 제어

`Zigbee 차단기 ↔ USB 동글 ↔ Zigbee2MQTT(flowrig-zigbee 서비스) ↔ mosquitto(127.0.0.1만) ↔ flowrig`

- **끔이 안전한 상태다.** 켜기는 사람이 본체 화면에서 누를 때만 보낸다. 시작·재연결·정전 복구·경보 해제로는 켜지 않는다
- 명령은 차단기가 새 상태를 **알려 왔을 때만** 성공이다. 켜짐이 10초 안에 확인되지 않으면 끄고, 꺼짐이 확인되지 않으면 끝없이 다시 보내며 경보(`PUMP_STOP_FAIL`)를 낸다
- 감시 스레드가 0.5초마다 최신 측정값으로 정지 조건을 본다. 측정이 5초 멈추거나 판정 중 오류가 나도 끈다. 자동으로 멈추면 사람이 확인하기 전에는 켤 수 없다
- 프로그램이 죽으면 MQTT 유언과 `ExecStopPost`(`python -m flowrig.pump_off`)가 끄기를 보낸다.
  본체의 전기가 나가거나 동글이 빠지면 이 둘도 소용없다. 차단기 자체 타이머는 확인을 통과한 기종에서만 쓴다
- 측정값에 펌프 상태·전력·전류·전압이 함께 저장된다. CSV의 펌프 열과 요약의 펌프 줄은 펌프를 연결하고 한 시험에만 나온다

## 저장

- 기록은 `data_dir`의 `flowrig.db`(SQLite, WAL)에 쌓인다. 주기마다 커밋하므로 전원이 끊겨도 직전 주기까지 남는다
- 측정값의 순서와 경과 시간은 시계와 무관하게 기록한다(시계용 전지가 없어 시계가 뛸 수 있다). 날짜·시각은 표시용이다
- 저장에 실패하면 최대 600주기를 들고 있다가 순서대로 다시 넣고, 「측정값을 저장하지 못하고 있습니다」 경보를 낸다
- 시험 중이 아닐 때의 값도 저장하며 `retention.idle_days`가 지나면 지운다. 시험 기록은 화면에서 지울 때만 지운다
- 남은 공간이 500 MB 미만이면 새 시험을 시작할 수 없다(진행 중인 시험은 계속 기록)
- 시험 중에 프로그램이 꺼지면 다음 시작 때 그 시험이 '전원 꺼짐'(`interrupted`)이 된다. 이어서 기록하거나 종료해야 새 시험을 시작할 수 있다
- 손상된 기록 파일은 `flowrig.db.corrupt-날짜-시각`으로 옮겨 두고 새 파일로 시작한다
- **이 파일에 `VACUUM`을 실행하지 않는다**(기록 순서와 인터넷 저장의 이어 올리기 자리가 어긋난다)
- CSV: UTF-8 BOM, 쉼표 구분, 첫 줄은 한글 머리글. 압력 열은 화면의 표시 단위. 파일명 `시험번호_시편명_YYYYMMDD_HHMM.csv`.
  함께 나오는 `…_요약.csv`에 시험 정보·통계·경보·센서 설정이 들어간다

## 경보

발생은 즉시(유량 낮음만 시험 중 10초 유지), 해제는 5초 이상 정상일 때. 화면에만 표시하고(소리 없음) 기록에 남긴다.

| 코드 | 화면 문구 | 조건 |
|---|---|---|
| `TEMP_HIGH` | 수온이 높습니다 | 수온 ≥ `alarms.temp_high_c` |
| `FLOW_LOW` | 시험 중 유량이 낮습니다 | 시험 중 유량 < `alarms.flow_low_lpm` 이 10초 |
| `DP_HIGH` | 차압이 높습니다 | 차압 > `alarms.dp_high_bar` |
| `PIN_HIGH` | 전단 압력이 높습니다 | 전단 압력 > `alarms.p_in_high_bar` |
| `WIRE_BREAK_<채널>` | … 센서 단선 | 전류 < `alarms.wire_break_mA` |
| `OVER_RANGE_<채널>` | … 센서 범위 초과 | 전류 > `alarms.over_range_mA` |
| `COMM_<채널>` | … 모듈 무응답 | `alarms.module_timeout_s` 동안 응답 없음 |
| `TEMP_COMM_<센서>` | … 센서 무응답 | `alarms.temp_timeout_s` 동안 응답 없음 |
| `STORAGE_FAIL` | 측정값을 저장하지 못하고 있습니다 | 저장이 3번 잇달아 실패 |
| `STORAGE_DAMAGED` | 저장 파일이 손상되었습니다. 프로그램을 다시 시작하세요 | 기록 파일 검사 실패 |
| `DISK_LOW` | 저장 공간이 부족합니다 | 남은 공간 < 500 MB |
| `PUMP_AUTO_<까닭>` | 펌프가 자동으로 멈췄습니다: … | 정지 조건에 걸림(`docs/펌프_제어.md` 4절). 확인을 누르면 풀린다. 꺼진 것이 확인되기 전에는 「펌프를 자동으로 끄는 중입니다: …」로 나오고, 기록에는 「펌프 자동 정지: …」로 남는다 |
| `PUMP_STOP_FAIL` | 펌프가 꺼지지 않습니다. … / 차단기와 연락이 되지 않습니다. … | 끄기가 10초 안에 확인되지 않거나, 꺼진 뒤에도 전력·유량이 남음 |
| `PUMP_UNREACHABLE` | 펌프 차단기와 연락이 되지 않습니다 | 꺼져 있던 차단기가 오래 대답하지 않음 |
| `PUMP_SUPERVISOR` | 펌프 감시 기능이 멈췄습니다 | 감시 스레드가 5초 넘게 멈춤 |

경보마다 한 줄짜리 조치 안내(`advice`)가 붙는다(`src/flowrig/advice.py`).

## API

화면(`src/flowrig/static/`)이 쓰는 API다. 로그인은 없다.

- 본문이 있는 요청은 `Content-Type: application/json`(아니면 415), 본문은 256 KiB까지(413)
- `Host`는 IP 주소, `localhost`, 장치 이름(`.local` 포함), `server.allowed_hosts`만 받는다(아니면 400).
  값을 바꾸는 요청의 `Origin`이 `Host`와 다르면 403
- 오류 본문은 `{"detail": 한국어 설명, "code": 까닭}`. 화면은 `code`로 가르고 `detail`을 보여 준다
- **본체만**: 본체 화면(127.0.0.1)에서 온 요청만 받는다(아니면 403 `local_only`).
  **잠금**: 설정 잠금이 켜져 있으면 `X-Flowrig-Unlock` 머리말에 풀림 표가 있어야 한다(아니면 423 `locked`)

| 경로 | 내용 |
|---|---|
| `GET /api/status`, `WS /ws/live` | 현재값, 진행 중 시험, 경보(조치 안내 포함), 저장 상태, 시계 상태, 버전, 펌프(`pump`, 연결하지 않았으면 `null`). WebSocket은 주기마다 보낸다 |
| `GET /api/samples` | 그래프용 측정값(`from`, `to`, `test_id`, `step`). 1500점 이하로 묶어 준다. `test_id`가 없으면 최근 24시간까지 |
| `GET /api/tests`, `POST /api/tests` | 시험 목록, 시험 시작(`name`, `condition`, `note`, `confirm`). 펌프와 함께: `pump`, `target_duration_s`, `target_volume_l`(본체만) |
| `GET /api/tests/precheck` | 시작 전 점검: 시작할 수 없는 까닭과 경고. 펌프를 연결했으면 `pump`(켤 수 있는지와 까닭) |
| `GET /api/tests/{id}`, `PATCH`, `DELETE` | 시험 조회(요약·경보), 이름·조건·메모 고치기, 지우기(`?confirm=true`, 잠금) |
| `POST /api/tests/{id}/stop`, `POST /api/tests/{id}/resume` | 시험 종료, 전원이 꺼졌던 시험 이어서 기록 |
| `GET /api/tests/{id}/csv`, `GET /api/tests/{id}/summary.csv` | 측정값 CSV(`?report=1`이면 요약을 앞에 붙인 한 파일), 요약 CSV |
| `POST /api/tests/{id}/export` | USB에 저장. USB가 없으면 장치 안(`data_dir/export`)에 보관 |
| `POST /api/tests/export-all` | 기간 안의 시험을 모두 내보내기(뒤에서 돈다) |
| `GET /api/export/targets` | 꽂혀 있는 USB, 보관 중인 파일 수 |
| `GET /api/export/pending`, `DELETE`, `POST /api/export/pending/copy` | 장치 안에 보관한 파일 목록, 지우기, USB로 옮기기 |
| `GET /api/export/job`, `POST /api/export/job/cancel` | 모두 내보내기·백업의 진행 상태, 그만두기 |
| `GET /api/alarms`, `GET /api/alarms/history` | 경보 목록, 지난 경보(쪽 넘김) |
| `GET /api/events` | 바뀐 내역(시작·종료, 설정 변경, 시계, 전원, 백업 등) |
| `GET /api/config`, `PUT /api/config` | 설정 조회, 저장(잠금). 설치 항목은 바꿀 수 없다(422 `install_level`). 시험 중에는 센서 범위·보정을 바꿀 수 없다(409) |
| `POST /api/calibration/zero` | 영점 맞춤(잠금). 시험 중·유량이 있을 때 거부. 펌프를 연결한 장치에서는 펌프가 켜져 있을 때(`pump_running`), 압력 센서가 0에서 0.3 bar 넘게 벗어날 때(`zero_too_large`)도 거부하며 이 둘은 `force`로도 안 된다 |
| `GET /api/calibration/measure`, `POST /api/calibration/current` | 전류 보정: 지금 전류 읽기, 보정값 저장(잠금) |
| `GET /api/pump` | 펌프 상태: `{configured, pump}` |
| `POST /api/pump/on` | 펌프 켜기(본체만). 켜진 것이 확인될 때까지 기다린다(10초쯤). 켤 수 없으면 409와 까닭 목록 `blockers` |
| `POST /api/pump/off` | 펌프 정지(본체만). 기다리지 않는다. `sent`가 `false`면 차단기 손잡이를 내려야 한다 |
| `POST /api/pump/ack` | 자동 정지 확인(본체만). 켜지는 않는다 |
| `GET /api/pump/setup` | 펌프 연결 화면의 상태(본체만). 연결하는 동안 1초마다 부른다. 15초 넘게 부르지 않으면 연결하기를 그만둔다 |
| `POST /api/pump/setup/dongle`, `POST /api/pump/setup/pair`, `POST /api/pump/setup/cancel` | 동글 고르기(`port`, `adapter`), 차단기 연결하기, 그만두기(본체만. 앞의 둘은 잠금) |
| `POST /api/pump/setup/unpair`, `POST /api/pump/setup/memory-ack` | 연결 끊기(`by_hand`: 손잡이를 직접 내렸음), 정전 뒤 동작 안내 확인(본체만, 잠금) |
| `POST /api/pump/check/start`, `POST /api/pump/check/answer` | 켜고 끄기 확인 시작(잠금), 사람의 답 `yes`(본체만) |
| `POST /api/pump/timer-check/start` | 차단기 자체 타이머 확인(본체만, 잠금) |
| `POST /api/sim/pump` | 모의 차단기의 고장 흉내(모의 모드의 본체만) |
| `GET /api/diagnostics` | 모듈·수온 센서별 통신 상태, 수집 주기 통계 |
| `GET /api/modules/scan` | 모듈 찾기의 진행과 마지막 결과(번호, 값, 문제와 할 일) |
| `POST /api/modules/scan` | 연결된 변환 모듈 찾기와 문제 진단(1~10번, `full`이면 247번까지). 시험 중이거나 펌프가 켜져 있으면 거절 |
| `POST /api/modules/assign` | 센서 추가·변경(`key` 또는 직접 적은 `extra`와 `unit_id`). 둘 다 없으면 그 번호의 센서를 뺀다. 쓰던 번호가 있으면 두 센서가 서로 바뀌고, 없으면 409 `module_in_use`로 거절한다(`replace: true`면 그 번호를 쓰던 센서를 빼고 바꾼다) |
| `POST /api/modules/remove` | 센서 빼기(`key` 또는 직접 적은 센서의 `unit_id`) |
| `POST /api/modules/number` | 하나만 연결한 모듈의 번호 바꾸기(본체 화면에서만) |
| `GET /api/network`, `GET /api/network/wifi`, `POST /api/network/wifi` | 랜선·와이파이 상태, 와이파이 찾기, 연결(본체만) |
| `GET /api/cloud`, `POST /api/cloud/rotate-code` | 인터넷 저장 상태·연결 코드, 연결 코드 새로 받기(본체만) |
| `GET /api/system/info` | 장치 정보(버전, 주소, 저장 공간, 켜진 시간 등) |
| `GET /api/system/network` | 다른 기기에서 보기 상태와 주소 |
| `POST /api/system/restart` | 프로그램 다시 시작(시험 중 거부) |
| `POST /api/system/poweroff`, `POST /api/system/reboot` | 장치 끄기, 다시 켜기(본체만) |
| `GET /api/system/time`, `POST /api/system/time` | 시계 상태, 시계 맞추기(본체만, 잠금) |
| `GET /api/system/brightness`, `POST /api/system/brightness` | 화면 밝기(본체만) |
| `GET /api/system/update`, `POST /api/system/update` | 버전·업데이트 상태, 지금 업데이트 |
| `GET /api/system/setup`, `POST /api/system/setup` | 처음 설정을 마쳤는지 |
| `POST /api/system/storage/ack-recovery` | 기록 파일 복구 알림 확인 |
| `POST /api/system/backup`, `GET /api/system/backups`, `POST /api/system/restore` | USB로 백업(본체만), 백업 목록, 설정 되살리기(본체만, 잠금) |
| `GET /api/system/lock`, `POST`, `DELETE` | 설정 잠금 상태, 번호 정하기·바꾸기, 끄기(본체만) |
| `POST /api/system/lock/unlock`, `POST /api/system/lock/lock-now` | 번호로 5분 열기, 지금 잠그기 |

펌프를 연결한 장치의 센서·경보·펌프 설정(`channels`, `modbus_ai`, `temperature`, `sample_interval_s`, `alarms`, `pump`)과 영점·전류 보정은
펌프가 꺼져 있어도 본체에서만 바꾼다(다른 기기는 403 `local_only`). 자동 정지가 이 값들을 믿고 판단하기 때문이다.

펌프가 꺼진 것이 확인되지 않은 동안에는:

- 다른 기기의 시험 종료, 다시 시작, 업데이트는 403 `local_only`
- 센서 설정(`channels`, `modbus_ai`, `temperature`, `sample_interval_s`)과 영점·전류 보정은 본체에서도 409 `pump_running`. 경보·정지 기준은 바꿀 수 있고 바로 적용된다
- 다시 시작, 업데이트, 끄기·다시 켜기, 설정 되살리기는 펌프를 먼저 끈다. 10초 안에 확인되지 않으면 409 `pump_not_confirmed`.
  손잡이를 내린 뒤 `confirm: true`로 다시 보내면 진행한다

그 밖에:

- 누른 뒤에 끄기 요청이 있었던 켜기(시험과 함께 켜기도)는 켜지 않고 409 `pump_on_cancelled`
- 차단기 자체 타이머 확인에서 건 타이머가 남아 있는 동안(길어도 35초)에는 연결 끊기, 다시 시작, 업데이트, 끄기·다시 켜기, 설정 되살리기가 409 `pump_timer_wait`

## 도구와 스크립트

| 도구 | 내용 |
|---|---|
| `tools/probe_modbus.py` | 통신선의 모듈을 찾고 원시값·전류를 보여 준다 |
| `tools/set_address.py` | 모듈 번호(국번) 바꾸기 |
| `tools/calibrate.py` | 전류 2점 보정값 계산·저장 |
| `tools/check_loss.py` | 저장된 측정값의 누락 비율 계산 |
| `tools/reset_pin.py` | 잊어버린 설정 잠금 번호 지우기 |
| `tools/restore.py` | USB 백업에서 기록 되살리기(프로그램을 멈추고) |
| `tools/run_e2e.sh` | 화면 흐름 점검, 사용설명서 그림 만들기 |
| `deploy/install.sh` | 설치·다시 설치 |
| `deploy/install-pump.sh` | 펌프 부품 설치(mosquitto, Node.js, Zigbee2MQTT). `install.sh --pump`가 부른다 |
| `deploy/zigbee/start.py` | 동글을 찾아 Zigbee2MQTT를 띄운다. `--check`는 고를 동글만 보여 준다 |
| `python -m flowrig.pump_off` | 펌프 끄기만 보낸다(길어도 8초쯤) |
| `python -m flowrig.serialports` | 꽂힌 USB 직렬 장치가 동글인지 변환기인지 보여 준다(열지 않는다) |
| `deploy/update.sh` | 자동 업데이트(출시 태그만), `--force`, `--rollback` |
| `deploy/uninstall.sh` | 제거(`--purge`면 설정·기록까지, `--pump`면 펌프 부품만) |
| `deploy/diagnose.sh` | 진단 자료를 파일 하나로 묶기 |

자세한 쓰임은 [`docs/운영.md`](docs/운영.md).

## 설정 항목

설정 파일은 다음 순서로 찾는다: `--config` 인자 → 환경 변수 `FLOWRIG_CONFIG` → `./config/config.yaml` → `/etc/flowrig/config.yaml`.
값이 잘못되었거나 모르는 항목(오타)이 있으면 어느 항목이 왜 틀렸는지 알려 주고 실행하지 않는다.

**설치 항목**(★)은 설정 파일에서만 바꿀 수 있다. 화면과 API로는 바뀌지 않는다.
"기본값"은 파일에 적지 않았을 때의 값이다. 예시 파일(`config/config.example.yaml`)과 설치 스크립트가 만드는 파일은 일부가 다르다(표 아래).

| 항목 | 기본값 | 설명 |
|---|---|---|
| `mode` ★ | `real` | `real`은 실제 장치, `sim`은 모의 모드 |
| `data_dir` ★ | `/var/lib/flowrig` | 기록 위치(`flowrig.db`, `export/`) |
| `sample_interval_s` | 1.0 | 수집 주기(초). 펌프를 연결한 장치에서는 2초보다 길게 할 수 없고, 더 길면 펌프를 켜지 않는다 |
| `serial.port` ★ | `auto` | USB-RS485 변환기. `auto`는 스스로 찾는다. Zigbee 동글은 이름으로 알아보고 건너뛴다(이름에 단서가 없는 CH9102 칩은 함께 꽂힌 것을 보고 정한다). 변환기가 둘 이상이면 `/dev/serial/by-id/...` 경로를 적는다 |
| `serial.baudrate` / `parity` / `stopbits` ★ | 9600 / N / 1 | 통신 조건 |
| `serial.timeout_s` ★ | 0.3 | 모듈 응답 대기 시간(초) |
| `modbus_ai.function` / `register` / `count` | 4 / 0 / 1 | JK-420MA 전류 읽기 요청 |
| `modbus_ai.raw_offset` / `raw_per_mA` | 30000 / 249 | `mA = (raw − raw_offset) / raw_per_mA` |
| `modbus_ai.reads_per_sample` | 5 | 주기마다 읽어 평균하는 횟수 |
| `channels.<태그>` | | 태그는 `PT1`·`PT2`·`FT1`. 전도도를 잴 때만 `CT1`을 더한다(없으면 화면·경보·CSV에 나오지 않는다) |
| `channels.<태그>.name` | | 화면에 보이는 이름 |
| `channels.<태그>.unit_id` | | 모듈 번호(Modbus 국번 1~247, 겹치면 안 됨) |
| `channels.<태그>.min` / `max` / `unit` | | 4 mA와 20 mA일 때의 값과 단위. 압력 채널의 단위는 `bar`, `kgf/cm2`, `kPa` 중 하나 |
| `channels.<태그>.cal_gain` / `cal_offset_mA` | 1.0 / 0.0 | 전류 보정: `mA × cal_gain + cal_offset_mA` |
| `channels.<태그>.zero` | 0.0 | 영점 보정값(물리량에 더함) |
| `channels.FT1.low_cut` | 없음(0.05 L/min) | 이보다 작은 유량은 0으로 본다 |
| `temperature.<태그>` | | 태그는 `TT1`(필터 입구)·`TT2`(저수조) |
| `temperature.<태그>.name` / `w1_id` / `offset` | / / 0.0 | 이름, DS18B20 고유번호(`28-...`), 보정값(℃) |
| `temperature.<태그>.module` | 없음 | 있으면 `w1_id` 대신 변환 모듈로 읽는다(유량계의 수온 출력). `unit_id`(기본 4), `min`·`max`(4·20 mA일 때의 ℃, 기본 0·50) |
| `display.pressure_unit` | `kgf/cm2` | 압력 표시 단위: `kgf/cm2`, `bar`, `kPa`. 화면, 경보 기준, CSV에 함께 적용 |
| `alarms.temp_high_c` | 40.0 | 수온 높음 기준(℃) |
| `alarms.flow_low_lpm` | 1.0 | 유량 낮음 기준(L/min), 시험 중에만 |
| `alarms.dp_high_bar` | 0.980665 | 차압 높음 기준. 파일에는 bar로 적는다(= 1 kgf/cm²). 화면에서는 표시 단위로 고친다 |
| `alarms.p_in_high_bar` | 4.903325 | 전단 압력 높음 기준. bar(= 5 kgf/cm²) |
| `alarms.wire_break_mA` / `over_range_mA` | 3.6 / 21.0 | 단선·범위 초과 판정 전류 |
| `extra_sensors` | 없음 | 정해진 센서 말고 더 단 센서의 목록(`unit_id`, `name`, `unit`, `min`, `max`). 측정값과 함께 저장되어 CSV·요약에 나온다. 그래프와 인터넷 저장에는 나오지 않는다 |
| `unused_sensors` | 없음 | 추가하지 않은(뺀) 센서: `PT1`·`PT2`·`FT1`·`TT1`·`TT2`. 읽지 않고 화면·경보에 나오지 않는다. 펌프를 쓰면 `PT1`·`FT1`은 뺄 수 없다 |
| `alarms.module_timeout_s` / `temp_timeout_s` | 5 / 10 | 모듈·수온 센서 무응답 경보까지의 시간(초) |
| `pump.enabled` / `ieee_address` ★ | `false` / 빈 값 | 펌프 차단기 연결. **손으로 적지 않는다.** 설정 > 설치·점검 > 펌프 연결에서 연결하고 끊을 때 적힌다 |
| `pump.stop_pressure_bar` / `stop_pressure_delay_s` | 3.432328 / 2 | 전단 압력이 이보다 높은 채 이어지면 멈춘다. bar(= 3.5 kgf/cm²) |
| `pump.stop_on_temp` / `stop_temp_c` / `stop_temp_delay_s` | `true` / 없음 / 10 | 수온이 높으면 멈춘다. 온도를 적지 않으면 `alarms.temp_high_c`를 따른다. 두 수온 가운데 높은 쪽을 본다 |
| `pump.stop_on_no_flow` / `no_flow_lpm` | `true` / 0.5 | 펌프가 도는데 유량이 이보다 적으면 멈춘다 |
| `pump.start_grace_s` / `no_flow_delay_s` | 60 / 15 | 켠 뒤 첫 물을 기다리는 시간(10~300), 흐르던 물이 끊긴 뒤 기다리는 시간(5~300) |
| `pump.stop_on_pressure_sensor` / `pressure_sensor_delay_s` | `true` / 5 | 전단 압력을 읽지 못하면 멈춘다. 이어지지 않아도 최근 20초의 절반 넘게 나쁘면 멈춘다(아래 센서들도 같다) |
| `pump.stop_on_flow_sensor` / `flow_sensor_delay_s` | `true` / 10 | 유량 센서 단선·무응답. 범위 초과는 '물이 흐름'으로 본다 |
| `pump.stop_on_temp_sensor` / `temp_sensor_delay_s` | `false` / 30 | 수온을 읽지 못하면 멈춘다 |
| `pump.stop_on_dp` / `stop_dp_delay_s` | `false` / 10 | 차압이 `alarms.dp_high_bar`를 넘으면 멈춘다 |
| `pump.volume_unknown_delay_s` | 10 | 목표 유량을 정한 시험에서 유량을 셀 수 없으면 멈춘다 |
| `pump.running_w` | 30 | 전력이 이 이상이면 '운전 중', 아니면 '대기'. **현장에서 재서 정한다** |
| `pump.min_off_s` | 30 | 끈 뒤 다시 켤 때까지 쉬는 시간(10~300) |
| `pump.mqtt.host` / `port` / `base_topic` / `device` ★ | 127.0.0.1 / 1883 / zigbee2mqtt / flowrig_pump | 차단기 통신. 바꾸지 않는다 |
| `pump.sim.*` ★ | | 모의 차단기의 고장: `unreachable`, `ignore_commands`, `keeps_running`, `dry_run`, `standby`, `delay_s`, `firmware`(위 표) |
| `retention.idle_days` | 30 | 시험 중이 아닌 측정값 보관 기간(일) |
| `server.port` ★ | 8080 | 포트 |
| `server.lan_access` | `false` | 같은 공유기의 다른 기기에서 보기. 본체 화면에서만 바꿀 수 있고 다시 시작해야 적용된다 |
| `server.allowed_hosts` ★ | `[]` | 접속 주소로 더 받아 줄 이름(사내 DNS 이름 등) |
| `cloud.enabled` | `false` | 인터넷 저장 켜기 |
| `cloud.url` / `key` / `viewer_url` ★ | 빈 값 | 저장소 주소, 공개용 키, 웹 화면 주소. 비어 있으면 프로그램에 든 값을 쓴다 |
| `cloud.device_name` / `push_interval_s` | 수류 시험장치 / 5 | 장치 이름, 올리는 간격(초) |
| `update.auto` | `true` | 새로 출시된 판을 스스로 설치(시험 중에는 미루고, 실패하면 되돌린다) |
| `security.pin_hash` ★ | 빈 값 | 설정 잠금 번호의 해시. 화면에서 정한다. 비우면 잠금이 꺼진다 |
| `sim.*` ★ | | 모의 모드 오류 재현 스위치(위 표) |

- 예시 파일: `mode: sim`, `data_dir: ./data`
- 설치 스크립트가 만드는 파일: `mode: real`, `data_dir: /var/lib/flowrig`, `server.lan_access: true`, `cloud.enabled: true`(`--cloud=off`면 `false`)

## 폴더 구조

```
config/config.example.yaml   설정 예시
deploy/                      install.sh, install-pump.sh, update.sh, uninstall.sh, diagnose.sh, kiosk.sh, lib.sh, system-files.sh,
                             wait.html(시작 대기 화면), constraints.txt(꾸러미 판 고정), systemd 유닛
  zigbee/                    Zigbee2MQTT를 띄우는 start.py, 설정 틀, 고정한 꾸러미 목록, mosquitto 설정
docs/                        빠른안내, 사용설명서(img/ 그림), 펌프_제어, 운영, 요청서_대비_변경
cloud/                       schema.sql·migrations/(인터넷 저장소), viewer/(밖에서 보는 웹 화면), README.md
tools/                       장치 연결·유지보수 도구, run_e2e.sh
src/flowrig/
  main.py                    진입점, 종료 처리, 저장 파일을 못 열 때의 안내 화면
  config.py                  설정 읽기·검증·저장, 설치 항목 구분
  convert.py                 환산·보정, 단선 판정, 상태 비트
  collector.py               주기 수집, 적산, 수온 읽기 스레드
  storage.py                 SQLite 저장, 시험 기록, CSV, 경보 기록, 보관 정리, 손상 복구
  recorder.py                수집 결과 저장, 시험 시작·종료·이어서 기록, 저장 실패 때 다시 넣기
  alarm.py, advice.py        경보 판정, 경보별 조치 안내
  runtime.py                 부품 조립, 설정 적용, 영점·보정, 통신 점검
  pump/                      펌프: core(상태와 명령), interlocks(정지 조건), controller(감시 스레드), setup(연결·확인),
                             transport·zigbee(MQTT), simbreaker(가짜 차단기)
  pump_off.py                끄기만 보내는 명령(ExecStopPost), 저장 파일을 못 열 때의 끄기 되풀이
  serialports.py             USB 직렬 장치가 Zigbee 동글인지 가르기(열지 않는다)
  api.py                     REST API, WebSocket, 요청 검사(Host·Origin·크기)
  exporting.py               USB 찾기, 내보내기, 백업·되살리기
  system.py                  끄기·다시 켜기, 시계, 밝기, 장치 정보
  security.py, lock.py       요청 보호, 설정 잠금
  cloud.py                   인터넷 저장소로 올리기, 연결 코드
  network.py                 랜선·와이파이(nmcli)
  update.py                  버전 읽기, 업데이트 상태
  drivers/                   base, modbus_ai(RS485), w1_temp(DS18B20), simulator(모의)
  static/                    화면: index.html, style.css, js/(core, chart, monitor, test, history, alarms,
                             settings*, setup, pump, keyboard, hangul, app), vendor/uPlot
tests/                       자동 시험(pytest), e2e/(화면 흐름, 펌프 흐름, 그림 만들기, 웹 화면 점검)
.github/workflows/ci.yml     검사·시험 자동 실행
```
