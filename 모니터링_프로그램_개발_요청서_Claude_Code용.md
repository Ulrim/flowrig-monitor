# 수류 시험장치 모니터링 프로그램 개발 요청서

이 문서는 Claude Code에 전달하는 개발 사양이다. 프로젝트 폴더 최상위에 두고, 단계별로 "요청서의 n단계를 진행해 달라"고 요청한다.

- 기준 문서: 「수류 시험장치 모니터링 시스템 상세 개발 기획서_261221_Rev3.hwpx」
- 작성일: 2026-12-21
- 사용 언어: 화면·문서·주석·커밋 메시지는 한국어, 코드 식별자는 영어

## 1. 무엇을 만드는가

샤워필터 시험용 순환 수류 시험장치의 모니터링 프로그램이다. 라즈베리파이 5 한 대에서 실행되며, 센서 값을 1초마다 읽어 저장하고, 라즈베리파이 공식 7인치 터치 디스플레이 2의 전체화면 브라우저로 보여 준다. 사용자는 컴퓨터에 익숙하지 않은 시험 담당자이고, 손가락 터치로만 조작한다(마우스·키보드 없음).

장치 구성은 다음과 같다. 펌프(Grundfos SCALA2 3-45)가 저수조의 물을 필터로 순환시키고, 필터 전단·후단 압력과 유량, 수온을 잰다.

## 2. 범위

포함:

- 수집, 환산·보정, 저장, 시험 관리, 화면 4종, 경보, CSV 내보내기, 자동 실행, 모의 모드

제외 (만들지 말 것):

- 잔류염소·pH 측정, 차압-유량 곡선 자동 작성, 보고서(PDF) 자동 출력
- 외부망 원격 접속, 로그인·사용자 권한, 클라우드 전송
- 펌프·밸브 제어 (이 프로그램은 읽기 전용 모니터링이다)

## 3. 하드웨어와 입력

| 태그 | 항목 | 센서 | 범위 | 신호 | 입력 |
|---|---|---|---|---|---|
| PT-1 | 필터 전단 압력 | 오토닉스 TPS20-G16P2-00 | 0~10 kgf/cm² | 4-20 mA | Modbus 국번 1 |
| PT-2 | 필터 후단 압력 | 오토닉스 TPS20-G16P2-00 | 0~10 kgf/cm² | 4-20 mA | Modbus 국번 2 |
| FT-1 | 유량 | E+H Picomag DMA15 출력 1 | 0~25 L/min | 4-20 mA | Modbus 국번 3 |
| CT-1 | 전도도 (참고) | E+H Picomag DMA15 출력 2 | 0~1,000 µS/cm | 4-20 mA | Modbus 국번 4 |
| TT-1 | 수온 (필터 입구) | DS18B20 | 0~50 ℃ | 1-Wire | GPIO4 |
| TT-2 | 수온 (저수조) | DS18B20 | 0~50 ℃ | 1-Wire | GPIO4 |

계산값:

- DP (차압) = PT-1 − PT-2
- FQ (적산 유량, L) = Σ 유량(L/min) ÷ 60 × 수집 간격(초). 시험 시작 시 0부터

입력 모듈:

- JK전자 JK-420MA-C01-CH1, 1채널 4-20 mA → RS485 Modbus RTU, 4개를 한 통신선에 연결
- 통신 기본값 9600 bps, 8-N-1, 갱신 35 Hz, 출고 시 국번은 모두 1
- 프로토콜 (판매자 문서로 확인됨, 2026-12-21):
  - 전류 읽기: 기능 코드 0x04, 레지스터 0x0000, 개수 1. 요청 예 `01 04 00 00 00 01 31 CA`
  - 환산: `mA = (raw − 30000) / 249`. 예: 0x7EEE = 32494 → 10.01 mA, 0x7BCE = 31694 → 6.80 mA
  - 따라서 4 mA ≈ 30996, 20 mA ≈ 34980이고, 1단계는 약 0.004 mA (4~20 mA 구간 약 3,984단계)
  - 국번 변경: 기능 코드 0x06, 레지스터 0x0032에 새 국번 기록. 예 `01 06 00 32 00 02 A9 C4`. 응답 후 **전원을 완전히 껐다 켜야** 적용
  - 통신 속도 변경: 기능 코드 0x06, 레지스터 0x0033에 1~7 기록 (1=9600, 2=14400, 3=19200, 4=38400, 5=56000, 6=57600, 7=115200). 전원을 껐다 켜야 적용. 이 프로젝트는 9600 유지
