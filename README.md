# flowrig — 수류 시험장치 모니터링

샤워필터 시험용 순환 수류 시험장치의 모니터링 프로그램이다. 라즈베리파이 5에서 실행되며
센서 값을 1초마다 읽어 저장하고 7인치 터치 화면에 보여 준다. 읽기 전용이며 펌프·밸브는 제어하지 않는다.

개발 사양은 `모니터링_프로그램_개발_요청서_Claude_Code용.md`에 있다.

## 진행 상황

| 단계 | 내용 | 상태 |
|---|---|---|
| 0 | 프로젝트 골격, 설정 읽기·검증, 모의 드라이버, README | 완료 |
| 1 | 드라이버(modbus_ai·w1_temp), 환산·보정, 수집 루프 | 완료 |
| 2 | 저장부, 시험 관리, CSV, 보관 정리 | 완료 |
| 3 | API·WebSocket | 예정 |
| 4 | 화면 4종 | 예정 |
| 5 | 경보, 오류 처리, 중단된 시험 복구 | 예정 |
| 6 | 설치 스크립트, 자동 실행 | 예정 |
| 7~8 | 실제 장치 연결, 연속 시험 | 예정 |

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
python -m flowrig --verbose
```

| 인자 | 내용 |
|---|---|
| `--config 경로` | 설정 파일을 직접 지정 |
| `--verbose` | 매 주기 값을 출력. 없으면 10초마다 한 줄 |
| `--duration 초` | 지정한 시간만 실행하고 종료 |

출력 예 (`--verbose`이면 끝에 채널별 전류가 붙는다. 빈 값은 `--`):

```
전단 2.501 후단 2.300 차압 0.201 bar | 유량 8.06 L/min 적산 0.13 L | 수온 22.0/22.4 ℃ | 전도도 250 µS/cm | mA PT1=8.08 PT2=7.75 FT1=9.16 CT1=8.00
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
| `sim.temp_spike: true` | `FLOWRIG_SIM_TEMP_SPIKE=1` | 수온이 초당 0.5 ℃씩 최대 30 ℃ 더 오름 |
| `sim.read_delay_ms: 20` | | 모듈 한 번 읽는 데 걸리는 시간 흉내(실제 장치는 약 20 ms) |

```bash
FLOWRIG_SIM_WIRE_BREAK=PT1 FLOWRIG_SIM_NO_RESPONSE=FT1 python -m flowrig --verbose
```

## 수집과 환산

- 주기(기본 1초)마다 모듈 4개를 차례로 읽는다. 모듈마다 `reads_per_sample`회 읽어 평균하고,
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

시험 시작·종료와 CSV 내보내기를 화면에서 다루는 것은 3~4단계에서 붙는다.

## 설치 방법

라즈베리파이 설치 스크립트(`deploy/install.sh`)는 6단계에서 추가한다.

## 설정 항목

설정 파일은 다음 순서로 찾는다: `--config` 인자 → 환경 변수 `FLOWRIG_CONFIG` →
`./config/config.yaml` → `/etc/flowrig/config.yaml`.

값이 잘못되었거나 모르는 항목(오타)이 있으면 어느 항목이 왜 틀렸는지 알려 주고 실행하지 않는다.

| 항목 | 기본값 | 설명 |
|---|---|---|
| `mode` | `real` | `real`은 실제 장치, `sim`은 모의 모드 |
| `channels`, `temperature` | | 태그는 `PT1`·`PT2`·`FT1`·`CT1`, `TT1`·`TT2`로 고정(더하거나 뺄 수 없음) |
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
| `display.pressure_unit` | `bar` | 압력 표시 단위: `bar`, `kgf/cm2`, `kPa` |
| `alarms.temp_high_c` | 40.0 | 수온 높음 경보 기준(℃) |
| `alarms.flow_low_lpm` | 1.0 | 유량 낮음 경보 기준(L/min), 시험 중에만 판정 |
| `alarms.dp_high_bar` | 1.0 | 차압 높음 경보 기준(bar) |
| `alarms.p_in_high_bar` | 5.0 | 전단 압력 높음 경보 기준(bar) |
| `alarms.wire_break_mA` / `over_range_mA` | 3.6 / 21.0 | 단선·범위 초과 판정 전류 |
| `alarms.module_timeout_s` / `temp_timeout_s` | 5 / 10 | 모듈·수온 센서 무응답 경보까지의 시간(초) |
| `retention.idle_days` | 30 | 시험 중이 아닌 데이터 보관 기간(일) |
| `sim.*` | | 모의 모드 오류 재현 스위치(위 표) |

## 폴더 구조

```
config/config.example.yaml   설정 예시
src/flowrig/
  main.py                    진입점
  config.py                  설정 읽기·검증·저장
  convert.py                 환산·보정, 단선 판정, 상태 비트
  collector.py               주기 수집, 수온 읽기 스레드
  storage.py                 SQLite 저장, 시험 기록, CSV, 보관 정리
  recorder.py                수집 결과 저장, 시험 시작·종료·이어서 기록
  drivers/base.py            드라이버 공통 형식
  drivers/modbus_ai.py       JK-420MA-C01-CH1 (RS485 Modbus RTU)
  drivers/w1_temp.py         DS18B20 (1-Wire)
  drivers/simulator.py       모의 드라이버
tests/                       자동 시험
```
