#!/usr/bin/env python3
"""USB 백업에서 측정 자료(flowrig.db)를 되살린다. 화면에서는 설정만 되살릴 수 있다.

프로그램을 멈춘 뒤에 실행한다. 지금 있는 자료는 지우지 않고 옆에 이름을 바꿔 둔다.

sudo systemctl stop flowrig
sudo -u <서비스 사용자> /opt/flowrig/.venv/bin/python tools/restore.py \\
    /media/<사용자>/<USB>/flowrig/backup_20261225_143000 --config /etc/flowrig/config.yaml
sudo systemctl start flowrig

--with-config 를 붙이면 백업의 설정(보정값·영점·경보 기준 등)도 함께 되살린다.
데이터 위치·통신 포트 같은 설치 항목은 이 장치의 값을 그대로 둔다.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import yaml

from flowrig.config import (
    Config,
    ConfigError,
    apply_sim_env,
    find_config_path,
    keep_install_level,
    load_config,
    parse_config,
    save_config,
)


def program_is_running(port: int) -> bool:
    """프로그램이 떠 있으면 저장 파일을 바꿔치기하면 안 된다."""
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2).close()
    except urllib.error.HTTPError:
        return True  # 응답은 했다
    except OSError:
        return False
    return True


def check_database(path: Path) -> str | None:
    """되살릴 파일이 온전한 저장 파일인지 본다. 문제가 있으면 그 까닭."""
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            result = db.execute("PRAGMA quick_check").fetchone()[0]
            db.execute("SELECT COUNT(*) FROM tests").fetchone()
        finally:
            db.close()
    except sqlite3.Error as exc:
        return str(exc)
    return None if result == "ok" else str(result)


def restore(backup: Path, config: Config, config_path: Path, with_config: bool) -> list[str]:
    """되살리고, 한 일을 한 줄씩 돌려준다."""
    done = []
    source = backup / "flowrig.db"
    target = apply_sim_env(config).db_path
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    partial = target.with_name(target.name + ".restore-part")
    shutil.copyfile(source, partial)
    # 지금 있는 자료는 지우지 않는다
    for suffix in ("", "-wal", "-shm"):
        old = target.with_name(target.name + suffix)
        if old.exists():
            kept = target.with_name(f"{target.name}.before-restore-{stamp}{suffix}")
            old.rename(kept)
            if not suffix:
                done.append(f"지금 있던 자료를 옮겨 두었습니다: {kept}")
    partial.rename(target)
    done.append(f"측정 자료를 되살렸습니다: {target}")
    if with_config:
        incoming = parse_config(yaml.safe_load((backup / "config.yaml").read_text("utf-8")))
        kept_config = config_path.with_name(f"{config_path.name}.before-restore-{stamp}")
        shutil.copyfile(config_path, kept_config)
        save_config(keep_install_level(config, incoming), config_path)
        done.append(f"설정을 되살렸습니다(이전 설정: {kept_config})")
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="USB 백업에서 측정 자료 되살리기")
    parser.add_argument("backup", help="백업 폴더 (…/flowrig/backup_YYYYMMDD_HHMMSS)")
    parser.add_argument("--config", help="설정 파일 경로 (기본: /etc/flowrig/config.yaml)")
    parser.add_argument("--with-config", action="store_true", help="설정도 함께 되살린다")
    args = parser.parse_args(argv)

    backup = Path(args.backup)
    if not (backup / "flowrig.db").is_file():
        print(f"이 폴더에는 측정 자료(flowrig.db)가 없습니다: {backup}")
        return 2
    try:
        config_path = find_config_path(args.config)
        config = load_config(config_path)
    except ConfigError as exc:
        print(exc)
        return 2
    if program_is_running(config.server.port):
        print("프로그램이 실행 중입니다. 먼저 멈추세요:  sudo systemctl stop flowrig")
        return 1
    problem = check_database(backup / "flowrig.db")
    if problem:
        print(f"백업 파일이 온전하지 않아 되살리지 않았습니다: {problem}")
        return 1
    try:
        lines = restore(backup, config, config_path, args.with_config)
    except (OSError, ConfigError, yaml.YAMLError) as exc:
        print(f"되살리지 못했습니다: {exc}")
        return 1
    print("\n".join(lines))
    print("이제 프로그램을 시작하세요:  sudo systemctl start flowrig")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
