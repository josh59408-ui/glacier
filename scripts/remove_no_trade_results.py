"""
刪除台股「當天沒有成交卻被列入」的篩選結果（一次性清理）

停牌/整天無成交的日子，Yahoo 會補一筆「沿用前價、成交量 0」的假資料。
停牌過濾上線前寫進 DB 的這類假資料，讓股票在沒成交的日子被列入清單。
這裡只刪 filter_result 中「該股該日 daily_price 成交量為 0」的結果，股價資料不動。
（2026-12-08 以 FinMind 官方資料核對：152 筆全部是官方無成交或整天停牌）
篩選程式已加上同樣的判斷（vcp/sanxian 當天成交量 0 不列入），之後重算也不會再出現。
"""
import sqlite3
import sys
from pathlib import Path

MAX_EXPECTED = 400  # 超過就中止，避免條件寫錯誤刪


def main(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    q = """
        SELECT f.id, f.filter_date, f.stock_id, f.filter_type
        FROM filter_result f
        JOIN daily_price p ON p.stock_id = f.stock_id AND p.date = substr(f.filter_date, 1, 10)
        WHERE COALESCE(p.volume, 0) <= 0
        ORDER BY f.filter_date, f.stock_id
    """
    rows = conn.execute(q).fetchall()
    print(f"當天成交量 0 的篩選結果：{len(rows)} 筆，{len({r[2] for r in rows})} 檔")
    for _, d, s, t in rows[-20:]:
        print(f"  {d} {s} {t}")
    if len(rows) > MAX_EXPECTED:
        sys.exit(f"❌ 筆數 {len(rows)} 超過預期上限 {MAX_EXPECTED}，中止")
    conn.executemany("DELETE FROM filter_result WHERE id = ?", [(r[0],) for r in rows])
    conn.commit()
    left = conn.execute(q).fetchall()
    conn.close()
    if left:
        sys.exit(f"❌ 刪除後仍有 {len(left)} 筆")
    print(f"✅ 已刪除 {len(rows)} 筆")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).parent.parent / "data" / "zf_trend.db"))
