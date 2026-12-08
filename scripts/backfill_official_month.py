"""
台股近一個月股價回補（一次性）：用證交所/櫃買官方日行情修正 Yahoo 的錯值

背景：Yahoo 隔天的歷史資料成交量平均少約 1%（少算零股），也有偶發錯值
（例：3523 2026-12-01 只記 48 股，官方 6,454 股），當天抓的最高/最低價偶爾錯。
每日校正（PR #8）只處理前一天，這支腳本一次修正近一個月的清單會用到的資料
（從再往前 20 個交易日開始修，讓每天的 20 日均量都是官方量）。

規則（只改資料庫已有、且官方當天有成交的資料）：
- 成交量：改成官方成交股數扣掉鉅額交易（Yahoo 與每日流程都不含鉅額交易）
- 開高低收：官方收盤和資料庫相同（同一價格基準）才改成官方值；
  收盤不同代表 Yahoo 已做除權息還原，價格不動，只改量
- 減資換算過的股票，恢復買賣日之前的日期不動（那段是換算後的價位與量）
- 官方沒有成交的日子不動（舊停牌資料依決定保留）

篩選結果：重算受影響日期，只改「因回補而結果不同」的（日期, 股票）。
預設只回報差異（--apply-lists 才寫入）。

用法：
    python scripts/backfill_official_month.py --start 2026-10-01            # 修資料 + 回報 11/03 起的清單差異
    python scripts/backfill_official_month.py --start 2026-10-01 --apply-lists
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from loguru import logger

from fix_capital_reductions import apply_changes, compute_subset, filter_dates
from tasks.daily_task import DailyTask
from utils.capital_reduction import latest_resume_dates

_UA = {"User-Agent": "Mozilla/5.0"}
TOL = 0.0051


def _num(s):
    s = str(s).replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _get_json(url: str, cache: str | None) -> dict:
    if cache and os.path.exists(cache):
        return json.load(open(cache, encoding="utf-8"))
    last = None
    for attempt in range(4):
        try:
            r = requests.get(url, headers=_UA, timeout=60)
            r.raise_for_status()
            j = r.json()
            if cache:
                json.dump(j, open(cache, "w", encoding="utf-8"), ensure_ascii=False)
            time.sleep(3)
            return j
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"官方行情取得失敗 {url}: {last}")


def official_quotes(d: str, cache_dir: str | None) -> dict:
    """{stock_id: (open, high, low, close, volume)}；當天沒成交的收盤為 None"""
    ymd = d.replace("-", "")
    y, m, dd = d.split("-")
    res = {}
    j = _get_json(
        f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json",
        os.path.join(cache_dir, f"twse_{ymd}.json") if cache_dir else None,
    )
    n_twse = 0
    for t in j.get("tables", []):
        f = t.get("fields") or []
        if "證券代號" in f and "收盤價" in f:
            i = {k: f.index(k) for k in ["證券代號", "成交股數", "開盤價", "最高價", "最低價", "收盤價"]}
            for r in t["data"]:
                res[r[i["證券代號"]].strip()] = (_num(r[i["開盤價"]]), _num(r[i["最高價"]]), _num(r[i["最低價"]]),
                                              _num(r[i["收盤價"]]), _num(r[i["成交股數"]]))
                n_twse += 1
    j = _get_json(
        f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={y}%2F{m}%2F{dd}&response=json",
        os.path.join(cache_dir, f"tpex_{ymd}.json") if cache_dir else None,
    )
    n_tpex = 0
    for t in j.get("tables", []):
        f = t.get("fields") or []
        if "代號" in f and "收盤" in f:
            i = {k: f.index(k) for k in ["代號", "開盤", "最高", "最低", "收盤", "成交股數"]}
            for r in t["data"]:
                res[r[i["代號"]].strip()] = (_num(r[i["開盤"]]), _num(r[i["最高"]]), _num(r[i["最低"]]),
                                            _num(r[i["收盤"]]), _num(r[i["成交股數"]]))
                n_tpex += 1
    if n_twse < 800 or n_tpex < 500:
        raise RuntimeError(f"{d} 官方行情不完整（上市 {n_twse}、上櫃 {n_tpex} 筆）")
    return res


def block_trades(d: str, cache_dir: str | None) -> dict:
    """{stock_id: 鉅額交易成交股數}（上市 + 上櫃）。

    官方日行情的成交股數含鉅額交易（兩方議定的大筆轉讓，例：2705 2026-11-24 一筆 549.6 萬股），
    Yahoo 不含；量大強漲要看的是市場上的成交，所以回補時扣掉鉅額交易，和每日流程的 Yahoo 量同一基準。
    """
    ymd = d.replace("-", "")
    y, m, dd = d.split("-")
    out: dict = {}
    j = _get_json(
        f"https://www.twse.com.tw/rwd/zh/block/BFIAUU?date={ymd}&response=json",
        os.path.join(cache_dir, f"twse_block_{ymd}.json") if cache_dir else None,
    )
    if j.get("stat") not in ("OK", "很抱歉，沒有符合條件的資料!"):
        raise RuntimeError(f"{d} 上市鉅額交易取得失敗：{j.get('stat')}")
    for r in j.get("data", []):
        sid, shares = str(r[0]).strip(), _num(r[4])
        if sid and shares:
            out[sid] = out.get(sid, 0) + int(shares)
    roc = f"{int(y) - 1911}/{m}/{dd}"
    j = _get_json(
        f"https://www.tpex.org.tw/web/stock/block_trade/daily_qutoes/block_day_result.php?l=zh-tw&d={roc}&o=json",
        os.path.join(cache_dir, f"tpex_block_{ymd}.json") if cache_dir else None,
    )
    if "tables" not in j:
        raise RuntimeError(f"{d} 上櫃鉅額交易取得失敗")
    for t in j["tables"]:
        f = t.get("fields") or []
        if "代號" not in f or "成交股數" not in f:
            continue
        ic, iv = f.index("代號"), f.index("成交股數")
        for r in t.get("data", []):
            sid, shares = str(r[ic]).strip(), _num(r[iv])
            if sid and shares:
                out[sid] = out.get(sid, 0) + int(shares)
    return out


def plan_updates(db_path: str, dates: list[str], cache_dir: str | None) -> tuple[list[tuple], Counter]:
    """比對官方行情，回傳要更新的 (open, high, low, close, volume, stock_id, date) 與統計"""
    conn = sqlite3.connect(db_path)
    cutoff = latest_resume_dates(conn)
    updates, st = [], Counter()
    for d in dates:
        off = official_quotes(d, cache_dir)
        blk = block_trades(d, cache_dir)
        rows = conn.execute(
            "SELECT stock_id, open_price, high_price, low_price, close_price, volume FROM daily_price WHERE date = ?",
            (d,),
        ).fetchall()
        for sid, o, h, lo, c, v in rows:
            q = off.get(sid)
            if not q or q[3] is None or not q[4]:
                st["官方無成交或無資料（不動）"] += 1
                continue
            if sid in cutoff and d < cutoff[sid]:
                st["減資前日期（不動）"] += 1
                continue
            oo, oh, ol, oc, ov = q
            nv = int(ov) - blk.get(sid, 0)  # 扣掉鉅額交易
            if sid in blk:
                st["扣除鉅額交易"] += 1
            if nv <= 0:
                st["整天只有鉅額交易（不動）"] += 1
                continue
            if abs(oc - c) <= TOL and None not in (oo, oh, ol):
                new = (oo, oh, ol, oc, nv)
            else:
                st["收盤不同（價格基準不同，只改量）"] += 1
                new = (o, h, lo, c, nv)
            price_changed = any(abs(a - b) > TOL for a, b in zip(new[:3], (o, h, lo)))
            vol_changed = nv != (v or 0)
            if price_changed:
                st["開高低修正"] += 1
            if vol_changed:
                st["成交量修正"] += 1
                if v and nv > v * 1.05:
                    st["成交量差超過5%"] += 1
            if price_changed or vol_changed:
                updates.append((*new, sid, d))
        st["檢查筆數"] += len(rows)
        logger.info(f"{d}：官方 {len(off)} 筆，累計待更新 {len(updates)} 筆")
    conn.close()
    return updates, st


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end")
    ap.add_argument("--cache-dir")
    ap.add_argument("--lists-from", help="從這天起重算清單（預設：回補起始日後第 21 個交易日，讓 20 日均量全用官方量）")
    ap.add_argument("--apply-lists", action="store_true")
    a = ap.parse_args()

    task = DailyTask()
    db_path = task.db.db_path
    conn = sqlite3.connect(db_path)
    end = a.end or conn.execute("SELECT MAX(date) FROM daily_price WHERE stock_id = '2330'").fetchone()[0]
    dates = [d for (d,) in conn.execute(
        "SELECT date FROM daily_price WHERE stock_id = '2330' AND date BETWEEN ? AND ? ORDER BY date", (a.start, end))]
    conn.close()
    logger.info(f"回補期間 {dates[0]} ~ {dates[-1]}，共 {len(dates)} 個交易日")
    if a.cache_dir:
        os.makedirs(a.cache_dir, exist_ok=True)

    updates, st = plan_updates(db_path, dates, a.cache_dir)
    for k, v in st.items():
        logger.info(f"  {k}: {v}")
    if not updates:
        logger.info("沒有需要修正的資料")
        return

    ids = sorted({u[5] for u in updates})
    stock_info = task.db.get_stock_info_dict()
    ids = [s for s in ids if s in stock_info]
    # 量大強漲看前 20 日均量：均量期間沒有全部回補的日子，重算反而會「當天官方量 ÷ 舊的偏少均量」而失真
    lists_from = a.lists_from or (dates[20] if len(dates) > 20 else dates[-1])
    fdates = [d for d in filter_dates(db_path) if d.isoformat() >= lists_from]
    logger.info(f"清單重算期間：{lists_from} 起（之前的清單不動）")
    logger.info(f"修正前：計算 {len(ids)} 檔在 {len(fdates)} 個篩選日的結果")
    before = compute_subset(task, ids, fdates, stock_info)

    conn = sqlite3.connect(db_path)
    conn.executemany(
        "UPDATE daily_price SET open_price = ?, high_price = ?, low_price = ?, close_price = ?, volume = ? "
        "WHERE stock_id = ? AND date = ?",
        updates,
    )
    conn.commit()
    conn.close()
    logger.info(f"✅ 已修正 {len(updates)} 筆股價")

    logger.info("修正後：重新計算")
    after = compute_subset(task, ids, fdates, stock_info)

    from fix_capital_reductions import _sig
    diff = Counter()
    for k in sorted(set(before) | set(after)):
        b = {x[0] for x in _sig(before.get(k, []))}
        c = {x[0] for x in _sig(after.get(k, []))}
        if _sig(before.get(k, [])) != _sig(after.get(k, [])):
            d, sid = k
            for t in c - b:
                diff[f"新增 {t}"] += 1
                logger.info(f"  {d} {sid} 新增 {t}")
            for t in b - c:
                diff[f"移除 {t}"] += 1
                logger.info(f"  {d} {sid} 移除 {t}")
            if b == c:
                diff["強勢/新高標記或漲幅改變"] += 1
    logger.info(f"清單差異：{dict(diff) or '無'}")

    if a.apply_lists:
        apply_changes(task, before, after)
        logger.info("✅ 已更新篩選結果")
    else:
        logger.info("（未寫入篩選結果；加 --apply-lists 才會更新）")


if __name__ == "__main__":
    main()
