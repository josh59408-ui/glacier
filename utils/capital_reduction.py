"""
台股減資換算

減資後股數變少，恢復買賣時股價會直接跳高（例：3714 富采 2026-11-16 減資，
減資前收盤 56.70、恢復買賣參考價 96.15）。若 DB 的歷史價格不換算，
20 日漲幅、均線、52 週高點都會把「減資跳價」當成大漲，產生假的強勢/新高訊號。

做法（與證交所/櫃買的恢復買賣參考價一致，也等同 TradingView 開啟 ADJ 的減資處理）：
- 比例 factor = 恢復買賣參考價 ÷ 減資前最後收盤價
- 恢復買賣日「之前」的開高低收 × factor、成交量 ÷ factor
- 股息不調整（與系統其他資料一致，維持原始價）

已套用的減資記錄在 capital_reduction_applied，同一筆不會重複換算。
資料來源：證交所 TWTAUU（上市）、櫃買 revivt（上櫃）減資恢復買賣公告。
"""

import sqlite3
from datetime import date, datetime, timedelta
from typing import Optional

import requests
from loguru import logger

TABLE = "capital_reduction_applied"
_UA = {"User-Agent": "Mozilla/5.0"}


def _num(s) -> Optional[float]:
    try:
        return float(str(s).replace(",", "").strip())
    except ValueError:
        return None


def _roc_slash(s: str) -> str:
    """'115/11/16' → '2026-11-16'"""
    y, m, d = s.strip().split("/")
    return f"{int(y) + 1911}-{int(m):02d}-{int(d):02d}"


def _roc_compact(s: str) -> str:
    """'1151116' → '2026-11-16'"""
    s = s.strip()
    return f"{int(s[:-4]) + 1911}-{s[-4:-2]}-{s[-2:]}"


def _event(stock_id, resume_date, pre_close, ref_price, name, market, reason) -> Optional[dict]:
    pre, ref = _num(pre_close), _num(ref_price)
    if not pre or not ref or pre <= 0 or ref <= 0:
        return None
    return {
        "stock_id": str(stock_id).strip(),
        "resume_date": resume_date,
        "pre_close": pre,
        "ref_price": ref,
        "factor": ref / pre,
        "name": str(name).strip(),
        "market": market,
        "reason": str(reason).strip(),
    }


def parse_twse(payload: dict) -> list[dict]:
    """證交所 TWTAUU 回傳 → 事件列表"""
    f = payload.get("fields") or []
    if "股票代號" not in f:
        return []
    i = {k: f.index(k) for k in ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價", "減資原因"]}
    out = []
    for r in payload.get("data") or []:
        ev = _event(r[i["股票代號"]], _roc_slash(r[i["恢復買賣日期"]]), r[i["停止買賣前收盤價格"]],
                    r[i["恢復買賣參考價"]], r[i["名稱"]], "twse", r[i["減資原因"]])
        if ev:
            out.append(ev)
    return out


def parse_tpex(payload: dict) -> list[dict]:
    """櫃買 revivt 回傳 → 事件列表"""
    out = []
    for t in payload.get("tables") or []:
        f = t.get("fields") or []
        if "股票代號" not in f:
            continue
        i = {k: f.index(k) for k in ["恢復買賣日期", "股票代號", "名稱", "最後交易日之收盤價格", "減資恢復買賣開始日參考價格", "減資原因"]}
        for r in t.get("data") or []:
            ev = _event(r[i["股票代號"]], _roc_compact(r[i["恢復買賣日期"]]), r[i["最後交易日之收盤價格"]],
                        r[i["減資恢復買賣開始日參考價格"]], r[i["名稱"]], "tpex", r[i["減資原因"]])
            if ev:
                out.append(ev)
    return out


def fetch_reduction_events(start: date, end: date, timeout: int = 30) -> list[dict]:
    """抓上市+上櫃減資恢復買賣公告。任一來源失敗就拋例外（呼叫端決定要不要略過）。"""
    twse = requests.get(
        "https://www.twse.com.tw/rwd/zh/reducation/TWTAUU",
        params={"startDate": start.strftime("%Y%m%d"), "endDate": end.strftime("%Y%m%d"), "response": "json"},
        headers=_UA, timeout=timeout,
    )
    twse.raise_for_status()
    tpex = requests.get(
        "https://www.tpex.org.tw/www/zh-tw/bulletin/revivt",
        params={"startDate": start.strftime("%Y/%m/%d"), "endDate": end.strftime("%Y/%m/%d"), "response": "json"},
        headers=_UA, timeout=timeout,
    )
    tpex.raise_for_status()
    events = parse_twse(twse.json()) + parse_tpex(tpex.json())
    events.sort(key=lambda e: (e["resume_date"], e["stock_id"]))
    return events


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "stock_id TEXT NOT NULL, resume_date TEXT NOT NULL, pre_close REAL, ref_price REAL, "
        "factor REAL, reason TEXT, applied_at TEXT, PRIMARY KEY (stock_id, resume_date))"
    )


