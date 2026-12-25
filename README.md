# flowrig — 수류 시험장치 모니터링

샤워필터 시험용 순환 수류 시험장치의 모니터링 프로그램이다. 라즈베리파이 4(요청서 기준은 5, 둘 다 동작)에서 실행되며
센서 값을 1초마다 읽어 저장하고 7인치 터치 화면에 보여 준다. 읽기 전용이며 펌프·밸브는 제어하지 않는다.

개발 사양은 `모니터링_프로그램_개발_요청서_Claude_Code용.md`에 있다.

문서: 화면 사용법은 [`docs/사용설명서.md`](docs/사용설명서.md), 설치·장치 연결·점검은 [`docs/운영.md`](docs/운영.md).

## 진행 상황

| 단계 | 내용 | 상태 |
|---|---|---|
| 0 | 프로젝트 골격, 설정 읽기·검증, 모의 드라이버, README | 완료 |
| 1 | 드라이버(modbus_ai·w1_temp), 환산·보정, 수집 루프 | 완료 |
| 2 | 저장부, 시험 관리, CSV, 보관 정리 | 완료 |
| 3 | API·WebSocket | 완료 |
| 4 | 화면 4종 | 완료 |
| 5 | 경보, 오류 처리, 중단된 시험 복구 | 완료 |
| 6 | 설치 스크립트, 자동 실행 | 작성함. 실제 라즈베리파이에서 확인 필요 |
| 7 | 실제 장치 연결 도구(`tools/`) | 작성함. 모의 장치로만 확인, 실물 확인 필요 |
| 8 | 연속 시험, 문서 | 문서와 점검 도구 완료. 장치에서 24시간·전원 차단 시험 필요 |

## 개발 실행 방법