- 분해능을 보완하기 위해 1초 주기 안에서 모듈마다 여러 번(기본 5회) 읽어 평균한다
- 값은 설정 파일에 두되 기본값은 위 내용으로 한다
- 라즈베리파이와는 절연형 USB-RS485 컨버터로 연결 (`/dev/serial/by-id/...` 고정 경로 사용)

DS18B20:

- `/sys/bus/w1/devices/28-*/w1_slave` 또는 `temperature` 파일을 읽는다
- 한 번 읽는 데 약 0.75초가 걸리므로 별도 스레드나 비동기 작업으로 읽고, 수집 주기를 막지 않는다
- 센서 고유번호를 설정 파일에서 TT-1·TT-2에 지정한다

## 4. 기술 선택

| 구분 | 선택 |
|---|---|
| 운영체제 | Raspberry Pi OS 64bit (Bookworm 이상) |
| 언어 | Python 3.11 이상 |
| Modbus | pymodbus |
| 웹 | FastAPI, uvicorn, WebSocket |
| 저장 | SQLite (WAL 모드), 표준 `sqlite3` 또는 가벼운 래퍼 |
| 화면 | 빌드 과정 없는 정적 HTML·CSS·JavaScript. 그래프는 uPlot을 프로젝트에 포함 |
| 설정 | YAML 파일 + pydantic 검증 |
| 시험 | pytest |
| 실행 | systemd 서비스, Chromium 전체화면(kiosk) |

지켜야 할 것:

- 인터넷 없이 동작해야 한다. 글꼴·스크립트를 CDN에서 불러오지 않는다
- 개발용 PC(Windows·macOS·Linux)에서도 모의 모드로 실행된다. 라즈베리파이 전용 코드는 드라이버 안에만 둔다
- 의존성은 최소로 한다. 프런트엔드 프레임워크(React 등)와 ORM은 쓰지 않는다

## 5. 폴더 구조 (제안)

```
flowrig/
  pyproject.toml
  README.md
  config/
    config.example.yaml
  src/flowrig/
    main.py            # 진입점
    config.py          # 설정 읽기·검증·저장
    drivers/
      base.py          # 드라이버 공통 형식
      modbus_ai.py     # JK-420MA-C01-CH1
      w1_temp.py       # DS18B20
      simulator.py     # 모의 드라이버
    collector.py       # 1초 주기 수집
    convert.py         # 환산·보정
    storage.py         # SQLite, 시험, CSV
    alarm.py           # 경보 판정
    api.py             # REST·WebSocket
    static/            # 화면 (html, css, js, uPlot)
  tools/
    probe_modbus.py    # 통신선의 모듈 찾기·현재 전류 읽기
    set_address.py     # 모듈 국번 변경
    calibrate.py       # 전류 보정 도우미
  deploy/
    install.sh
    flowrig.service
    kiosk.desktop
  tests/
```

실행 시 데이터 위치(프로그램 폴더와 분리):

- 설정: `/etc/flowrig/config.yaml` (개발 중에는 `./config/config.yaml`)
- 데이터: `/var/lib/flowrig/flowrig.db`, 내보내기 `/var/lib/flowrig/export/`

## 6. 설정 파일

