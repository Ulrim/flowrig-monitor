#!/usr/bin/env python3
"""연속 시험 점검: 저장된 측정값의 누락 비율을 계산한다 (8단계 기준: 누락 1% 미만).

python tools/check_loss.py /var/lib/flowrig/flowrig.db --hours 24
python tools/check_loss.py /var/lib/flowrig/flowrig.db --test-id 3
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timedelta


def analyse(db_path: str, interval: float, test_id: int | None, hours: float | None) -> dict:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    where, args = [], []
    if test_id is not None:
        where.append("test_id = ?")
        args.append(test_id)
    if hours is not None:
        cutoff = datetime.now().astimezone() - timedelta(hours=hours)
        where.append("ts >= ?")
        args.append(cutoff.isoformat(timespec="milliseconds"))
    sql = "SELECT ts, status FROM samples" + (" WHERE " + " AND ".join(where) if where else "")
    rows = db.execute(sql + " ORDER BY ts", args).fetchall()
    db.close()
    if len(rows) < 2:
        return {"samples": len(rows)}
    times = [datetime.fromisoformat(r[0]).timestamp() for r in rows]
    span = times[-1] - times[0]
    expected = round(span / interval) + 1
    gaps = [(times[i], times[i + 1] - times[i]) for i in range(len(times) - 1)]
    long_gaps = [(t, g) for t, g in gaps if g > interval * 1.5]
    return {
        "samples": len(rows),
        "expected": expected,
        "missing": max(0, expected - len(rows)),
        "loss_pct": max(0.0, (expected - len(rows)) / expected * 100),
        "span_s": span,
        "max_gap_s": max(g for _, g in gaps),
        "long_gaps": long_gaps,
        "faulty": sum(1 for r in rows if r[1] != 0),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("db", help="flowrig.db 경로")
    parser.add_argument("--interval", type=float, default=1.0, help="수집 주기(초)")
    parser.add_argument("--test-id", type=int, help="이 시험의 측정값만 본다")
    parser.add_argument("--hours", type=float, help="최근 이 시간만 본다")
    parser.add_argument("--limit-pct", type=float, default=1.0, help="허용 누락 비율(%%)")
    args = parser.parse_args(argv)

    r = analyse(args.db, args.interval, args.test_id, args.hours)
    if r["samples"] < 2:
        print("측정값이 2건 미만입니다.")
        return 1
    print(f"구간 {r['span_s'] / 3600:.2f}시간, 측정 {r['samples']}건 / 예상 {r['expected']}건")
    print(f"누락 {r['missing']}건 ({r['loss_pct']:.3f}%), 가장 긴 간격 {r['max_gap_s']:.2f}초")
    print(f"센서 이상(단선·무응답 등)이 표시된 측정 {r['faulty']}건")
    for t, gap in r["long_gaps"][:20]:
        print(f"  끊김: {datetime.fromtimestamp(t):%Y-%m-%d %H:%M:%S}부터 {gap:.1f}초")
    if len(r["long_gaps"]) > 20:
        print(f"  ... 외 {len(r['long_gaps']) - 20}곳")
    ok = r["loss_pct"] < args.limit_pct
    print("판정: " + ("통과" if ok else f"누락이 {args.limit_pct}% 이상입니다"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