Python 3.11 이상이 필요하다. Windows·macOS·Linux 어디서나 모의 모드로 실행된다.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp config/config.example.yaml config/config.yaml
```

검사와 시험:

```bash
ruff check .
ruff format --check .
pytest              # 빠른 시험
pytest -m slow      # 60초 주기 오차 시험 (±50 ms 이내)
```

## 모의 모드 실행

`config/config.yaml`의 `mode`가 `sim`이면 실제 장치 없이 동작한다(예시 파일의 기본값).

```bash
python -m flowrig
```

브라우저에서 <http://127.0.0.1:8080/>을 열면 화면이 보인다(1280×720 기준). API 문서는 <http://127.0.0.1:8080/docs>.

| 인자 | 내용 |
|---|---|
| `--config 경로` | 설정 파일을 직접 지정 |
| `--verbose` | 매 주기 값을 출력. 없으면 60초마다 한 줄 |
| `--duration 초` | 지정한 시간만 실행하고 종료 |

출력 예 (`--verbose`이면 끝에 채널별 전류가 붙는다. 빈 값은 `--`):

```
전단 2.501 후단 2.300 차압 0.201 bar | 유량 8.06 L/min 적산 0.13 L | 수온 22.0/22.4 ℃ | mA PT1=8.08 PT2=7.75 FT1=9.16
```

끝낼 때 주기 수와 주기 시작 오차의 최댓값을 한 줄로 알려 준다.

모의 드라이버는 유량 8 L/min 근처, 전단 압력 2.5 bar, 차압이 서서히 증가(필터 막힘),
수온이 서서히 상승하는 값을 만든다. 물리량을 JK 모듈의 원시값으로 되돌려 내보내므로
환산·보정·단선 판정이 실제 장치와 같은 경로를 탄다.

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

```bash
FLOWRIG_SIM_WIRE_BREAK=PT1 FLOWRIG_SIM_NO_RESPONSE=FT1 python -m flowrig --verbose
```

## 수집과 환산

- 주기(기본 1초)마다 모듈(압력 2, 유량 1)을 차례로 읽는다. 모듈마다 `reads_per_sample`회 읽어 평균하고,
  모듈 읽기 전체가 주기의 70%를 넘지 않도록 채널별 시간 예산을 넘기면 읽은 만큼만 평균한다
- 읽기에 실패하면 그 주기 안에서 한 번 다시 시도한다. 연속 실패 중인 모듈은 주기마다 한 번만 시도한다.
  모듈 하나가 실패해도 나머지는 계속 읽는다
- 수온은 별도 스레드가 계속 읽어 최신값을 유지한다. 5초 넘게 못 읽으면 빈 값이 된다
- 환산: `mA = (raw − 30000) / 249` → `mA × cal_gain + cal_offset_mA` →
  `(mA − 4) / 16 × (max − min) + min + zero`. 압력은 bar로 통일한다
- 보정 후 전류가 `wire_break_mA` 미만이면 단선, `over_range_mA` 초과면 범위 초과이고 값은 빈 값이 된다
- 적산 유량은 `유량 ÷ 60 × 주기`를 더해 간다(유량이 빈 값인 주기는 더하지 않는다)

`mode: real`이면 `serial.port`의 RS485 모듈과 `/sys/bus/w1/devices`의 DS18B20을 읽는다.
장치가 없으면 멈추지 않고 모든 값이 `--`(무응답)으로 나온다.

## 저장

- 데이터는 `data_dir`의 `flowrig.db`(SQLite, WAL 모드)에 쌓인다. 주기마다 커밋하므로 전원이 끊겨도
  직전 주기까지 남는다
- 시험 중이 아닐 때의 값(대기 데이터)도 저장하며, `retention.idle_days`가 지나면 하루 한 번 지운다.
  시험 데이터는 지우지 않는다
- 시험은 한 번에 하나만 진행한다. 시작하면 적산 유량이 0부터 쌓이고, 종료하면
  평균·최대·최소·적산 요약을 계산해 저장한다
- 시험 중에 프로그램이 꺼지면 다음 시작 때 그 시험을 '중단됨'(`interrupted`)으로 표시한다.
  이어서 기록하거나(적산 유량은 마지막 값에서 계속) 종료해야 새 시험을 시작할 수 있다.
  중단된 시험을 종료하면 마지막 측정 시각이 종료 시각이 된다
- CSV는 UTF-8 BOM, 쉼표 구분, 한글 머리글이며 파일명은 `시험번호_시편명_YYYYMMDD_HHMM.csv`이다.
  빈 값은 빈 칸, 상태 열은 `정상` 또는 `PT1 단선; TT2 무응답`처럼 적는다

## 화면과 API

화면은 `src/flowrig/static/`의 정적 HTML·CSS·JS이고 그래프는 함께 넣어 둔 uPlot을 쓴다(외부 망 불필요).
모니터링·시험·기록·설정 네 화면이며 한글 자판과 숫자판이 화면 안에 있다.

| 경로 | 내용 |
|---|---|
| `GET /api/status`, `WS /ws/live` | 현재값, 통신 상태, 진행 중 시험, 활성 경보 (WebSocket은 주기마다 전송) |
| `GET /api/samples` | 기간 조회. 점이 많으면 1500점 이하로 추린다 |
| `GET·POST /api/tests`, `GET·PATCH /api/tests/{id}` | 시험 목록·시작·조회·수정 |
| `POST /api/tests/{id}/stop`, `/resume` | 시험 종료, 중단된 시험 이어서 기록 |
| `GET /api/tests/{id}/csv`, `POST /api/tests/{id}/export`, `GET /api/export/targets` | CSV 내려받기, USB에 저장, 꽂혀 있는 USB 목록 |
| `GET /api/alarms` | 경보 목록 |
| `GET·PUT /api/config` | 설정 조회·저장 |
| `POST /api/calibration/zero`, `GET /api/calibration/measure`, `POST /api/calibration/current` | 영점 맞춤, 전류 2점 보정 |
| `GET /api/diagnostics` | 모듈·수온 센서별 통신 상태 |

| `GET /api/system/network`, `POST /api/system/restart` | 다른 기기 접속 상태·주소, 프로그램 다시 시작(시험 중 거부) |

화면은 가로 1280 기준으로 짜여 있고 다른 크기에서는 통째로 늘거나 줄어든다. 장치의 화면은 구형 공식 7인치(800×480)이다.
`server.lan_access: true`이면 같은 망의 PC·휴대폰 브라우저에서도 볼 수 있다(설정 > 다른 기기 접속에서 켜고 끈다).
코드 기본값과 예시 설정은 꺼짐(`127.0.0.1`만), 설치 스크립트가 만드는 설정은 켜짐이다. 로그인은 없다.

## 망 연결과 외부 저장

- `GET /api/network`, `GET·POST /api/network/wifi`: 이더넷·와이파이 상태, 와이파이 찾기·연결(nmcli, 연결은 본체에서만)
- `GET /api/cloud`: 외부 저장 상태와 연결 코드
- `cloud.enabled`이면 시험 기록·시험 중 측정값·경보·현재값을 Supabase에 올린다(`src/flowrig/cloud.py`).
  끊기면 장치에 남겼다가 이어서 올린다. 장치는 처음 연결될 때 스스로 등록해 연결 코드를 받는다
- `cloud/schema.sql`: 외부 DB의 표와 함수. `cloud/viewer/`: 연결 코드로 보는 읽기 전용 웹 화면(정적 파일)
- 한 PC에서 끝까지 확인: PostgreSQL에 `cloud/schema.sql`을 넣고 `python tests/e2e/fake_supabase.py`를 띄운 뒤
  `cloud.url: http://127.0.0.1:54330`으로 실행한다