```yaml
mode: real            # real | sim
sample_interval_s: 1.0

serial:
  port: /dev/serial/by-id/usb-XXXX
  baudrate: 9600
  parity: N
  stopbits: 1
  timeout_s: 0.3

modbus_ai:            # JK-420MA-C01-CH1
  function: 4         # 입력 레지스터 읽기
  register: 0
  count: 1
  raw_offset: 30000   # mA = (raw − raw_offset) / raw_per_mA
  raw_per_mA: 249
  reads_per_sample: 5 # 주기마다 읽어 평균하는 횟수

channels:
  PT1: {name: 전단 압력, unit_id: 1, min: 0, max: 10, unit: kgf/cm2,
        cal_gain: 1.0, cal_offset_mA: 0.0, zero: 0.0}
  PT2: {name: 후단 압력, unit_id: 2, min: 0, max: 10, unit: kgf/cm2,
        cal_gain: 1.0, cal_offset_mA: 0.0, zero: 0.0}
  FT1: {name: 유량, unit_id: 3, min: 0, max: 25, unit: L/min,
        cal_gain: 1.0, cal_offset_mA: 0.0, zero: 0.0}
  CT1: {name: 전도도, unit_id: 4, min: 0, max: 1000, unit: uS/cm,
        cal_gain: 1.0, cal_offset_mA: 0.0, zero: 0.0}

temperature:
  TT1: {name: 수온(필터 입구), w1_id: "28-000000000001", offset: 0.0}
  TT2: {name: 수온(저수조), w1_id: "28-000000000002", offset: 0.0}

display:
  pressure_unit: bar   # bar | kgf/cm2 | kPa

alarms:
  temp_high_c: 40.0
  flow_low_lpm: 1.0     # 시험 중에만 판정
  dp_high_bar: 1.0
  p_in_high_bar: 5.0
  wire_break_mA: 3.6
  over_range_mA: 21.0
  module_timeout_s: 5
  temp_timeout_s: 10

retention:
  idle_days: 30         # 시험 중이 아닌 데이터 보관 기간
```

## 7. 환산·보정

1. 원시값 → 전류: `mA = (raw − raw_offset) / raw_per_mA` (기본 `(raw − 30000) / 249`). 한 주기에 `reads_per_sample`회 읽어 평균
2. 전류 보정: `mA_cal = mA × cal_gain + cal_offset_mA`
3. 물리량: `value = (mA_cal − 4) / 16 × (max − min) + min + zero`
4. 압력 단위: `bar = kgf/cm² × 0.980665`, `kPa = kgf/cm² × 98.0665`. 내부 저장은 bar로 통일
5. `mA < wire_break_mA`이면 단선, `mA > over_range_mA`이면 범위 초과. 이때 값은 빈 값(NULL)으로 저장
6. 차압 `DP = PT1 − PT2`. 둘 중 하나라도 빈 값이면 빈 값

보정 기능:

- 전류 2점 보정: 기준 전류 4 mA와 20 mA를 넣었을 때의 측정값으로 `cal_gain`, `cal_offset_mA`를 계산해 저장
- 영점 맞춤: 유량 0(펌프 정지) 상태에서 버튼을 누르면 최근 10초 평균으로 PT1·PT2의 `zero`를 조정해 차압이 0이 되게 한다. 조정 전후 값을 events에 기록

## 8. 수집 동작

- 1초 주기를 지킨다. 주기 시작 시각을 기준으로 다음 시각을 계산해 지연이 쌓이지 않게 한다
- 한 주기 안에 모듈 4개를 차례로 읽는다(모듈당 `reads_per_sample`회, 전체가 0.7초를 넘지 않게 조절). 모듈 하나가 실패해도 나머지는 계속 읽는다
- 실패 시 그 주기 안에서 1회 재시도, 이후에는 다음 주기로 넘긴다. 연속 실패 시간이 `module_timeout_s`를 넘으면 통신 이상 경보
- 수온은 별도 작업이 최신값을 유지하고, 수집부는 그 값을 가져다 쓴다
- 각 주기의 결과를 저장부와 WebSocket 구독자에게 전달한다

## 9. 데이터베이스

