"""
用 DB 現有股價重算指定日期的美股清單（不抓新股價、不寫 Google Sheet）

用途：當天排程因資料暫缺而漏選，事後資料補齊了，重算那天的 VCP／三線開花／量大強漲。
會印出重算前後每檔的新增／移除。

    python scripts/rerun_us_filters.py --date 2026-12-15
    python scripts/rerun_us_filters.py --date 2026-12-15 --only SPWH   # 只改這些股票，其餘維持原樣
    python scripts/rerun_us_filters.py --date 2026-12-17 --date 2026-12-18 --types vcp --refresh-index
"""
import argparse
import sqlite3
import sys
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

from tasks.us_daily_task import USDailyTask

TYPES = ("vcp", "sanxian", "volume_surge")


def snapshot(db_path: str, d: str) -> set:
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT filter_type, stock_id FROM us_filter_result WHERE filter_date = ?", (d,)
    ).fetchall()
    conn.close()
    return set(rows)


def restore_others(db_path: str, d: str, only: set, saved: list, cols: list) -> None:
    """--only 時：不在名單內的股票，結果還原成重算前的樣子"""
    conn = sqlite3.connect(db_path)
    marks = ",".join("?" * len(only))
    conn.execute(
        f"DELETE FROM us_filter_result WHERE filter_date = ? AND stock_id NOT IN ({marks})",
        (d, *sorted(only)),
    )
    keep = [c for c in cols if c != "id"]
    idx = [cols.index(c) for c in keep]
    conn.executemany(
        f"INSERT INTO us_filter_result ({','.join(keep)}) VALUES ({','.join('?' * len(keep))})",
        [[r[i] for i in idx] for r in saved if r[cols.index("stock_id")] not in only],
    )
    conn.commit()
    conn.close()


def restore_types(db_path: str, d: str, types: set, saved: list, cols: list) -> None:
    """--types 時：沒指定的清單類型，結果還原成重算前的樣子"""
    conn = sqlite3.connect(db_path)
    marks = ",".join("?" * len(types))
    conn.execute(
        f"DELETE FROM us_filter_result WHERE filter_date = ? AND filter_type NOT IN ({marks})",
        (d, *sorted(types)),
    )
    keep = [c for c in cols if c != "id"]
    idx = [cols.index(c) for c in keep]
    conn.executemany(
        f"INSERT INTO us_filter_result ({','.join(keep)}) VALUES ({','.join('?' * len(keep))})",
        [[r[i] for i in idx] for r in saved if r[cols.index("filter_type")] not in types],
    )
    conn.commit()
    conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, action="append", help="可重複指定多天")
    ap.add_argument("--only", help="只改這些股票（逗號分隔），其餘股票的結果維持原樣")
    ap.add_argument("--types", help="只改這些清單（vcp,sanxian,volume_surge），其餘維持原樣")
    ap.add_argument("--refresh-index", action="store_true", help="重算前先重抓大盤指數並覆蓋")
    a = ap.parse_args()
    types = {x.strip() for x in a.types.split(",")} if a.types else None
    if types and not types <= set(TYPES):
        ap.error(f"--types 只能是 {TYPES}")
    only = {x.strip().upper() for x in a.only.split(",")} if a.only else None

    task = USDailyTask()
    db_path = task.db.db_path
    total = Counter()
    if a.refresh_index:
        last = max(date.fromisoformat(d) for d in a.date)
        if not task._fetch_and_save_market_index(last):
            logger.error(f"抓不到 {last} 的大盤指數，停止重算")
            return 1
    for d in a.date:
        target = date.fromisoformat(d)
        before = snapshot(db_path, d)
        conn = sqlite3.connect(db_path)
        cur = conn.execute("SELECT * FROM us_filter_result WHERE filter_date = ?", (d,))
        cols = [c[0] for c in cur.description]
        saved = cur.fetchall()
        conn.close()
        vcp, sanxian, vol, mr = task._run_filters(target)
        if only:
            restore_others(db_path, d, only, saved, cols)
        if types:
            restore_types(db_path, d, types, saved, cols)
        after = snapshot(db_path, d)
        logger.info(f"{d}: 重算結果 VCP {len(vcp)}、三線 {len(sanxian)}、量大 {len(vol)}，S&P 20 日 {mr:.2%}"
                    + (f"（只套用 {','.join(sorted(only))}）" if only else ""))
        for t, s in sorted(after - before):
            logger.info(f"  {d} {s} 新增 {t}")
            total[f"新增 {t}"] += 1
        for t, s in sorted(before - after):
            logger.info(f"  {d} {s} 移除 {t}")
            total[f"移除 {t}"] += 1
    logger.info(f"清單差異：{dict(total) or '無'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
