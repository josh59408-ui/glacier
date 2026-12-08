"""
台股減資一次性修正（歷史）

對 --start 以來所有減資股：
1. 用 FinMind 逐檔官方原始股價（與證交所/櫃買一致）取代 DB 中這些股票的全部股價
   （順便清掉 Yahoo 的停牌假資料與小誤差），減資恢復買賣日之前的價格按
   「恢復買賣參考價 ÷ 減資前收盤價」換算、成交量 ÷ 同比例。
2. 沒有成交的日子記入 price_no_trade，補漏步驟不會再回頭抓。
3. 每筆減資記入 capital_reduction_applied，每日流程不會重複換算。
4. 只重算這些股票在每個篩選日的結果（篩選是逐檔獨立計算，其他股票不受影響）。

用法：
    python scripts/fix_capital_reductions.py                     # 抓官方公告
    python scripts/fix_capital_reductions.py --events-json ev.json   # 用預先抓好的公告
需要環境變數 FINMIND_TOKEN。
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from calculators.vcp_filter import calculate_market_return
from data.models import FilterResult
from tasks.daily_task import DailyTask
from utils.capital_reduction import ensure_table, fetch_reduction_events, mark_applied

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"


def finmind_prices(stock_id: str, start: str, end: str, token: str, cache_dir: str | None) -> list[dict]:
    path = os.path.join(cache_dir, f"{stock_id}.json") if cache_dir else None
    if path and os.path.exists(path):
        j = json.load(open(path, encoding="utf-8"))
    else:
        r = requests.get(
            FINMIND_URL,
            params={"dataset": "TaiwanStockPrice", "data_id": stock_id, "start_date": start, "end_date": end},
            headers={"Authorization": f"Bearer {token}"}, timeout=60,
        )
        j = r.json()
        if path and j.get("status") == 200:
            json.dump(j, open(path, "w", encoding="utf-8"))
        time.sleep(1)
    if j.get("status") != 200:
        raise RuntimeError(f"FinMind {stock_id}: {j.get('msg')}")
    # 停牌/無成交日 FinMind 收盤為 0，不寫入
    return [r for r in j["data"] if r["close"] > 0 and r["Trading_Volume"] > 0]


def rebuild_stock(conn, stock_id, events, rows, ref_dates) -> tuple[int, int]:
    """以官方價重建一檔股票；回傳 (舊筆數, 新筆數)"""
    old = conn.execute("SELECT COUNT(*) FROM daily_price WHERE stock_id = ?", (stock_id,)).fetchone()[0]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out = []
    for r in rows:
        f = 1.0
        for ev in events:
            if r["date"] < ev["resume_date"]:
                f *= ev["factor"]
        out.append((stock_id, r["date"], r["open"] * f, r["max"] * f, r["min"] * f, r["close"] * f,
                    int(round(r["Trading_Volume"] / f)), now))
    conn.execute("DELETE FROM daily_price WHERE stock_id = ?", (stock_id,))
    conn.executemany(
        "INSERT INTO daily_price (stock_id, date, open_price, high_price, low_price, close_price, volume, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", out)
    have = {r["date"] for r in rows}
    if have:
        lo, hi = min(have), max(have)
        conn.execute("CREATE TABLE IF NOT EXISTS price_no_trade (stock_id TEXT NOT NULL, date TEXT NOT NULL, "
                     "created_at TEXT, PRIMARY KEY (stock_id, date))")
        conn.executemany("INSERT OR IGNORE INTO price_no_trade VALUES (?, ?, ?)",
                         [(stock_id, d, now) for d in ref_dates if lo <= d <= hi and d not in have])
    for ev in events:
        mark_applied(conn, ev)
    return old, len(out)


def filter_dates(db_path: str) -> list[date]:
    conn = sqlite3.connect(db_path)
    ds = [date.fromisoformat(str(d)[:10]) for (d,) in
          conn.execute("SELECT DISTINCT filter_date FROM filter_result ORDER BY filter_date")]
    conn.close()
    return ds


def compute_subset(task: DailyTask, ids: list[str], dates: list[date], stock_info: dict) -> dict:
    """用目前 DB 股價、目前程式，算 ids 在每個篩選日的結果：{(date, stock_id): [record, ...]}"""
    db = task.db
    out = defaultdict(list)
    for n, d in enumerate(dates, 1):
        start = d - timedelta(days=365)
        price_df = db.get_daily_prices(start, d, stock_ids=ids)
        if price_df.empty:
            continue
        mret = calculate_market_return(db.get_market_index(start, d), d, lookback=20)
        res = {
            "vcp": task._enrich_results(task.vcp_filter.filter(price_df, mret, d), stock_info),
            "sanxian": task._enrich_results(task.sanxian_filter.filter(price_df, d), stock_info),
            "volume_surge": task._enrich_results(task.volume_surge_filter.filter(price_df, d), stock_info),
        }
        for t, rows in res.items():
            for r in rows:
                out[(d, r["stock_id"])].append({
                    "filter_date": d, "filter_type": t, "stock_id": r["stock_id"],
                    "stock_name": r.get("stock_name", ""), "industry_category": r.get("industry_category"),
                    "return_20d": r.get("return_20d"), "is_strong_list": r.get("is_strong"),
                    "is_new_high_list": r.get("is_new_high"), "today_price": r.get("today_price"),
                    "second_high_55d": r.get("second_high_55d"), "gap_ratio": r.get("gap_ratio"),
                    "indicator_json": r.get("indicator_json"),
                })
        if n % 100 == 0 or n == len(dates):
            logger.info(f"  計算 {n}/{len(dates)} {d}")
    return out


def _sig(recs: list[dict]) -> set:
    """比較用：類型、20 日漲幅（取 4 位）、強勢、新高"""
    return {(r["filter_type"], None if r["return_20d"] is None else round(float(r["return_20d"]), 4),
             bool(r["is_strong_list"]), bool(r["is_new_high_list"])) for r in recs}


def apply_changes(task: DailyTask, before: dict, after: dict) -> None:
    """只改「因減資修正而結果不同」的 (日期, 股票)。
    同一套程式下修正前後結果相同的，保留 DB 原本的歷史結果不動，
    避免把舊版程式算的歷史順便改掉（那不是減資造成的差異）。"""
    keys = sorted(k for k in set(before) | set(after) if _sig(before.get(k, [])) != _sig(after.get(k, [])))
    removed = added = 0
    with task.db.get_session() as s:
        for d, sid in keys:
            removed += s.query(FilterResult).filter(
                FilterResult.filter_date == d, FilterResult.stock_id == sid
            ).delete(synchronize_session=False)
            recs = after.get((d, sid), [])
            if recs:
                s.bulk_insert_mappings(FilterResult, recs)
                added += len(recs)
    logger.info(f"篩選結果：{len(keys)} 個（日期, 股票）因減資修正而改變，移除 {removed} 筆、寫入 {added} 筆")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--events-json")
    ap.add_argument("--finmind-cache")
    ap.add_argument("--skip-recompute", action="store_true")
    a = ap.parse_args()

    token = os.environ.get("FINMIND_TOKEN", "")
    if not token and not a.finmind_cache:
        sys.exit("需要 FINMIND_TOKEN")
    today = date.today()
    events = (json.load(open(a.events_json, encoding="utf-8")) if a.events_json
              else fetch_reduction_events(date.fromisoformat(a.start), today))
    events = [e for e in events if e["resume_date"] <= today.isoformat()]

    task = DailyTask()
    conn = sqlite3.connect(task.db.db_path)
    ensure_table(conn)
    in_db = {s for (s,) in conn.execute("SELECT DISTINCT stock_id FROM daily_price")}
    by_stock = defaultdict(list)
    for e in events:
        if e["stock_id"] in in_db:
            by_stock[e["stock_id"]].append(e)
    lo, hi = conn.execute("SELECT MIN(date), MAX(date) FROM daily_price").fetchone()
    ref_dates = [d for (d,) in conn.execute("SELECT date FROM daily_price WHERE stock_id = '2330' ORDER BY date")]
    logger.info(f"減資公告 {len(events)} 筆，其中 {sum(map(len, by_stock.values()))} 筆/{len(by_stock)} 檔在 DB；股價期間 {lo} ~ {hi}")

    stock_info = task.db.get_stock_info_dict()
    ids = sorted(s for s in by_stock if s in stock_info)
    if len(ids) != len(by_stock):
        logger.warning(f"不在目前股票清單（已下市等），只修股價、不重算篩選: {sorted(set(by_stock) - set(ids))}")
    dates = filter_dates(task.db.db_path)
    before = {}
    if not a.skip_recompute:
        logger.info(f"修正前：計算 {len(ids)} 檔在 {len(dates)} 個篩選日的結果")
        before = compute_subset(task, ids, dates, stock_info)

    done = []
    for sid in sorted(by_stock):
        evs = sorted(by_stock[sid], key=lambda e: e["resume_date"])
        try:
            rows = finmind_prices(sid, lo, hi, token, a.finmind_cache)
        except Exception as ex:
            logger.error(f"{sid} 取得官方股價失敗，這檔不修正: {ex}")
            continue
        if not rows:
            logger.error(f"{sid} 官方股價為空，這檔不修正")
            continue
        old, new = rebuild_stock(conn, sid, evs, rows, ref_dates)
        conn.commit()
        done.append(sid)
        logger.info(f"{sid} {evs[0]['name']}：{len(evs)} 次減資 "
                    f"{[(e['resume_date'], round(e['factor'], 4)) for e in evs]}，股價 {old} → {new} 筆")
    conn.close()
    logger.info(f"股價修正完成 {len(done)}/{len(by_stock)} 檔")
    if len(done) != len(by_stock):
        sys.exit("❌ 有股票修正失敗，中止（不重算）")

    if not a.skip_recompute:
        logger.info("修正後：重新計算")
        after = compute_subset(task, ids, dates, stock_info)
        apply_changes(task, before, after)
    logger.info("✅ 減資修正完成")


if __name__ == "__main__":
    main()