```sql
CREATE TABLE tests (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,           -- 시편명
  condition TEXT,               -- 시험 조건
  note TEXT,
  started_at TEXT NOT NULL,     -- ISO 8601, 현지 시각 + 오프셋
  ended_at TEXT,
  status TEXT NOT NULL,         -- running | done | aborted
  summary_json TEXT             -- 종료 시 평균·최대·최소·적산
);

CREATE TABLE samples (
  ts TEXT NOT NULL,
  test_id INTEGER,              -- 대기 중이면 NULL
  p_in_bar REAL, p_out_bar REAL, dp_bar REAL,
  flow_lpm REAL, total_l REAL,
  temp_in_c REAL, temp_tank_c REAL,
  cond_us REAL,
  ma_pt1 REAL, ma_pt2 REAL, ma_ft1 REAL, ma_ct1 REAL,
  status INTEGER NOT NULL DEFAULT 0   -- 비트: 채널별 단선·무응답
);
CREATE INDEX idx_samples_ts ON samples(ts);
CREATE INDEX idx_samples_test ON samples(test_id, ts);

CREATE TABLE alarms (
  id INTEGER PRIMARY KEY,
  test_id INTEGER,
  code TEXT NOT NULL, message TEXT NOT NULL,
  value REAL, threshold REAL,
  raised_at TEXT NOT NULL, cleared_at TEXT
);

CREATE TABLE events (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT
);
```

- WAL 모드, `synchronous=NORMAL`. 매 주기 커밋해 전원 차단 시 잃는 데이터를 2초 이내로 한다
- 시작 시 `running` 상태 시험이 남아 있으면 '중단됨'으로 표시하고, 화면에서 이어서 기록할지 종료할지 묻는다
- 하루 한 번 `idle_days`가 지난 대기 데이터(test_id가 NULL)를 삭제한다. 시험 데이터는 삭제하지 않는다

## 10. API

| 방식 | 경로 | 내용 |
|---|---|---|
| GET | `/api/status` | 현재값, 통신 상태, 진행 중 시험, 활성 경보 |
| WS | `/ws/live` | 주기마다 현재값 전송 |
| GET | `/api/samples?from=&to=&test_id=&step=` | 기간 조회. 점이 많으면 서버에서 간격 추림 |
| GET | `/api/tests` | 시험 목록 (검색·페이지) |
| POST | `/api/tests` | 시험 시작 (시편명, 조건, 메모) |
| POST | `/api/tests/{id}/stop` | 시험 종료, 요약 계산 |
| PATCH | `/api/tests/{id}` | 메모·시편명 수정 |
| GET | `/api/tests/{id}/csv` | CSV 내려받기 |
| POST | `/api/tests/{id}/export` | USB 등 지정 경로에 CSV 저장 |
| GET | `/api/alarms?active=` | 경보 목록 |
| GET/PUT | `/api/config` | 설정 조회·저장 (검증 실패 시 사유 반환) |
| POST | `/api/calibration/zero` | 영점 맞춤 |
| POST | `/api/calibration/current` | 전류 2점 보정값 계산·저장 |
| GET | `/api/diagnostics` | 모듈별 최근 응답 시간·오류 횟수, 수온 센서 목록 |

- 서버는 `127.0.0.1`에만 연다. 설정으로 내부망 공개를 켤 수 있게만 해 둔다(기본 꺼짐)
- 동시에 진행할 수 있는 시험은 하나다

## 11. 화면

화면 장치: 라즈베리파이 공식 7인치 터치 디스플레이 2 (SC1635). 기본 방향은 세로 720×1280이며 **가로로 돌려 1280×720**으로 쓴다. 정전식 5점 터치, DSI 연결, 전원은 라즈베리파이에서 공급.

공통:

