"""經理儀表板統計 API。"""

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.engine import Connection

from backend.business_day import TODAY_SQL, business_date_sql
from backend.database import delays_ready, get_db, rows_to_dicts
from backend.delays import andon_ref_sql
from backend.revenue import day_revenue

router = APIRouter(prefix="/api/stats", tags=["stats"])

# 三段式 Andon 門檻（分鐘），與前端 common.js 的 ANDON_THRESHOLDS 一致
ANDON_THRESHOLDS = {
    "new": 20,  # 未開始製作
    "preparing": 10,  # 製作中
    "completed": 10,  # 完成後未送達
}

# 本營業日（凌晨 5 點換日，見 backend/business_day.py）
_TODAY = f"{business_date_sql('placed_at')} = {TODAY_SQL}"
_TODAY_G = f"{business_date_sql('g.placed_at')} = {TODAY_SQL}"  # 有 JOIN 時用

# 各狀態套用自己的門檻
_ANDON_LIMIT = """
    CASE status
        WHEN 'new' THEN :new
        WHEN 'preparing' THEN :preparing
        WHEN 'completed' THEN :completed
    END
"""

def _minutes_stuck(db: Connection) -> str:
    """在目前狀態已停留幾分鐘（與吧台頁相同：算「在目前這一站停留多久」），
    扣掉延後出酒：計時起點取這一站最後一次延後的恢復時間
    （見 backend/delays.py）。延後中的單恢復時間在未來，分鐘數是負的，不會超時。"""
    ref = andon_ref_sql("g", delays_ready(db))
    return f"(EXTRACT(EPOCH FROM (NOW() - ({ref}))) / 60)::double precision"


@router.get("")
def get_stats(db: Connection = Depends(get_db)):
    def one(sql: str, params: dict | None = None):
        return db.execute(text(sql), params or {}).scalar()

    today_orders = one(f"SELECT COUNT(*) FROM order_groups WHERE {_TODAY}")
    # 杯數要從品項加總，一張訂單可能有多種飲料
    drinks_sold = one(
        f"""
        SELECT COALESCE(SUM(i.quantity), 0)
        FROM order_items i JOIN order_groups g ON g.id = i.group_id
        WHERE {_TODAY_G} AND i.status != 'cancelled'
        """
    )
    cancelled_today = one(
        f"SELECT COUNT(*) FROM order_groups WHERE {_TODAY} AND status = 'cancelled'"
    )
    # 未付款只看今天，與儀表板「每日結算後歸零」一致
    unpaid = one(
        f"SELECT COUNT(*) FROM order_groups "
        f"WHERE {_TODAY} AND payment_status = 'unpaid' AND status != 'cancelled'"
    )

    # 今日營業額：和每日結算用同一個函式（backend/revenue.py）
    revenue = day_revenue(db)

    # 輸入錯誤率量測：今日被改過的訂單數與總修改次數
    edited_orders = one(f"SELECT COUNT(*) FROM order_groups WHERE {_TODAY} AND edit_count > 0")
    total_edits = one(f"SELECT COALESCE(SUM(edit_count), 0) FROM order_groups WHERE {_TODAY}")
    edit_rate = round(edited_orders / today_orders * 100, 1) if today_orders else 0.0

    # 今日完成訂單的平均製作時間（started_at → completed_at，分鐘）
    avg_prep = one(
        f"""
        SELECT ROUND(
            AVG(EXTRACT(EPOCH FROM (completed_at - started_at)) / 60)::numeric, 1
        )
        FROM order_groups
        WHERE {_TODAY} AND started_at IS NOT NULL AND completed_at IS NOT NULL
        """
    )

    # 今日熱門品項（杯數前 5 名，不含已取消）
    top_drinks = rows_to_dicts(
        db.execute(
            text(
                f"""
                SELECT d.name, SUM(i.quantity) AS qty
                FROM order_items i
                JOIN order_groups g ON g.id = i.group_id
                JOIN drinks d ON d.id = i.drink_id
                WHERE {_TODAY_G} AND i.status != 'cancelled'
                GROUP BY i.drink_id, d.name ORDER BY qty DESC, d.name LIMIT 5
                """
            )
        )
    )

    # 超時訂單：在目前狀態停留超過「該狀態門檻」的進行中訂單（扣掉延後出酒）
    stuck = _minutes_stuck(db)
    overdue = rows_to_dicts(
        db.execute(
            text(
                f"""
                SELECT g.id, g.table_number, g.status,
                       (SELECT COALESCE(SUM(i.quantity), 0) FROM order_items i
                        WHERE i.group_id = g.id) AS quantity,
                       (SELECT string_agg(d.name || ' x' || i.quantity, ' | '
                                          ORDER BY i.id)
                        FROM order_items i JOIN drinks d ON d.id = i.drink_id
                        WHERE i.group_id = g.id) AS drink_name,
                       ROUND(({stuck})::numeric)::double precision
                           AS minutes_stuck,
                       {_ANDON_LIMIT} AS threshold_minutes
                FROM order_groups g
                WHERE g.status IN ('new', 'preparing', 'completed')
                  AND ({stuck}) >= ({_ANDON_LIMIT})
                ORDER BY minutes_stuck DESC
                """
            ),
            ANDON_THRESHOLDS,
        )
    )

    return {
        "today_orders": today_orders,
        "drinks_sold": drinks_sold,
        "cancelled_today": cancelled_today,
        "unpaid": unpaid,
        "revenue": revenue["revenue"],  # 本營業日已付款訂單的營業額（元）
        "unpriced_cups": revenue["unpriced_cups"],  # 沒有定價、沒算進營業額的杯數
        "avg_prep_minutes": float(avg_prep) if avg_prep is not None else None,
        "edited_orders": edited_orders,
        "total_edits": total_edits,
        "edit_rate": edit_rate,  # 今日被修改過的訂單占比（%）
        "top_drinks": top_drinks,
        "overdue": overdue,
        "andon_thresholds": ANDON_THRESHOLDS,
    }
