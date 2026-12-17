"""
停牌/無成交日處理（台股 daily_price／price_no_trade；美股 us_daily_price／us_price_no_trade）

yfinance 在停牌或整天無成交的日子，仍會回傳一筆「沿用某個價格、成交量 0」的資料。
證交所/櫃買官方在這些日子沒有成交資料。為了和官方一致：

- 成交量 0（或缺值）的資料不寫入 daily_price
- 記錄到 price_no_trade(stock_id, date)，讓補漏步驟知道「這天本來就沒成交」，
  不會每天回頭重抓同一天
- 之後若同一天抓到真的有成交的資料（例如 15:05 時還沒更新、17:05 才有），
  會照常寫入，並從 price_no_trade 移除
"""

import sqlite3
from datetime import date, datetime

import pandas as pd
from loguru import logger

TABLE = "price_no_trade"


def _ensure_table(conn: sqlite3.Connection, table: str = TABLE) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {table} ("
        "stock_id TEXT NOT NULL, date TEXT NOT NULL, created_at TEXT, "
        "PRIMARY KEY (stock_id, date))"
    )


def _date_str(d) -> str:
    if isinstance(d, (date, datetime, pd.Timestamp)):
        return pd.Timestamp(d).strftime("%Y-%m-%d")
    return str(d)[:10]


def filter_no_trade_rows(db_path: str, price_df: pd.DataFrame,
                         price_table: str = "daily_price", table: str = TABLE) -> pd.DataFrame:
    """移除成交量 0 的資料並記錄為無成交日；回傳可寫入的資料。"""
    if price_df.empty or "volume" not in price_df.columns:
        return price_df

    vol = pd.to_numeric(price_df["volume"], errors="coerce").fillna(0)
    no_trade = price_df[vol <= 0]
    traded = price_df[vol > 0]

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(db_path)
    try:
        _ensure_table(conn, table)
        if not no_trade.empty:
            rows = [(str(r.stock_id), _date_str(r.date), now) for r in no_trade.itertuples()]
            conn.executemany(f"INSERT OR IGNORE INTO {table} VALUES (?, ?, ?)", rows)
            # 同一天先前寫入的「量 0」假資料一併移除（有量的真資料不動）
            conn.executemany(
                f"DELETE FROM {price_table} WHERE stock_id = ? AND date = ? AND COALESCE(volume, 0) <= 0",
                [(s, d) for s, d, _ in rows],
            )
            sample = ", ".join(s for s, _, _ in rows[:15])
            logger.info(
                f"停牌/無成交 {len(rows)} 檔不寫入（成交量 0）: {sample}{' ...' if len(rows) > 15 else ''}"
            )
        if not traded.empty:
            conn.executemany(
                f"DELETE FROM {table} WHERE stock_id = ? AND date = ?",
                [(str(r.stock_id), _date_str(r.date)) for r in traded.itertuples()],
            )
        conn.commit()
    finally:
        conn.close()

    return traded


def load_no_trade_dates(conn: sqlite3.Connection, table: str = TABLE) -> dict[str, set[str]]:
    """讀取已知無成交日：{stock_id: {date, ...}}"""
    _ensure_table(conn, table)
    result: dict[str, set[str]] = {}
    for sid, d in conn.execute(f"SELECT stock_id, date FROM {table}"):
        result.setdefault(sid, set()).add(d)
    return result


def record_no_trade(conn: sqlite3.Connection, stock_id: str, date_str: str, table: str = TABLE) -> None:
    _ensure_table(conn, table)
    conn.execute(
        f"INSERT OR IGNORE INTO {table} VALUES (?, ?, ?)",
        (stock_id, date_str, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