def is_applied(conn: sqlite3.Connection, stock_id: str, resume_date: str) -> bool:
    ensure_table(conn)
    return conn.execute(
        f"SELECT 1 FROM {TABLE} WHERE stock_id = ? AND resume_date = ?", (stock_id, resume_date)
    ).fetchone() is not None


def mark_applied(conn: sqlite3.Connection, ev: dict) -> None:
    ensure_table(conn)
    conn.execute(
        f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ev["stock_id"], ev["resume_date"], ev["pre_close"], ev["ref_price"], ev["factor"],
         ev.get("reason", ""), datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )


def apply_reduction(conn: sqlite3.Connection, ev: dict) -> int:
    """把恢復買賣日之前的價格換算成減資後基準；回傳換算筆數。"""
    f = ev["factor"]
    cur = conn.execute(
        "UPDATE daily_price SET open_price = open_price * ?, high_price = high_price * ?, "
        "low_price = low_price * ?, close_price = close_price * ?, "
        "volume = CAST(ROUND(volume / ?) AS INTEGER) "
        "WHERE stock_id = ? AND date < ?",
        (f, f, f, f, f, ev["stock_id"], ev["resume_date"]),
    )
    mark_applied(conn, ev)
    return cur.rowcount


def latest_resume_dates(conn: sqlite3.Connection) -> dict[str, str]:
    """{stock_id: 最近一次已套用減資的恢復買賣日}，給補漏步驟避開減資前日期用。"""
    ensure_table(conn)
    return {s: d for s, d in conn.execute(f"SELECT stock_id, MAX(resume_date) FROM {TABLE} GROUP BY stock_id")}


def apply_new_reductions(db_path: str, target_date: date, lookback_days: int = 60) -> list[dict]:
    """每日流程用：套用近 lookback_days 內、恢復買賣日已到、尚未套用的減資。"""
    events = fetch_reduction_events(target_date - timedelta(days=lookback_days), target_date)
    conn = sqlite3.connect(db_path)
    applied = []
    try:
        ensure_table(conn)
        have = {s for (s,) in conn.execute("SELECT DISTINCT stock_id FROM daily_price")}
        for ev in events:
            if ev["resume_date"] > target_date.isoformat() or ev["stock_id"] not in have:
                continue
            if is_applied(conn, ev["stock_id"], ev["resume_date"]):
                continue
            n = apply_reduction(conn, ev)
            applied.append(ev)
            logger.info(
                f"減資換算 {ev['stock_id']} {ev['name']}：{ev['resume_date']} 恢復買賣，"
                f"{ev['pre_close']} → {ev['ref_price']}（×{ev['factor']:.4f}），換算 {n} 筆歷史股價"
            )
        conn.commit()
    finally:
        conn.close()
    if not applied:
        logger.info(f"減資檢查：近 {lookback_days} 天共 {len(events)} 筆公告，無新減資需換算")
    return applied
