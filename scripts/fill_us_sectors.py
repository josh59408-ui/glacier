"""
一次性補抓：網站上出現過、但還沒有產業分類的美股（逐檔慢速查 Yahoo）
之後由每日美股任務對當天入選的股票自動補抓（utils/us_sector.py）。
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from data.us_database import USSQLiteDatabase
from utils.us_sector import fill_missing_sectors


def main() -> None:
    db = USSQLiteDatabase()
    conn = sqlite3.connect(db.db_path)
    ids = sorted(s for (s,) in conn.execute("SELECT DISTINCT stock_id FROM us_filter_result"))
    conn.close()
    n = fill_missing_sectors(db, ids, limit=0, delay=0.6)
    print(f"✅ 補到 {n} 檔")


if __name__ == "__main__":
    main()
