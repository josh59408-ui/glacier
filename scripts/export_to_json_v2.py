"""
匯出篩選結果為分月 JSON 檔（v2 — 精簡欄位 + 按月拆分 + 無 indicator）

輸出結構：
    site/data/index.json          (~1-2MB) 股票主檔 + 月份清單
    site/data/months/2026-03.json (~1MB)   該月篩選結果
    site/data/months/2026-02.json
    ...

欄位精簡對照：
    stock_name → n, market → m, industry → i
    date → d, type → t (vcp/sx)
    is_strong → s, is_new_high → h
    return_20d → r（VCP 與三線皆用；gap_ratio → g 已停用）
    自訂產業標籤 → tg（只有台股，來源 config/tw_industry_tags.csv）

用法：
    python scripts/export_to_json_v2.py
"""
import csv
import json
import math
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

OUTPUT_DIR = BASE_DIR / "site" / "data"
MONTHS_DIR = OUTPUT_DIR / "months"
IND_DIR = OUTPUT_DIR / "indicators"
TW_TAGS_CSV = BASE_DIR / "config" / "tw_industry_tags.csv"


def safe_round(value, digits=2):
    if value is None:
        return None
    try:
        f = float(value)
        if math.isinf(f) or math.isnan(f):
            return None
        return round(f, digits)
    except (ValueError, TypeError):
        return None


def query_indicators(db_path, table):
    """從 DB 查詢 indicator_json"""
    if not os.path.exists(db_path):
        return {}

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Check if indicator_json column exists
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if "indicator_json" not in cols:
        conn.close()
        return {}

    rows = conn.execute(f"""
        SELECT filter_date, filter_type, stock_id, indicator_json
        FROM {table}
        WHERE indicator_json IS NOT NULL AND indicator_json != ''
    """).fetchall()
    conn.close()

    # Group by month -> { "2026-03": { "2026-03-20": { "2330": { "v": {...}, "s": {...} } } } }
    by_month = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
    for row in rows:
        month = row["filter_date"][:7]
        ftype = "v" if row["filter_type"] == "vcp" else "s"
        try:
            by_month[month][row["filter_date"]][row["stock_id"]][ftype] = json.loads(row["indicator_json"])
        except (json.JSONDecodeError, TypeError):
            pass

    return by_month


def query_results(db_path, table, market, sector_col="industry_category"):
    """從 DB 查詢篩選結果"""
    if not os.path.exists(db_path):
        print(f"⚠️ DB 不存在: {db_path}")
        return []

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(f"""
        SELECT filter_date, filter_type, stock_id, stock_name,
               {sector_col}, return_20d, is_strong_list, is_new_high_list,
               today_price, second_high_55d, gap_ratio
        FROM {table}
        ORDER BY filter_date DESC, stock_id
    """).fetchall()
    conn.close()

    results = []
    for row in rows:
        r = {
            "m": market,
            "d": row["filter_date"],
            "id": row["stock_id"],
            "n": row["stock_name"],
            "i": row[sector_col] or "-",
        }

        if row["filter_type"] == "vcp":
            r["t"] = "vcp"
            r["r"] = safe_round(
                row["return_20d"] * 100 if row["return_20d"] is not None else None
            )
            r["s"] = bool(row["is_strong_list"])
            r["h"] = bool(row["is_new_high_list"])
        elif row["filter_type"] == "volume_surge":
            r["t"] = "vol"  # 量大強漲（獨立類型，不比新舊）
            r["r"] = safe_round(
                row["return_20d"] * 100 if row["return_20d"] is not None else None
            )
        else:
            r["t"] = "sx"
            # 三線改顯示 20 日漲幅（原突破差距 gap_ratio 已從前端移除）
            r["r"] = safe_round(
                row["return_20d"] * 100 if row["return_20d"] is not None else None
            )

        results.append(r)

    print(f"✅ {market}: {len(results)} 筆")
    return results


def query_market_returns(db_path, table, col):
    """計算大盤 20 日漲幅（pct_change(20)，與 VCP market_return 一致）

    Returns:
        { "2026-07-14": 1.29, ... }  百分比、四捨五入 2 位
    """
    if not os.path.exists(db_path):
        return {}
    conn = sqlite3.connect(db_path)
    rows = [
        (str(d)[:10], v)
        for d, v in conn.execute(f"SELECT date, {col} FROM {table} ORDER BY date")
        if v is not None
    ]
    conn.close()

    out = {}
    for i in range(20, len(rows)):
        d, v = rows[i]
        prev = rows[i - 20][1]
        if prev:
            out[d] = round((v / prev - 1) * 100, 2)
    return out


