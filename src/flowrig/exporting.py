"""내보내기와 백업: 시험 요약 CSV, 한꺼번에 내보내기, USB가 없을 때의 보관, 백업·설정 되살리기.

오래 걸리는 일(여러 시험 내보내기, 백업)은 뒤에서 하나씩만 돌리고 진행 상황을 알려 준다.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from flowrig import __version__
from flowrig.config import Config, ConfigError, config_file_data, keep_install_level, parse_config
from flowrig.convert import from_bar
from flowrig.storage import ABORTED, DONE, INTERRUPTED, RUNNING, Test, csv_filename, now_iso

if TYPE_CHECKING:
    from flowrig.runtime import Runtime

log = logging.getLogger(__name__)

SUMMARY_SUFFIX = "_요약"
BACKUP_PREFIX = "backup_"
BACKUP_NAME_RE = re.compile(r"^backup_\d{8}_\d{6}$")
BACKUP_INFO = "backup_info.json"
FAT_MAX_FILE_BYTES = 4 * 1024**3 - 1  # FAT32는 파일 하나가 4 GB를 넘지 못한다
COPY_CHUNK = 1024 * 1024
KV_LAST_BACKUP = "last_backup_at"

STATUS_TEXT = {
    RUNNING: "진행 중",
    DONE: "완료",
    ABORTED: "중단",
    INTERRUPTED: "중단됨(꺼짐)",
}
# (요약 항목, 이름, 단위, 소수 자릿수). 압력은 표시 단위로 바꿔 적는다
_SUMMARY_ROWS = (
    ("p_in_bar", "전단 압력", None, 3),
    ("p_out_bar", "후단 압력", None, 3),
    ("dp_bar", "차압", None, 3),
    ("flow_lpm", "유량", "L/min", 2),
    ("temp_in_c", "수온-필터 입구", "℃", 2),
    ("temp_tank_c", "수온-저수조", "℃", 2),
    ("cond_us", "전도도", "µS/cm", 1),
)
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


class ExportError(Exception):
    """내보내기·백업을 할 수 없다. code로 까닭을 구분한다."""

    def __init__(self, message: str, code: str = "failed") -> None:
        super().__init__(message)
        self.code = code


def safe_cell(value: Any) -> Any:
    """사람이 적은 글이 엑셀에서 수식으로 실행되지 않게 한다."""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    total = max(0, round(seconds))
    return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"


def _clock_text(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        return f"{datetime.fromisoformat(iso):%Y-%m-%d %H:%M:%S}"
    except ValueError:
        return iso


def _num(value: float | None, digits: int) -> str:
    return "" if value is None else f"{value:.{digits}f}"


# 시험 중 펌프가 이보다 오래 꺼져 있었으면 평균이 운전 중의 값이 아니라고 알린다.
# 끝날 때 꺼짐을 확인하는 몇 초는 치지 않는다 (화면은 pump.js의 OFF_NOTE_S)
OFF_NOTE_S = 10.0


def summary_filename(test: Test) -> str:
    name = csv_filename(test)
    stem = name[:-4] if name.lower().endswith(".csv") else name
    return f"{stem}{SUMMARY_SUFFIX}.csv"


def _pump_rows(pump: dict[str, Any] | None) -> list[list[Any]]:
    """펌프와 함께 한 시험에만 있는 줄들."""
    if not pump:
        return []
    rows: list[list[Any]] = [
        ["펌프가 켜져 있던 시간(시:분:초)", format_duration(pump.get("run_s"))],
        ["펌프가 쓴 전력량(Wh, 어림값)", _num(pump.get("energy_wh"), 1)],
        ["펌프 자동 정지 횟수", pump.get("stops", 0)],
    ]
    if pump.get("target_duration_s") is not None:
        rows.append(["목표 시간(시:분:초)", format_duration(pump["target_duration_s"])])
    if pump.get("target_volume_l") is not None:
        rows.append(["목표 유량(L)", _num(pump["target_volume_l"], 1)])
    if pump.get("end_text"):
        rows.append(["마친 까닭", pump["end_text"]])
    off_s = pump.get("off_s") or 0.0
    if pump.get("run_s") and off_s >= OFF_NOTE_S:
        rows.append(["시험 중 펌프가 꺼져 있던 시간(시:분:초)", format_duration(off_s)])
        rows.append(["참고", "평균에는 펌프가 멈춰 있던 시간도 들어 있습니다"])
    if pump.get("stop_unconfirmed"):
        rows.append(["주의", "펌프 정지 확인 안 됨"])
    return rows


def summary_rows(rt: Runtime, test_id: int) -> list[list[Any]]:
    """시험 한 건의 정보·요약·경보·센서 설정을 '항목, 값' 줄들로 만든다."""
    storage, config = rt.storage, rt.config
    test = storage.get_test(test_id)
    summary = test.summary if test.summary is not None else storage.summarize(test_id)
    unit = config.display.pressure_unit
    p_label = {"kgf/cm2": "kgf/cm²"}.get(unit, unit)
    p_digits = 1 if unit == "kPa" else 3
    rows: list[list[Any]] = [
        ["시험 정보"],
        ["시험 번호", test.id],
        ["시편명", safe_cell(test.name)],
        ["시험 조건", safe_cell(test.condition or "")],
        ["메모", safe_cell(test.note or "")],
        ["시작", _clock_text(test.started_at)],
        ["종료", _clock_text(test.ended_at)],
        ["시험 시간(시:분:초)", format_duration(summary.get("duration_s"))],
        ["상태", STATUS_TEXT.get(test.status, test.status)],
        ["측정 수", "" if summary.get("samples") is None else summary["samples"]],
    ]
    rows += _pump_rows(summary.get("pump"))
    if summary.get("lost_samples"):
        rows.append(["저장하지 못한 측정 수", summary["lost_samples"]])
    rows += [[], ["요약"], ["항목", "단위", "평균", "최소", "최대"]]
    for key, label, row_unit, digits in _SUMMARY_ROWS:
        stats = summary.get(key) or {}
        if key == "cond_us" and stats.get("avg") is None:
            continue  # 전도도를 재지 않은 시험
        is_pressure = row_unit is None

        def text(v: float | None, pressure: bool = is_pressure, d: int = digits) -> str:
            if v is None:
                return ""
            return _num(from_bar(v, unit), p_digits) if pressure else _num(v, d)

        rows.append(
            [
                label,
                p_label if is_pressure else row_unit,
                text(stats.get("avg")),
                text(stats.get("min")),
                text(stats.get("max")),
            ]
        )
    for e in summary.get("extras") or []:  # 직접 입력한 센서. 단위는 이름에 들어 있다
        cells = (_num(e[k], 3) for k in ("avg", "min", "max"))
        rows.append([safe_cell(e["label"]), "", *cells])
    rows.append(["적산 유량", "L", _num(summary.get("total_l"), 2)])
    alarms = list(reversed(storage.list_test_alarms(test_id, limit=1000)))
    rows += [[], ["경보 내역"]]
    if alarms:
        rows.append(["경보", "발생", "해제", "값", "기준", "비고"])
        for a in alarms:
            rows.append(
                [
                    safe_cell(a["message"]),
                    _clock_text(a["raised_at"]),
                    _clock_text(a["cleared_at"]),
                    "" if a["value"] is None else f"{a['value']:g}",
                    "" if a["threshold"] is None else f"{a['threshold']:g}",
                    "시험을 시작할 때 이미 떠 있던 경보" if a.get("active_at_start") else "",
                ]
            )
    else:
        rows.append(["없음"])
    rows += [[], ["센서 설정(내보낸 시점의 값)"]]
    rows.append(
        ["센서", "4 mA 값", "20 mA 값", "단위", "전류 보정 배율", "전류 보정 값(mA)", "영점"]
    )
    for key in config.channel_keys:
        ch = config.channels[key]
        rows.append(
            [
                safe_cell(ch.name),
                f"{ch.min:g}",
                f"{ch.max:g}",
                ch.unit,
                f"{ch.cal_gain:g}",
                f"{ch.cal_offset_mA:g}",
                f"{ch.zero:g}",
            ]
        )
    rows += [
        [],
        ["장치"],
        ["장치 이름", safe_cell(config.cloud.device_name)],
        ["프로그램 판", rt.version_text],
        ["내보낸 시각", f"{datetime.now():%Y-%m-%d %H:%M:%S}"],
    ]
    return rows


def _rows_text(rows: list[list[Any]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerows(rows)
    return out.getvalue()


def summary_csv_bytes(rt: Runtime, test_id: int) -> bytes:
    """요약 CSV 한 파일(UTF-8 BOM)."""
    return _rows_text(summary_rows(rt, test_id)).encode("utf-8-sig")


def iter_report_csv_bytes(rt: Runtime, test_id: int) -> Iterator[bytes]:
    """요약 + 빈 줄 + 측정값 표를 한 파일로(전달용). 측정값 표는 본 CSV와 같다."""
    head = summary_rows(rt, test_id) + [[], ["측정값"]]
    yield _rows_text(head).encode("utf-8-sig")
    for piece in rt.storage.iter_csv(test_id, rt.config.display.pressure_unit):
        yield piece.encode("utf-8")


# --- 파일 쓰기 ---------------------------------------------------------------------


def fsync_dir(directory: Path) -> None:
    """폴더 항목까지 저장장치에 내려 보낸다(바로 USB를 뽑아도 파일이 남게). 안 되면 넘어간다."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_atomic(path: Path, pieces: Iterator[bytes] | list[bytes]) -> Path:
    """.part에 다 쓴 뒤 제 이름으로 바꾼다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    try:
        with open(partial, "wb") as f:
            for piece in pieces:
                f.write(piece)
            f.flush()
            os.fsync(f.fileno())
        os.replace(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return path


def _copy_file(src: Path, dst: Path) -> None:
    def pieces() -> Iterator[bytes]:
        with open(src, "rb") as f:
            while chunk := f.read(COPY_CHUNK):
                yield chunk

    write_atomic(dst, pieces())


def filesystem_type(path: Path, mounts_file: Path = Path("/proc/mounts")) -> str | None:
    """path가 놓인 저장장치의 파일 시스템 종류(vfat 등). 알 수 없으면 None."""
    try:
        lines = mounts_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    target = str(path.resolve())
    best, kind = "", None
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mount = parts[1].replace("\\040", " ")
        if (target == mount or target.startswith(mount.rstrip("/") + "/")) and len(mount) > len(
            best
        ):
            best, kind = mount, parts[2]
    return kind


def parse_day(text: str | None, what: str) -> date | None:
    if text is None or text == "":
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ExportError(f"{what} 날짜는 2026-12-25처럼 적어야 합니다.", "bad_date") from exc


# --- 뒤에서 도는 작업 ----------------------------------------------------------------


class Job:
    """한 번에 하나만 도는 긴 작업과 그 진행 상황."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._state: dict[str, Any] = {"state": "idle", "kind": None}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    @property
    def running(self) -> bool:
        return self.snapshot()["state"] == "running"

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def update(self, **fields: Any) -> None:
        with self._lock:
            self._state.update(fields)

    def start(self, kind: str, work: Callable[[Job], dict[str, Any]], **fields: Any) -> dict:
        with self._lock:
            if self._state["state"] == "running":
                raise ExportError(
                    "다른 내보내기·백업이 아직 끝나지 않았습니다. 끝난 뒤 다시 하세요.", "busy"
                )
            self._cancel.clear()
            self._state = {
                "state": "running",
                "kind": kind,
                "done": 0,
                "total": None,
                "message": None,
                "error": None,
                "started_at": now_iso(),
                "finished_at": None,
                **fields,
            }

            def run() -> None:
                try:
                    result = work(self)
                    self.update(state="cancelled" if self.cancelled else "done", **result)
                except ExportError as exc:
                    self.update(state="error", error=str(exc), code=exc.code)
                except OSError as exc:
                    log.warning("%s 실패: %s", kind, exc)
                    self.update(
                        state="error",
                        code="io",
                        error=f"저장장치에 쓰지 못했습니다(뽑혔거나 가득 찼을 수 있습니다): {exc}",
                    )
                except Exception as exc:
                    log.exception("%s 실패", kind)
                    self.update(state="error", code="failed", error=f"작업에 실패했습니다: {exc}")
                finally:
                    self.update(finished_at=now_iso())

            self._thread = threading.Thread(target=run, name=f"flowrig-{kind}", daemon=True)
            self._thread.start()
            return dict(self._state)

    def cancel(self) -> None:
        self._cancel.set()

    def wait(self, timeout: float | None = None) -> dict[str, Any]:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return self.snapshot()


