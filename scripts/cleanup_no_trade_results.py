"""
刪除「當天沒有成交卻被列入」的篩選結果（一次性清理，2026-12-18）

台股：12/08 已清過成交量 0 的結果，但減資停牌日的假資料被整筆刪除後（改記 price_no_trade），
      那天的清單沒跟著刪（4806 9/23、1516 10/15 爆量）。這裡刪「記為沒成交、且沒有成交資料」的結果。
美股：成交量 0 不進清單（PR #12）上線前的 VCP／三線開花結果，刪「該股該日成交量 0」的。
      量大強漲不刪（入選需成交量大，量 0 是事後被覆蓋，不是沒成交）。
只刪篩選結果，股價資料不動。

    python scripts/cleanup_no_trade_results.py tw data/zf_trend.db
    python scripts/cleanup_no_trade_results.py us data/zf_trend_us.db
"""
import sqlite3
import sys
from collections import Counter

CFG = {
    "tw": dict(result="filter_result", price="daily_price", no_trade="price_no_trade",
               types=None, max_expected=10),
    "us": dict(result="us_filter_result", price="us_daily_price", no_trade="us_price_no_trade",
               types=("vcp", "sanxian"), max_expected=12000),
}


def find(conn, c) -> list:
    has_nt = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (c["no_trade"],)
    ).fetchone()
    type_cond = f"AND f.filter_type IN ({','.join('?' * len(c['types']))})" if c["types"] else ""
    params = list(c["types"] or [])
    zero = (f"EXISTS (SELECT 1 FROM {c['price']} p WHERE p.stock_id = f.stock_id "
            f"AND p.date = substr(f.filter_date, 1, 10) AND COALESCE(p.volume, 0) <= 0)")
    cond = zero
    if has_nt:
        cond = (f"({zero} OR (EXISTS (SELECT 1 FROM {c['no_trade']} n WHERE n.stock_id = f.stock_id "
                f"AND n.date = substr(f.filter_date, 1, 10)) AND NOT EXISTS (SELECT 1 FROM {c['price']} p "
                f"WHERE p.stock_id = f.stock_id AND p.date = substr(f.filter_date, 1, 10) AND p.volume > 0)))")
    return conn.execute(
        f"SELECT f.id, substr(f.filter_date, 1, 10), f.stock_id, f.filter_type FROM {c['result']} f "
        f"WHERE {cond} {type_cond} ORDER BY 2, 3", params,
    ).fetchall()


def main(market: str, db_path: str) -> None:
    c = CFG[market]
    conn = sqlite3.connect(db_path)
    rows = find(conn, c)
    print(f"[{market}] 當天沒成交卻列入的結果：{len(rows)} 筆，{len({r[2] for r in rows})} 檔")
    print("  依類型:", dict(Counter(r[3] for r in rows)))
    print("  依月份:", dict(sorted(Counter(r[1][:7] for r in rows).items())))
    for _, d, s, t in rows[:5] + rows[-5:]:
        print(f"  {d} {s} {t}")
    if len(rows) > c["max_expected"]:
        sys.exit(f"❌ 筆數 {len(rows)} 超過預期上限 {c['max_expected']}，中止")
    conn.executemany(f"DELETE FROM {c['result']} WHERE id = ?", [(r[0],) for r in rows])
    conn.commit()
    left = find(conn, c)
    conn.close()
    if left:
        sys.exit(f"❌ 刪除後仍有 {len(left)} 筆")
    print(f"✅ 已刪除 {len(rows)} 筆")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