- 한국어, 어두운 배경, 상단에 화면 전환 탭 4개와 시계·통신 상태·경보 표시
- 1280×720 가로 기준으로 설계하고 스크롤 없이 한 화면에 들어오게 한다. 개발 PC에서는 브라우저 창을 1280×720으로 맞춰 확인한다
- 터치 대상(버튼·탭·입력란)은 최소 56×56 px, 본문 글자 18 px 이상, 큰 숫자는 64 px 이상
- 글자 입력(시편명·메모)은 화면 키보드를 쓴다. 프로그램 안에 한글·영문·숫자 화면 키보드를 넣거나 운영체제 화면 키보드가 입력란을 가리지 않게 배치한다. 숫자 입력은 전용 숫자판을 띄운다
- 마우스 올림(hover)에 의존하는 동작을 쓰지 않는다. 확인 창의 버튼은 서로 충분히 떨어뜨린다

1. **모니터링**
   - 큰 숫자 카드: 전단 압력, 후단 압력, 차압, 유량, 수온(필터 입구). 작은 카드: 수온(저수조), 전도도, 적산 유량
   - 실시간 그래프: 화면이 작으므로 한 번에 하나만 보여 주고 압력·차압 / 유량 / 수온을 버튼으로 전환. 10분·1시간 전환
   - 경보가 있으면 상단에 붉은 띠와 해당 카드 강조. 빈 값은 `--`로 표시
2. **시험**
   - 시편명(필수), 시험 조건, 메모 입력 → 시작. 진행 중에는 경과 시간·적산 유량·종료 버튼
   - 종료 시 확인 창, 종료 후 요약(평균·최대·최소·적산) 표시
3. **기록**
   - 시험 목록(최신순, 시편명 검색). 선택하면 그래프와 요약, 경보 내역
   - CSV 내보내기: USB가 꽂혀 있으면 USB에 저장, 없으면 내려받기
4. **설정**
   - 채널 범위·표시 단위, 전류 보정(4·20 mA 입력 안내에 따라 진행), 영점 맞춤, 경보 기준
   - 통신 점검: 모듈별 현재 전류(mA), 응답 시간, 오류 횟수. 수온 센서 고유번호 목록과 지정
   - 잘못 누르지 않도록 저장 전 확인 창

CSV 형식:

- UTF-8 BOM, 쉼표 구분, 첫 줄은 한글 머리글
- 열: 시각, 경과(초), 전단 압력(bar), 후단 압력(bar), 차압(bar), 유량(L/min), 적산 유량(L), 수온-필터 입구(℃), 수온-저수조(℃), 전도도(µS/cm), 상태
- 파일명: `시험번호_시편명_YYYYMMDD_HHMM.csv` (파일명에 쓸 수 없는 문자는 `_`로 바꿈)

## 12. 경보

| 코드 | 조건 | 비고 |
|---|---|---|
| TEMP_HIGH | TT1 또는 TT2 ≥ temp_high_c | 펌프 허용 수온 45 ℃ |
| FLOW_LOW | 시험 중 유량 < flow_low_lpm이 10초 지속 | 시험 중에만 |
| DP_HIGH | 차압 > dp_high_bar | |
| PIN_HIGH | PT1 > p_in_high_bar | |
| WIRE_BREAK_x | 채널 전류 < 3.6 mA | 채널별 |
| OVER_RANGE_x | 채널 전류 > 21 mA | 채널별 |
| COMM_x | 모듈 무응답 5초 이상 | 모듈별 |
| TEMP_COMM_x | 수온 센서 무응답 10초 이상 | 센서별 |

- 발생·해제를 alarms에 기록한다. 해제는 조건이 5초 이상 정상일 때
- 소리는 내지 않는다. 화면 표시만 한다

## 13. 모의 모드

- `mode: sim`이면 실제 장치 없이 동작한다. PC 개발과 검수에 쓴다
- 모의 드라이버는 그럴듯한 값을 만든다: 유량 8 L/min 근처, 전단 2.5 bar, 차압이 시간에 따라 서서히 증가(필터 막힘), 수온이 서서히 상승, 약간의 잡음
- 오류 재현 스위치: 특정 채널 단선, 모듈 무응답, 수온 급상승을 환경 변수나 설정으로 켤 수 있게 한다

## 14. 개발 단계

각 단계는 자동 시험과 함께 완성한다. 완료 기준을 통과하면 다음 단계로 간다. 0~6단계는 모의 모드만으로 진행한다.