class Exporter:
    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self.job = Job()

    # --- 시험 한 건 ---------------------------------------------------------------

    def write_test(self, test_id: int, directory: Path) -> list[Path]:
        """측정값 CSV와 요약 CSV를 directory에 쓴다."""
        rt = self.rt
        data = rt.storage.export_csv(test_id, directory, rt.config.display.pressure_unit)
        test = rt.storage.get_test(test_id)
        summary = write_atomic(directory / summary_filename(test), [summary_csv_bytes(rt, test_id)])
        fsync_dir(directory)
        return [data, summary]

    # --- USB가 없을 때 보관해 둔 파일 --------------------------------------------------

    def pending(self) -> list[dict[str, Any]]:
        """장치 안 내보내기 폴더에 남아 있는 파일(아직 USB로 옮기지 않은 것)."""
        folder = self.rt.config.export_dir
        try:
            files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix == ".csv")
        except OSError:
            return []
        out = []
        for p in files:
            try:
                st = p.stat()
            except OSError:
                continue
            out.append(
                {
                    "name": p.name,
                    "bytes": st.st_size,
                    "saved_at": datetime.fromtimestamp(st.st_mtime)
                    .astimezone()
                    .isoformat(timespec="seconds"),
                }
            )
        return out

    def copy_pending(self) -> dict[str, Any]:
        """보관해 둔 파일을 USB로 옮긴다(옮긴 것은 장치에서 지운다)."""
        usb = self.rt.usb_targets()
        if not usb:
            raise ExportError("USB 저장장치가 꽂혀 있지 않습니다. 꽂은 뒤 다시 누르세요.", "no_usb")
        target = usb[0] / "flowrig"
        folder = self.rt.config.export_dir
        copied = []
        try:
            for item in self.pending():
                src = folder / item["name"]
                _copy_file(src, target / item["name"])
                copied.append(item["name"])
            fsync_dir(target)
        except OSError as exc:
            raise ExportError(
                f"USB에 옮기지 못했습니다(뽑혔거나 가득 찼을 수 있습니다): {exc}", "io"
            ) from exc
        for name in copied:  # USB에 다 내려간 뒤에만 지운다
            (folder / name).unlink(missing_ok=True)
        return {"copied": copied, "target": str(target)}

    def clear_pending(self) -> int:
        folder = self.rt.config.export_dir
        count = 0
        for item in self.pending():
            (folder / item["name"]).unlink(missing_ok=True)
            count += 1
        return count

    # --- 여러 시험 한꺼번에 ----------------------------------------------------------

    def tests_between(self, start: date | None, end: date | None, search: str | None) -> list[Test]:
        storage = self.rt.storage
        found: list[Test] = []
        offset = 0
        while True:
            page = storage.list_tests(search, 200, offset)
            if not page:
                break
            offset += len(page)
            for t in page:
                try:
                    day = datetime.fromisoformat(t.started_at).date()
                except ValueError:
                    continue
                if (start is None or day >= start) and (end is None or day <= end):
                    found.append(t)
        return sorted(found, key=lambda t: t.id)

    def start_export_all(
        self, start: date | None, end: date | None, search: str | None
    ) -> dict[str, Any]:
        if start and end and end < start:
            raise ExportError("끝 날짜가 시작 날짜보다 앞섭니다.", "bad_date")
        tests = self.tests_between(start, end, search)
        if not tests:
            raise ExportError("그 기간에는 내보낼 시험이 없습니다.", "empty")
        usb = self.rt.usb_targets()
        if usb:
            target, kind = usb[0] / "flowrig", "usb"
        else:
            target, kind = self.rt.config.export_dir, "local"

        def work(job: Job) -> dict[str, Any]:
            files: list[str] = []
            for i, test in enumerate(tests):
                if job.cancelled:
                    break
                job.update(message=f"{test.id}번 {test.name}")
                files += [p.name for p in self.write_test(test.id, target)]
                job.update(done=i + 1)
            return {"files": files, "message": None}

        return self.job.start(
            "export_all", work, total=len(tests), target=kind, path=str(target), files=[]
        )

    # --- 백업 --------------------------------------------------------------------

    def start_backup(self, include_data: bool = True) -> dict[str, Any]:
        """설정(과 측정 자료 전체)을 USB의 flowrig/backup_날짜_시각/ 에 복사한다."""
        rt = self.rt
        usb = rt.usb_targets()
        if not usb:
            raise ExportError("USB 저장장치가 꽂혀 있지 않습니다. 꽂은 뒤 다시 누르세요.", "no_usb")
        root = usb[0]
        db_path = rt.config.db_path
        if include_data:
            try:
                need = db_path.stat().st_size
            except OSError:
                need = 0
            wal = db_path.with_name(db_path.name + "-wal")
            if wal.exists():
                need += wal.stat().st_size
            try:
                free = shutil.disk_usage(root).free
            except OSError:
                free = None
            if free is not None and free < need + 16 * 1024 * 1024:
                raise ExportError(
                    f"USB의 남은 공간이 부족합니다(필요 {need // 1024**2 + 16} MB, "
                    f"남은 공간 {free // 1024**2} MB).",
                    "usb_full",
                )
            if need > FAT_MAX_FILE_BYTES and filesystem_type(root) in ("vfat", "msdos"):
                raise ExportError(
                    "측정 자료가 4 GB를 넘어 이 USB(FAT32 형식)에는 담을 수 없습니다. "
                    "exFAT 형식의 USB를 쓰세요.",
                    "too_big_for_fat",
                )
        name = f"{BACKUP_PREFIX}{datetime.now():%Y%m%d_%H%M%S}"
        folder = root / "flowrig" / name

        def work(job: Job) -> dict[str, Any]:
            folder.mkdir(parents=True, exist_ok=True)
            job.update(message="설정을 복사하는 중")
            text = yaml.safe_dump(
                config_file_data(rt.file_config),
                allow_unicode=True,
                sort_keys=False,
            )
            write_atomic(folder / "config.yaml", [text.encode("utf-8")])
            job.update(done=1)
            db_bytes = None
            if include_data:
                job.update(message="측정 자료를 복사하는 중(자료가 많으면 몇 분 걸립니다)")
                db_bytes = backup_database(db_path, folder / "flowrig.db")
                job.update(done=2)
            created = now_iso()
            info = {
                "created_at": created,
                "version": rt.version_text,
                "commit": rt.build,
                "program_version": __version__,
                "device_name": rt.config.cloud.device_name,
                "includes_data": include_data,
                "db_bytes": db_bytes,
            }
            write_atomic(
                folder / BACKUP_INFO,
                [json.dumps(info, ensure_ascii=False, indent=2).encode("utf-8")],
            )
            fsync_dir(folder)
            fsync_dir(folder.parent)
            try:
                rt.storage.kv_set(KV_LAST_BACKUP, created)
                rt.storage.add_event("backup", f"USB로 백업: {name}")
            except Exception:
                log.exception("백업 기록 실패")
            return {"name": name, "db_bytes": db_bytes, "message": None}

        return self.job.start(
            "backup",
            work,
            total=2 if include_data else 1,
            target="usb",
            path=str(folder),
            name=name,
            includes_data=include_data,
        )

    def backups(self) -> list[dict[str, Any]]:
        """꽂혀 있는 USB에 있는 백업 목록(최신순)."""
        out = []
        for root in self.rt.usb_targets():
            base = root / "flowrig"
            try:
                folders = [p for p in base.iterdir() if p.is_dir() and BACKUP_NAME_RE.match(p.name)]
            except OSError:
                continue
            for folder in folders:
                if not (folder / "config.yaml").is_file():
                    continue
                try:
                    info = json.loads((folder / BACKUP_INFO).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    info = {}
                if not isinstance(info, dict):
                    info = {}
                out.append(
                    {
                        "name": folder.name,
                        "usb": str(root),
                        "created_at": info.get("created_at"),
                        "version": info.get("version"),
                        "device_name": info.get("device_name"),
                        "includes_data": (folder / "flowrig.db").is_file(),
                    }
                )
        return sorted(out, key=lambda b: b["name"], reverse=True)

    def load_backup_config(self, name: str) -> Config:
        """백업의 설정을 읽어 검증한다. 설치 수준 항목은 지금 장치의 값을 그대로 둔다."""
        if not BACKUP_NAME_RE.match(name or ""):
            raise ExportError("백업 이름이 올바르지 않습니다.", "bad_name")
        for item in self.backups():
            if item["name"] == name:
                path = Path(item["usb"]) / "flowrig" / name / "config.yaml"
                break
        else:
            raise ExportError("USB에서 그 백업을 찾지 못했습니다.", "not_found")
        try:
            if path.stat().st_size > 1024 * 1024:
                raise ExportError("백업의 설정 파일이 너무 큽니다.", "bad_backup")
            incoming = parse_config(yaml.safe_load(path.read_text(encoding="utf-8")))
            return keep_install_level(self.rt.file_config, incoming)
        except (OSError, yaml.YAMLError, ConfigError) as exc:
            raise ExportError(f"백업의 설정을 읽지 못했습니다: {exc}", "bad_backup") from exc

    def last_backup_at(self) -> str | None:
        try:
            return self.rt.storage.kv_get(KV_LAST_BACKUP)
        except Exception:
            return None


def backup_database(source: Path, target: Path) -> int:
    """실행 중에도 안전한 DB 사본을 만든다(SQLite 백업 기능). 사본의 크기를 돌려준다.

    읽기 전용 연결을 따로 열어 한 번에 복사한다. WAL에서는 읽는 쪽이 쓰는 쪽을 막지 않으므로
    복사하는 동안에도 수집은 계속된다. (조금씩 나눠 복사하면 그 사이 수집이 한 줄 쓸 때마다
    복사가 처음부터 다시 시작되어 끝나지 않는다.)
    """
    partial = target.with_name(target.name + ".part")
    partial.unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(partial)
        try:
            src.backup(dst)
        finally:
            dst.close()
        with open(partial, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(partial, target)
    except sqlite3.Error as exc:
        partial.unlink(missing_ok=True)
        raise ExportError(f"측정 자료를 복사하지 못했습니다: {exc}", "db") from exc
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    finally:
        src.close()
    return target.stat().st_size