요청서는 클라우드 전송과 외부망 접속을 범위 밖으로 두었으나, 이후 요청으로 추가했다.

## 경보

발생은 즉시(유량 낮음만 시험 중 10초 유지), 해제는 5초 이상 정상일 때. 화면에만 표시하고 `alarms` 표에 기록한다.
수온 높음, 유량 낮음, 차압 높음, 전단 압력 높음, 채널별 단선·범위 초과·모듈 무응답, 수온 센서 무응답.

## 도구

실제 장치를 연결할 때 쓴다. 자세한 절차는 `docs/운영.md`.

| 도구 | 내용 |
|---|---|
| `tools/probe_modbus.py` | 통신선의 모듈을 찾고 원시값·전류를 보여 준다 |
| `tools/set_address.py` | 모듈 국번 변경 |
| `tools/calibrate.py` | 전류 2점 보정값 계산·저장 |
| `tools/check_loss.py` | 저장된 측정값의 누락 비율 계산 |

화면 흐름 점검(Playwright 필요, 서버를 모의 모드로 띄운 뒤):

```bash
LANG=C.UTF-8 node tests/e2e/screen_flow.js
```

## 설치 방법

라즈베리파이에서 `sudo ./deploy/install.sh` 후 재부팅한다. 자세한 내용과 설치 후 확인 항목은 `docs/운영.md`.
설치 스크립트는 실제 라즈베리파이에서 아직 돌려 보지 못했다.

## 설정 항목

설정 파일은 다음 순서로 찾는다: `--config` 인자 → 환경 변수 `FLOWRIG_CONFIG` →
`./config/config.yaml` → `/etc/flowrig/config.yaml`.

값이 잘못되었거나 모르는 항목(오타)이 있으면 어느 항목이 왜 틀렸는지 알려 주고 실행하지 않는다.