| 단계 | 내용 | 완료 기준 |
|---|---|---|
| 0 | 프로젝트 골격, 설정 읽기·검증, 모의 드라이버, README | `python -m flowrig`로 실행되고 모의값이 로그에 출력 |
| 1 | 드라이버 공통 형식, modbus_ai·w1_temp, 환산·보정, 수집 루프 | 환산·보정·단선 판정 단위 시험 통과, 60초 실행 시 주기 오차 ±50 ms 이내 |
| 2 | 저장부, 시험 시작·종료·요약, CSV, 보관 정리 | 시험 흐름과 CSV 내용이 자동 시험으로 확인, 강제 종료 후 재시작 시 데이터 유지 |
| 3 | API·WebSocket | 10절의 모든 경로가 동작, FastAPI 자동 문서로 확인 가능 |
| 4 | 화면 4종 | 모의 모드에서 시험 시작→기록→조회→CSV까지 화면만으로 수행 |
| 5 | 경보, 오류 처리, 중단된 시험 복구 | 오류 재현 스위치로 모든 경보 코드 발생·해제 확인 |
| 6 | 설치 스크립트, systemd, 전체화면 자동 실행(화면 가로 회전·터치 좌표 회전·화면 꺼짐 방지 포함), 운영 문서 | 새 Raspberry Pi OS에서 `install.sh` 한 번으로 설치, 재부팅 후 2분 안에 화면 표시 |
| 7 | `set_address.py`로 모듈 국번 지정, `probe_modbus.py`로 통신 확인, `calibrate.py`로 전류 보정 | 실제 센서 4채널과 수온 2점이 화면에 표시 |
| 8 | 24시간 연속 시험, 문제 수정, 사용 설명서 | 누락 1% 미만, 전원 차단 복구 확인 |

도구 요구사항 (7단계):

- `set_address.py`: 모듈을 **하나만** 통신선에 연결한 상태에서 현재 국번(기본 1)과 새 국번을 받아 레지스터 0x0032에 기록하고, 전원을 껐다 켜라는 안내를 출력한다. 출고 국번이 모두 1이라 여러 개를 동시에 연결하면 안 된다는 경고를 먼저 보여 준다
- `probe_modbus.py`: 지정한 포트·속도에서 국번 1~16을 훑어 응답하는 모듈을 찾고, 각 모듈의 원시값과 환산 전류(mA)를 1초마다 표로 출력한다
- `calibrate.py`: 기준 전류 4 mA와 20 mA를 넣었을 때의 측정값을 받아 채널별 `cal_gain`, `cal_offset_mA`를 계산해 설정 파일에 저장한다

## 15. 품질 기준

- 형식 검사(ruff)와 pytest가 통과해야 한다
- 수집부는 예외로 멈추지 않는다. 모든 예외를 기록하고 다음 주기로 넘어간다
- 로그는 systemd journal로 보낸다. 주기마다 찍는 로그는 넣지 않는다
- README에 개발 실행 방법, 모의 모드 실행, 설치 방법, 설정 항목 설명을 한국어로 적는다

## 16. 아직 정해지지 않은 것

| 항목 | 현재 가정 | 확정 방법 |
|---|---|---|
| JK 모듈 정확도, 센서 루프 전원 공급 여부 | 외부 24 V 루프, 전류 2점 보정 | 판매자 문의, 실물 확인 |
| 유량·전도도 출력 범위 | 0~25 L/min, 0~1,000 µS/cm | 유량계 설정 시 |
| 압력센서 범위 | 0~10 kgf/cm² | 주문 형번 확정 시 |
| 압력 표시 단위 | bar | 화면 시안 승인 시 |
| 화면 설치 위치·고정 방법 | 제어함 문 또는 거치대 | 제어함 도면 확정 시 |
| 정전 대비 장치(UPS) | 없음 | 적용 시 안전 종료 기능 추가 |

가정이 바뀌어도 설정 파일만 고치면 되도록 만든다.
