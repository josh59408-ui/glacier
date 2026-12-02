"""
台股：只用 DB 現有股價重算指定日期的篩選結果（不重抓股價）

為什麼需要：用 `main.py daily <過去日期>` 補跑時，yfinance 回傳的是「今天回頭還原」的
價格，之後有減資/除權息的股票會被寫成另一套價位，跟 DB 其他日期的原始價接不起來
（2026-12-02 補跑 11/03~11/30 時 18 檔被寫壞）。股價正確時，只需要重算篩選。

用法：
    python scripts/recompute_tw_filters.py 2026-11-03 2026-11-04 ...
"""
import sqlite3
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from config.settings import SQLITE_DB_PATH
from tasks.daily_task import DailyTask


def main(dates: list[str]) -> None:
    task = DailyTask()
    for d in dates:
        target = date.fromisoformat(d)
        # save_filter_results 在結果為空時不會刪舊資料，先整天清掉，避免殘留舊結果
        conn = sqlite3.connect(SQLITE_DB_PATH)
        conn.execute("DELETE FROM filter_result WHERE filter_date = ?", (d,))
        conn.commit()
        conn.close()
        vcp, sanxian, vol, mret = task._run_filters(target)
        logger.info(f"{d} 重算完成：VCP {len(vcp)} / 三線 {len(sanxian)} / 量大 {len(vol)} / 大盤20日 {mret:.2%}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("請指定日期，例如：python scripts/recompute_tw_filters.py 2026-11-03")
    main(sys.argv[1:])