| 항목 | 기본값 | 설명 |
|---|---|---|
| `mode` | `real` | `real`은 실제 장치, `sim`은 모의 모드 |
| `channels`, `temperature` | | 태그는 `PT1`·`PT2`·`FT1`, `TT1`·`TT2`로 고정. 전도도를 잴 때만 `CT1`을 더한다(없으면 화면·경보·CSV에 나오지 않음) |
| `data_dir` | `/var/lib/flowrig` | 데이터 위치(`flowrig.db`, `export/`). 예시 설정은 `./data` |
| `sample_interval_s` | 1.0 | 수집 주기(초) |
| `serial.port` | | USB-RS485 컨버터 경로. `/dev/serial/by-id/...` 고정 경로를 쓴다 |
| `serial.baudrate` / `parity` / `stopbits` | 9600 / N / 1 | 통신 조건 |
| `serial.timeout_s` | 0.3 | 모듈 응답 대기 시간(초) |
| `modbus_ai.function` / `register` / `count` | 4 / 0 / 1 | JK-420MA-C01-CH1 전류 읽기 요청 |
| `modbus_ai.raw_offset` / `raw_per_mA` | 30000 / 249 | `mA = (raw − raw_offset) / raw_per_mA` |
| `modbus_ai.reads_per_sample` | 5 | 주기마다 읽어 평균하는 횟수 |
| `channels.<태그>.name` | | 화면에 보이는 이름 |
| `channels.<태그>.unit_id` | | Modbus 국번(1~247, 채널끼리 겹치면 안 됨) |
| `channels.<태그>.min` / `max` / `unit` | | 4 mA와 20 mA에 해당하는 값과 단위. 압력 채널의 단위는 `bar`, `kgf/cm2`, `kPa` 중 하나 |
| `channels.<태그>.cal_gain` / `cal_offset_mA` | 1.0 / 0.0 | 전류 보정: `mA × cal_gain + cal_offset_mA` |
| `channels.<태그>.zero` | 0.0 | 영점 보정값(물리량에 더함) |
| `temperature.<태그>.w1_id` | | DS18B20 고유번호(`28-...`) |
| `temperature.<태그>.offset` | 0.0 | 수온 보정값(℃) |
| `update.auto` | `true` | 새 판이 나오면 스스로 설치한다(시험 중에는 미루고, 실패하면 되돌린다) |
| `display.pressure_unit` | `kgf/cm2` | 압력 표시 단위: `kgf/cm2`, `bar`, `kPa`. 화면, 경보 기준 화면, CSV에 함께 적용된다 |
| `alarms.temp_high_c` | 40.0 | 수온 높음 경보 기준(℃) |
| `alarms.flow_low_lpm` | 1.0 | 유량 낮음 경보 기준(L/min), 시험 중에만 판정 |
| `alarms.dp_high_bar` | 0.980665 | 차압 높음 경보 기준. 파일에는 bar로 적는다(예시 값은 1 kgf/cm²). 화면에서는 표시 단위로 고친다 |
| `alarms.p_in_high_bar` | 4.903325 | 전단 압력 높음 경보 기준. 파일에는 bar로 적는다(예시 값은 5 kgf/cm²) |
| `alarms.wire_break_mA` / `over_range_mA` | 3.6 / 21.0 | 단선·범위 초과 판정 전류 |
| `alarms.module_timeout_s` / `temp_timeout_s` | 5 / 10 | 모듈·수온 센서 무응답 경보까지의 시간(초) |
| `server.port` / `lan_access` | 8080 / false | 포트, 같은 망 접속 허용(기본은 본체에서만) |
| `cloud.enabled` / `url` / `key` | false / 빈 값 | 외부 저장 켜기, Supabase 주소와 공개용 키 |
| `cloud.device_name` / `push_interval_s` / `viewer_url` | 수류 시험장치 / 5 / 빈 값 | 장치 이름, 올리는 간격(초), 웹 화면 주소(안내용) |
| `retention.idle_days` | 30 | 시험 중이 아닌 데이터 보관 기간(일) |
| `sim.*` | | 모의 모드 오류 재현 스위치(위 표) |

## 폴더 구조

```
config/config.example.yaml   설정 예시
deploy/                      install.sh, flowrig.service, kiosk.sh, kiosk.desktop
docs/                        사용설명서, 운영 문서
cloud/                       schema.sql(외부 DB), viewer/(외부에서 보는 웹 화면)
tools/                       장치 연결 도구
src/flowrig/
  main.py                    진입점
  config.py                  설정 읽기·검증·저장
  convert.py                 환산·보정, 단선 판정, 상태 비트
  collector.py               주기 수집, 수온 읽기 스레드
  storage.py                 SQLite 저장, 시험 기록, CSV, 경보 기록, 보관 정리
  recorder.py                수집 결과 저장, 시험 시작·종료·이어서 기록
  alarm.py                   경보 판정
  runtime.py                 부품 조립, 설정 적용, 영점·보정, 통신 점검
  api.py                     REST API, WebSocket
  cloud.py                   외부 저장소로 올리기, 연결 코드
  network.py                 이더넷·와이파이 (nmcli)
  drivers/                   base, modbus_ai(RS485), w1_temp(DS18B20), simulator(모의)
  static/                    화면(HTML·CSS·JS), vendor/uPlot
tests/                       자동 시험, e2e/ 화면 흐름 점검
```
