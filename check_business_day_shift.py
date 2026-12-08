#!/usr/bin/env python
"""唯讀檢查：營業日改成「凌晨 5 點換日」之後，哪些訂單會被分到不同的營業日。

只做 SELECT，整段在 READ ONLY 交易裡執行，不會寫入任何東西。

    python check_business_day_shift.py

連線一律從環境變數 DATABASE_URL 讀，不會印出連線字串。

比較的對象：
  舊：每日結算原本用的 placed_at::date。依連線的 session 時區而定（README
      「已知限制」），大多數時候是 UTC 日期，偶爾是台北日期，兩種都列。
      已經結算過的訂單，另外用 historical_orders 實際存下的 business_date 比。
  新：台北時間減 5 小時的日期（backend/business_day.py）。
"""

import os
import sys

from sqlalchemy import text

WATCH_DATES = ["2026-10-16", "2026-10-30", "2026-11-06", "2026-11-13"]


def main() -> int:
    if not os.getenv("DATABASE_URL"):
        print("✗ 缺少環境變數 DATABASE_URL", file=sys.stderr)
        return 1

    from backend.business_day import TODAY_SQL, business_date_sql
    from backend.database import APP_TIMEZONE, engine

    new = business_date_sql("placed_at")
    utc = "(placed_at AT TIME ZONE 'UTC')::date"
    local = f"(placed_at AT TIME ZONE '{APP_TIMEZONE}')::date"

    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))

        total = conn.execute(text("SELECT COUNT(*) FROM order_groups")).scalar()
        print(f"訂單總數：{total}")

        # 1. 已結算的：historical_orders 存的日期 vs 新定義
        archived = conn.execute(
            text(
                f"""
                SELECT business_date AS old, {new} AS new, COUNT(*) AS n,
                       MIN(order_id) AS first_id, MAX(order_id) AS last_id
                FROM historical_orders
                WHERE business_date <> {new}
                GROUP BY 1, 2 ORDER BY 1, 2
                """
            )
        ).fetchall()

        # 2. 所有訂單：舊的兩種可能分桶 vs 新定義
        shifted = conn.execute(
            text(
                f"""
                SELECT {utc} AS old_utc, {local} AS old_local, {new} AS new,
                       COUNT(*) AS n, MIN(id) AS first_id, MAX(id) AS last_id
                FROM order_groups
                WHERE {utc} <> {new} OR {local} <> {new}
                GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
                """
            )
        ).fetchall()

        # 3. 改了之後，啟動時的補結算（summary.backfill_missing）會碰哪些日子：
        #    沒有結算紀錄的會新建；有結算紀錄、但沒有原始訂單紀錄的會被重算
        new_days = conn.execute(
            text(
                f"""
                SELECT DISTINCT {new} AS day,
                       {new} IN (SELECT business_date FROM daily_summary) AS resettle
                FROM order_groups
                WHERE {new} < {TODAY_SQL}
                  AND {new} > {TODAY_SQL} - 90
                  AND ({new} NOT IN (SELECT business_date FROM daily_summary)
                       OR {new} NOT IN (SELECT DISTINCT business_date
                                        FROM historical_orders))
                ORDER BY 1
                """
            )
        ).fetchall()
        conn.rollback()

    print("\n[1] 已結算的訂單，存的營業日和新定義不同：")
    if archived:
        for r in archived:
            print(f"    {r.old} → {r.new}：{r.n} 筆（訂單 #{r.first_id}～#{r.last_id}）")
    else:
        print("    沒有")

    print("\n[2] 全部訂單中，營業日會改變的（舊=UTC 日期／台北日期 → 新）：")
    if shifted:
        for r in shifted:
            print(f"    UTC {r.old_utc}／台北 {r.old_local} → {r.new}："
                  f"{r.n} 筆（訂單 #{r.first_id}～#{r.last_id}）")
    else:
        print("    沒有")

    print("\n[3] 改完後，啟動時的補結算會處理的日子：")
    if new_days:
        for r in new_days:
            what = "⚠ 已有結算紀錄、會被重算" if r.resettle else "新建結算紀錄"
            print(f"    {r.day}：{what}")
    else:
        print("    沒有")

    touched = {str(d) for r in archived for d in (r.old, r.new)}
    touched |= {str(d) for r in shifted for d in (r.old_utc, r.old_local, r.new)}
    # 只有「會被重算」才算影響；新建的是原本就該補、還沒結算過的日子
    touched |= {str(r.day) for r in new_days if r.resettle}
    hit = [d for d in WATCH_DATES if d in touched]
    print()
    if hit:
        print(f"⚠ 受影響的關鍵日期：{'、'.join(hit)}。請先不要部署，把上面的輸出告訴我。")
        return 2
    print(f"✓ {'、'.join(WATCH_DATES)} 四天都不受影響。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
