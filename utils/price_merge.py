"""
股價「重抓」時與資料庫既有值合併的規則（台股 daily_price、美股 us_daily_price 共用）

實測（2026-11-03～12-07，對照證交所/櫃買官方行情，約 4 萬筆）：
- 當天收盤後抓的 Yahoo 資料：收盤 100% 正確、成交量與官方差 ≤1% 的有 94.8%，
  但最高價約每 200 筆錯 1 筆、最低價約每 125 筆錯 1 筆
- 隔天重抓的 Yahoo 歷史資料：開高低收 99.95% 正確，但成交量平均少約 1%
  （只有 47% 與官方差 ≤1%）
- 兩者的成交量都不會比官方多

所以重抓已存在的日期時：
- 開高低收用新抓的（更正盤中留下的錯誤高低點）
- 成交量取新舊較大者（保留當天抓到的完整量；當天偶發的錯誤小值，例如只記 1 股，
  會被重抓的量取代）
- 回頭重抓「過去」的日期時，若收盤價和既有值不同，代表 Yahoo 換了價格基準
  （除權息還原、減資換算等），這種股票整筆不動，交給除權息/減資的流程處理
"""

import sqlite3
from datetime import date, datetime

import pandas as pd
from loguru import logger

CLOSE_TOLERANCE = 0.0051  # 半分錢以內視為同一個收盤價（浮點誤差）


def _date_str(d) -> str:
    if isinstance(d, (date, datetime, pd.Timestamp)):
        return pd.Timestamp(d).strftime("%Y-%m-%d")
    return str(d)[:10]


def load_existing(db_path: str, dates: list[str], table: str = "daily_price") -> pd.DataFrame:
    """讀取指定日期已存在的股價（stock_id, date, open/high/low/close, volume）"""
    if not dates:
        return pd.DataFrame()
    conn = sqlite3.connect(db_path)
    try:
        q = ",".join("?" * len(dates))
        return pd.read_sql(
            "SELECT stock_id, date, open_price AS old_open, high_price AS old_high, "
            "low_price AS old_low, close_price AS old_close, volume AS old_volume "
            f"FROM {table} WHERE date IN ({q})",
            conn, params=dates,
        )
    finally:
        conn.close()


def merge_with_existing(db_path: str, price_df: pd.DataFrame, protect_close: bool,
                        table: str = "daily_price") -> pd.DataFrame:
    """把新抓的股價和資料庫既有值合併，回傳要寫入的資料。

    Args:
        price_df: 新抓的股價（欄位 stock_id, date, open, high, low, close, volume）
        protect_close: True 時，收盤價和既有值不同的股票不寫入（回頭重抓過去日期用）
    """
    if price_df.empty:
        return price_df
    df = price_df.copy()
    df["_d"] = df["date"].map(_date_str)
    old = load_existing(db_path, sorted(df["_d"].unique()), table)
    if old.empty:
        return df.drop(columns="_d")

    old = old.rename(columns={"date": "_d"})
    old["_d"] = old["_d"].map(_date_str)
    df = df.merge(old[["stock_id", "_d", "old_close", "old_volume"]], on=["stock_id", "_d"], how="left")
    has_old = df["old_volume"].notna()

    if protect_close:
        basis = has_old & ((df["close"] - df["old_close"]).abs() > CLOSE_TOLERANCE)
        if basis.any():
            ids = df.loc[basis, "stock_id"].tolist()
            logger.info(
                f"收盤價與既有值不同（價格基準改變，可能是除權息/減資），不覆蓋 {len(ids)} 檔: "
                f"{', '.join(ids[:15])}{' ...' if len(ids) > 15 else ''}"
            )
            df = df[~basis]
            has_old = df["old_volume"].notna()

    new_vol = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
    old_vol = pd.to_numeric(df["old_volume"], errors="coerce").fillna(0)
    kept = has_old & (old_vol > new_vol)
    if kept.any():
        logger.info(f"成交量保留較大的既有值 {int(kept.sum())} 檔（重抓的量偏少，多半是少算零股）")
    df["volume"] = new_vol.where(~kept, old_vol).astype("int64")
    return df.drop(columns=["_d", "old_close", "old_volume"])


def changed_rows(db_path: str, merged_df: pd.DataFrame, table: str = "daily_price") -> pd.DataFrame:
    """只留下和資料庫既有值不同的列（開高低收或成交量有變）；沒有既有值的列不算"""
    if merged_df.empty:
        return merged_df
    df = merged_df.copy()
    df["_d"] = df["date"].map(_date_str)
    old = load_existing(db_path, sorted(df["_d"].unique()), table).rename(columns={"date": "_d"})
    if old.empty:
        return df.iloc[0:0].drop(columns="_d")
    old["_d"] = old["_d"].map(_date_str)
    df = df.merge(old, on=["stock_id", "_d"], how="inner")
    diff = (
        ((df["open"] - df["old_open"]).abs() > 1e-6)
        | ((df["high"] - df["old_high"]).abs() > 1e-6)
        | ((df["low"] - df["old_low"]).abs() > 1e-6)
        | ((df["close"] - df["old_close"]).abs() > 1e-6)
        | (df["volume"] != df["old_volume"])
    )
    return df[diff].drop(columns=["_d", "old_open", "old_high", "old_low", "old_close", "old_volume"])
