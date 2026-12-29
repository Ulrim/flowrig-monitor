# 함께 쓰는 남의 소프트웨어

이 프로그램 자체의 라이선스는 아직 정해지지 않았다([`NOTICE`](NOTICE)). 아래는 이 프로그램에 **들어 있거나**
설치할 때 **함께 설치되는** 남의 소프트웨어와 그 라이선스다. 라이선스 종류는 설치된 꾸러미의 메타데이터
(`License-Expression`, `License`, 분류 항목)에서 확인했다. 정확한 판은 [`deploy/constraints.txt`](deploy/constraints.txt)에 고정돼 있다.

모두 사용·수정·재배포를 허용하는 라이선스이고, 공통 조건은 **저작권 표시와 라이선스 글을 함께 보존하는 것**이다.
펌프를 쓰는 장치에만 따로 설치하는 Zigbee2MQTT는 GPL-3.0이라 조건이 더 있다(아래 [펌프를 쓸 때만](#펌프를-쓸-때만-따로-설치하는-것) 참고).

## 저장소에 들어 있는 것 (프로그램과 함께 배포)

| 이름 | 쓰는 곳 | 라이선스 | 저작권 표시 |
|---|---|---|---|
| uPlot | 그래프. `src/flowrig/static/vendor/`, `cloud/viewer/vendor/` | MIT | Copyright (c) 2022 Leon Sorokin |

라이선스 전문은 같은 폴더의 `uPlot.LICENSE`에 있다. 이 파일은 지우지 않는다.

## 설치할 때 받아 오는 것 (장치의 파이썬 환경에 설치)

저장소에는 들어 있지 않다. 설치·업데이트 스크립트가 PyPI(piwheels)에서 받아 장치의 `/opt/flowrig/.venv`에 설치하며,
각 꾸러미의 라이선스 글은 그 안의 `site-packages/<이름>-<판>.dist-info/`에 함께 설치된다.

| 꾸러미 | 쓰임 | 라이선스 |
|---|---|---|
| fastapi | 웹 API | MIT |
| starlette | fastapi가 쓰는 웹 틀 | BSD-3-Clause |
| uvicorn | 웹 서버 | BSD-3-Clause |
| websockets | WebSocket | BSD-3-Clause |
| pydantic | 설정 검증 | MIT |
| pydantic_core | pydantic의 핵심부 | MIT |
| PyYAML | 설정 파일 읽기 | MIT |
| pymodbus | Modbus RTU 통신 | BSD-3-Clause |
| paho-mqtt | MQTT 통신(펌프 차단기) | EPL-2.0 OR BSD-3-Clause (여기서는 BSD-3-Clause로 쓴다) |
| pyserial | 직렬 통신(RS485) | BSD-3-Clause (메타데이터 표기는 "BSD") |
| anyio | 비동기 처리(starlette가 씀) | MIT |
| h11 | HTTP 처리(uvicorn이 씀) | MIT |
| click | 명령줄 처리(uvicorn이 씀) | BSD-3-Clause |
| idna | 도메인 이름 처리(anyio가 씀) | BSD-3-Clause |
| typing_extensions | 형 표기 보조 | PSF-2.0 |
| typing-inspection | 형 표기 보조(pydantic이 씀) | MIT |
| annotated-types | 형 표기 보조(pydantic이 씀) | MIT |
| annotated-doc | 형 표기 보조(fastapi가 씀) | MIT |
| opentelemetry-api | 딸려 오는 꾸러미(직접 쓰지 않음) | Apache-2.0 |

## 펌프를 쓸 때만 따로 설치하는 것

`deploy/install-pump.sh`를 실행한 장치에만 있다. 저장소에는 **들어 있지 않고**, 설치할 때 장치가 원래 배포처에서 직접 받아
`/opt/flowrig-zigbee`에 둔다. flowrig와 한 프로그램으로 묶이지 않고 따로 도는 프로그램이며, 둘은 MQTT로만 이야기한다.

| 이름 | 판 | 받는 곳 | 라이선스 |
|---|---|---|---|
| Node.js | 24.24.0 | nodejs.org | MIT (들어 있는 다른 소프트웨어의 라이선스는 설치 폴더의 `LICENSE`) |
| Zigbee2MQTT (쓰지 않는 웹 화면 꾸러미 포함) | 2.14.4 | npm (registry.npmjs.org) | GPL-3.0 |
| zigbee-herdsman, zigbee-herdsman-converters | 11.3.0, 26.139.0 | npm | MIT |
| 그 밖에 딸려 오는 꾸러미 약 110개 | [`deploy/zigbee`](deploy/zigbee)의 `package-lock.json` | npm | 각 꾸러미 폴더의 `LICENSE`, `package.json` |
| Mosquitto | 운영체제 꾸러미 | apt | EPL-2.0 또는 EDL-1.0(BSD 계열) |

Zigbee2MQTT는 고치지 않고 그대로 쓴다. 이 프로그램이 설치된 장치나 SD 카드 복사본을 **남에게 넘길 때**는 GPL-3.0에 따라
라이선스 글을 함께 두고(설치 폴더에 들어 있다) 원본 코드를 받을 수 있게 해야 한다. 원본: <https://github.com/Koenkk/zigbee2mqtt> (태그 `2.14.4`).

## 운영체제에서 쓰는 것 (함께 배포하지 않음)

설치 스크립트가 운영체제의 꾸러미 관리자(apt)로 설치하거나 이미 있는 것을 쓴다. 각자의 라이선스는 운영체제 꾸러미에 들어 있다
(여기 적은 종류는 꾸러미 메타데이터로 확인한 것이 아니라 널리 알려진 내용이다).

- Python 3 (PSF), Chromium (BSD 계열 외 여러 가지), SQLite (공개 영역)
- 글꼴: Noto CJK (SIL OFL 1.1), 나눔 글꼴 (SIL OFL 1.1). 화면은 운영체제에 설치된 글꼴을 쓰고, 글꼴 파일을 저장소에 넣지 않았다
- NetworkManager, wlr-randr, git, rsync, curl, OpenSSH 클라이언트 등

## 개발·시험에만 쓰는 것 (장치에 설치되지 않음)

pytest (MIT), ruff (MIT), httpx·httpx2 (BSD-3-Clause) — 메타데이터로 확인.
Playwright (Apache-2.0), ShellCheck (GPL-3.0, 실행만 함) — 널리 알려진 내용.

## 밖의 서비스

인터넷 저장을 켜면 Supabase(저장소)와 Vercel(웹 화면 호스팅)을 쓴다. 소프트웨어를 함께 배포하는 것이 아니라
서비스를 쓰는 것이며, 각 서비스의 이용 약관을 따른다.

## 꾸러미를 바꿀 때

`deploy/constraints.txt`에 꾸러미를 더하거나 판을 올리면 이 표를 함께 고친다. 확인하는 방법:

```bash
.venv/bin/python -c "from importlib import metadata as m; d = m.metadata('fastapi'); print(d['License-Expression'] or d['License'])"
```

`tests/test_docs.py`가 고정된 꾸러미가 모두 이 표에 있는지 본다.
