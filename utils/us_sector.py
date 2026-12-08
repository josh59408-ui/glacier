"""
美股產業分類（sector / industry）補抓

資料來源與每月任務相同（Yahoo 的 ticker.info）。每月任務一次查上千檔，
常被 Yahoo 擋（Invalid Crumb / 無回應），導致網站產業欄顯示「-」。
這裡改成逐檔、慢速、失敗重試，只查需要的股票（入選清單但還沒有產業分類的）。
任何錯誤都不中斷呼叫端。
"""

import time

import pandas as pd
import yfinance as yf
from loguru import logger

_EMPTY = ("", "-", "None", None)


def _missing(info: dict) -> bool:
    return (info or {}).get("sector") in _EMPTY or pd.isna((info or {}).get("sector"))


def fetch_sector(stock_id: str, retries: int = 2, pause: float = 2.0) -> tuple[str, str]:
    """回傳 (sector, industry)；查不到回傳 ("", "")"""
    for attempt in range(retries + 1):
        try:
            info = yf.Ticker(stock_id).info or {}
            return (info.get("sector") or "", info.get("industry") or "")
        except Exception as e:
            msg = str(e)
            if "404" in msg or "Not Found" in msg:
                return ("", "")  # Yahoo 沒有這檔（權證、單位等），不重試
            if attempt < retries:
                time.sleep(pause * (attempt + 1))
    return ("", "")


def fill_missing_sectors(db, stock_ids, stock_info: dict | None = None,
                         limit: int = 80, delay: float = 0.4) -> int:
    """對 stock_ids 中沒有 sector 的股票補抓產業分類並寫入 us_stock_info；回傳補到的檔數。"""
    try:
        info = stock_info if stock_info is not None else db.get_stock_info_dict()
        todo = [s for s in stock_ids if s in info and _missing(info[s])]
        if not todo:
            return 0
        if limit and len(todo) > limit:
            todo = todo[:limit]
        rows = []
        for sid in todo:
            sector, industry = fetch_sector(sid)
            if sector:
                rows.append({"stock_id": sid, "sector": sector, "industry": industry})
            time.sleep(delay)
        if rows:
            db.update_sector_industry(pd.DataFrame(rows))
        logger.info(f"美股產業補抓：查 {len(todo)} 檔，補到 {len(rows)} 檔")
        return len(rows)
    except Exception as e:
        logger.warning(f"美股產業補抓失敗（不影響篩選）: {e}")
        return 0
