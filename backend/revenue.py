"""營業額：後台「今日營業額」和每日結算共用同一條查詢，兩邊的數字一定一致。

定義：
- 只算該營業日（凌晨 5 點換日，backend/business_day.py）的訂單
- 只算已付款（payment_status = 'paid'）的訂單；整張取消的不算，單杯取消的那杯也不算
- 金額 = 每杯下單當下的售價快照（order_items.unit_price）× 杯數。
  修改訂單時品項會整組換成新內容、重抓當下售價，所以補收或找零之後的金額
  就是這裡算出來的數字
- 沒有定價的杯（unit_price 是 NULL）無法計入，另外回報杯數，畫面上要講出來
"""

from datetime import date

from sqlalchemy import text
from sqlalchemy.engine import Connection

from backend.business_day import TODAY_SQL, business_date_sql

_REVENUE_SQL = """
    SELECT COALESCE(SUM(i.unit_price * i.quantity)
                    FILTER (WHERE i.unit_price IS NOT NULL), 0)::int AS revenue,
           COALESCE(SUM(i.quantity) FILTER (WHERE i.unit_price IS NULL), 0)::int
               AS unpriced_cups
    FROM order_items i
    JOIN order_groups g ON g.id = i.group_id
    WHERE {bd} = {target}
      AND g.payment_status = 'paid'
      AND g.status <> 'cancelled'
      AND i.status <> 'cancelled'
""".replace("{bd}", business_date_sql("g.placed_at"))


def day_revenue(conn: Connection, business_date: date | None = None) -> dict:
    """某個營業日的營業額；不給日期就是目前這個營業日。

    回傳 {"revenue": 元（整數）, "unpriced_cups": 沒有定價、沒算進去的杯數}。
    """
    if business_date is None:
        sql, params = _REVENUE_SQL.replace("{target}", TODAY_SQL), {}
    else:
        sql, params = _REVENUE_SQL.replace("{target}", ":d"), {"d": business_date}
    row = conn.execute(text(sql), params).fetchone()
    return {"revenue": row.revenue, "unpriced_cups": row.unpriced_cups}