def query_secondary_industry(db_path, table, col):
    """讀取第二產業（台股 industry_category2 / 美股 industry），供產業欄顯示兩級

    Returns:
        { stock_id: 第二產業 }  只含有值的股
    """
    if not os.path.exists(db_path):
        return {}
    conn = sqlite3.connect(db_path)
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if col not in cols:
        conn.close()
        return {}
    out = {}
    for sid, v in conn.execute(f"SELECT stock_id, {col} FROM {table}"):
        v = (v or "").strip()
        if v and v not in ("-", "None"):
            out[sid] = v
    conn.close()
    return out


def query_current_labels(db_path, table, col):
    """讀取股票主檔目前的產業別（台股 industry_category / 美股 sector）

    產業欄以「目前」的主檔為準，而不是每筆篩選結果當時存的產業別，
    這樣主檔更新後（每月證交所清單、美股補抓產業），整個網站的標籤一起更新。

    Returns:
        { stock_id: 產業別 }  只含有值的股
    """
    return query_secondary_industry(db_path, table, col)


def query_custom_overrides(db_path, table):
    """讀取自訂欄位（產業別1/2、連結），供 Page 覆蓋顯示用

    Returns:
        { stock_id: {"i1":.., "i2":.., "link":..} }  只含有填值的股
    """
    if not os.path.exists(db_path):
        return {}
    conn = sqlite3.connect(db_path)
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if not {"custom_industry1", "custom_industry2", "custom_link"}.issubset(cols):
        conn.close()
        return {}
    out = {}
    for sid, i1, i2, link in conn.execute(
        f"SELECT stock_id, custom_industry1, custom_industry2, custom_link FROM {table}"
    ):
        i1 = (i1 or "").strip()
        i2 = (i2 or "").strip()
        link = (link or "").strip()
        if i1 or i2 or link:
            out[sid] = {"i1": i1, "i2": i2, "link": link}
    conn.close()
    return out


def load_tw_tags(path=TW_TAGS_CSV):
    """讀取台股自訂產業標籤（使用者試算表「個股產業標籤」的匯入檔）

    只在匯出網站時套用，不寫入資料庫；刪掉檔案就回到原本的產業別。

    Returns:
        { stock_id: [主產業, 標籤2, 標籤3] }  只含有標籤的股
    """
    if not os.path.exists(path):
        return {}
    out = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            tags = [(row.get(c) or "").strip() for c in ("標籤1", "標籤2", "標籤3")]
            tags = list(dict.fromkeys(t for t in tags if t))
            if tags:
                out[row["代號"].strip()] = tags
    return out


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    MONTHS_DIR.mkdir(parents=True, exist_ok=True)

    tw_db = str(BASE_DIR / "data" / "zf_trend.db")
    us_db = str(BASE_DIR / "data" / "zf_trend_us.db")

    tw = query_results(tw_db, "filter_result", "tw", "industry_category")
    us = query_results(us_db, "us_filter_result", "us", "sector")
    all_results = tw + us

    # 取得台股 stock_type（twse/tpex）用於 TradingView 匯出
    tw_stock_types = {}
    if os.path.exists(tw_db):
        tw_conn = sqlite3.connect(tw_db)
        for row in tw_conn.execute("SELECT stock_id, stock_type FROM stock_info"):
            tw_stock_types[row[0]] = row[1]
        tw_conn.close()

    # 產業別以目前主檔為準：台股用證交所單一層級產業別（不顯示第二層），
    # 美股顯示 sector · industry 兩級
    tw_ind1 = query_current_labels(tw_db, "stock_info", "industry_category")
    us_ind1 = query_current_labels(us_db, "us_stock_info", "sector")
    tw_ind2 = {}
    us_ind2 = query_secondary_industry(us_db, "us_stock_info", "industry")

    # === 1. 建立股票主檔 ===
    stocks = {}
    stock_months = defaultdict(set)  # stock_id -> set of months

    for r in all_results:
        sid = r["id"]
        month = r["d"][:7]  # "2026-03-20" -> "2026-03"
        stock_months[sid].add(month)

        if sid not in stocks:
            # 產業欄顯示兩級：產業別1 · 產業別2（皆有值時）
            primary = (tw_ind1 if r["m"] == "tw" else us_ind1).get(sid) or r["i"]
            secondary = (tw_ind2 if r["m"] == "tw" else us_ind2).get(sid, "")
            parts = [p for p in (primary, secondary) if p and p != "-"]
            industry = " · ".join(parts) if parts else "-"
            info = {"n": r["n"], "m": r["m"], "i": industry}
            # 台股加入 exchange（twse/tpex）給 TradingView 用
            if r["m"] == "tw" and sid in tw_stock_types:
                info["e"] = tw_stock_types[sid]
            stocks[sid] = info

    # 加入每檔股票出現的月份列表（讓搜尋知道要載入哪些月份）
    for sid, info in stocks.items():
        info["ms"] = sorted(stock_months[sid], reverse=True)

    # === 套用自訂覆蓋（產業別1/2 覆蓋顯示產業、連結寫入 l）===
    overrides = {}
    overrides.update(query_custom_overrides(tw_db, "stock_info"))
    overrides.update(query_custom_overrides(us_db, "us_stock_info"))
    override_count = 0
    for sid, ov in overrides.items():
        if sid not in stocks:
            continue
        parts = [p for p in (ov["i1"], ov["i2"]) if p]
        if parts:
            stocks[sid]["i"] = " · ".join(parts)
        if ov["link"].startswith(("http://", "https://")):
            stocks[sid]["l"] = ov["link"]
        override_count += 1
    if override_count:
        print(f"✅ 套用自訂覆蓋: {override_count} 檔")

    # === 套用台股自訂產業標籤（優先於上面的產業別；沒有標籤的股票維持原產業別）===
    tw_tags = load_tw_tags()
    no_tag = []
    for sid, info in stocks.items():
        if info["m"] != "tw":
            continue
        if sid in tw_tags:
            info["tg"] = tw_tags[sid]
            info["i"] = " · ".join(tw_tags[sid])
        else:
            no_tag.append(sid)
    print(f"✅ 套用台股產業標籤: {sum('tg' in s for s in stocks.values())} 檔，沒有標籤 {len(no_tag)} 檔 {sorted(no_tag)[:30]}")

    # === 2. 按月份拆分結果 ===
    months_data = defaultdict(list)
    all_months = set()

    for r in all_results:
        month = r["d"][:7]
        all_months.add(month)

        entry = {"d": r["d"], "id": r["id"], "t": r["t"]}

        if r["t"] == "vcp":
            if r.get("s"):
                entry["s"] = True
            if r.get("h"):
                entry["h"] = True
            if r.get("r") is not None:
                entry["r"] = r["r"]
        else:  # sanxian
            if r.get("r") is not None:
                entry["r"] = r["r"]

        months_data[month].append(entry)

    # === 3. 寫入 index.json ===
    sorted_months = sorted(all_months, reverse=True)
    all_dates = sorted({r["d"] for r in all_results})

    # 大盤 20 日漲幅（台股加權指數 / 美股 S&P500），供前端「大盤基準列」使用
    market_returns = {
        "tw": query_market_returns(tw_db, "market_index", "taiex"),
        "us": query_market_returns(us_db, "us_market_index", "sp500"),
    }

    index = {
        "generated_at": date.today().isoformat(),
        "total_records": len(all_results),
        "total_stocks": len(stocks),
        "first_date": all_dates[0] if all_dates else "",
        "last_date": all_dates[-1] if all_dates else "",
        "months": sorted_months,
        "stocks": stocks,
        "mr": market_returns,
    }

    index_path = OUTPUT_DIR / "index.json"
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))

    index_kb = index_path.stat().st_size / 1024
    print(f"✅ index.json: {index_kb:.1f} KB ({len(stocks)} 檔股票, {len(sorted_months)} 個月)")

    # === 4. 寫入各月份 JSON ===
    total_month_kb = 0
    for month in sorted_months:
        data = months_data[month]
        month_path = MONTHS_DIR / f"{month}.json"
        with open(month_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

        kb = month_path.stat().st_size / 1024
        total_month_kb += kb
        dates_in_month = len(set(e["d"] for e in data))
        print(f"   {month}.json: {kb:.1f} KB ({len(data)} 筆, {dates_in_month} 天)")

    # === 5. 寫入指標 JSON（per month） ===
    IND_DIR.mkdir(parents=True, exist_ok=True)
    tw_ind = query_indicators(tw_db, "filter_result")
    us_ind = query_indicators(us_db, "us_filter_result")

    total_ind_kb = 0
    ind_count = 0
    for month in sorted_months:
        merged_ind = {}
        # Deep merge tw + us indicators
        for src in (tw_ind, us_ind):
            if month not in src:
                continue
            for dt, stocks in src[month].items():
                if dt not in merged_ind:
                    merged_ind[dt] = {}
                for sid, types in stocks.items():
                    if sid not in merged_ind[dt]:
                        merged_ind[dt][sid] = {}
                    merged_ind[dt][sid].update(types)

        if not merged_ind:
            continue

        ind_path = IND_DIR / f"{month}.json"
        with open(ind_path, "w", encoding="utf-8") as f:
            json.dump(merged_ind, f, ensure_ascii=False, separators=(",", ":"))

        kb = ind_path.stat().st_size / 1024
        total_ind_kb += kb
        ind_count += 1

    print(f"   指標檔案: {total_ind_kb:.1f} KB ({ind_count} 個月)")

    print(f"\n✅ 匯出完成:")
    print(f"   index.json: {index_kb:.1f} KB")
    print(f"   月份檔案: {total_month_kb:.1f} KB ({len(sorted_months)} 個月)")
    print(f"   指標檔案: {total_ind_kb:.1f} KB ({ind_count} 個月)")
    total = index_kb + total_month_kb + total_ind_kb
    print(f"   總計: {total:.1f} KB")


if __name__ == "__main__":
    main()
