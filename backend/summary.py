"""每日結算：把一個營業日的營運數字寫進 daily_summary。

營業日是凌晨 5 點換日（backend/business_day.py），排程在 05:01 結算剛結束的
那個營業夜；當天沒有任何訂單就跳過不存。
原始訂單不會被刪除，儀表板只是改為只顯示「本營業日」的資料。
"""

import json
import logging
from datetime import date

from sqlalchemy import text
from sqlalchemy.engine import Connection

from backend.business_day import TODAY_SQL, business_date_sql
from backend.database import (
    _column_exists,
    delays_ready,
    engine,
    rows_to_dicts,
    substitutions_ready,
)
from backend.revenue import day_revenue
from backend.routers.stats import ANDON_THRESHOLDS

logger = logging.getLogger("uvicorn.error")

# 最多保留幾個營業日的歷史資料
HISTORY_LIMIT = 90

# 訂單所屬的營業日（凌晨 5 點換日）。以前用 placed_at::date，會依連線的
# session 時區變成 UTC 或當地的日期，而且是午夜換日；改版後全系統共用同一個定義
_BD = business_date_sql("placed_at")
_BD_G = business_date_sql("g.placed_at")

# 當日各項數字。Andon 門檻是「每一站」各自的停留時間，
# 只有兩端時間戳都存在才算得出來，所以沒做完的那一站不列入超時統計。
_DAY_NUMBERS_SQL = """
    SELECT
        COUNT(*)::int AS total_orders,
        COALESCE(SUM((SELECT COALESCE(SUM(i.quantity), 0) FROM order_items i
                      WHERE i.group_id = g.id AND i.status <> 'cancelled')), 0)::int
            AS drinks_sold,
        ROUND(
            (AVG(EXTRACT(EPOCH FROM (completed_at - started_at)) / 60)
             FILTER (WHERE started_at IS NOT NULL AND completed_at IS NOT NULL)
            )::numeric, 1)::double precision AS avg_prep_minutes,
        ROUND(
            (MAX(EXTRACT(EPOCH FROM (delivered_at - placed_at)) / 60)
             FILTER (WHERE delivered_at IS NOT NULL)
            )::numeric, 1)::double precision AS max_wait_minutes,
        COUNT(*) FILTER (
            WHERE status <> 'cancelled' AND (
                (started_at IS NOT NULL
                 AND EXTRACT(EPOCH FROM (started_at - {new_start})) / 60 >= :t_new)
                OR (started_at IS NOT NULL AND completed_at IS NOT NULL
                    AND EXTRACT(EPOCH FROM (completed_at - started_at)) / 60
                        >= :t_preparing)
                OR (completed_at IS NOT NULL AND delivered_at IS NOT NULL
                    AND EXTRACT(EPOCH FROM (delivered_at - {completed_start})) / 60
                        >= :t_completed)
            )
        )::int AS overdue_orders,
        COUNT(*) FILTER (WHERE edit_count > 0)::int AS edited_orders,
        COUNT(*) FILTER (
            WHERE payment_status = 'unpaid' AND status <> 'cancelled'
        )::int AS unpaid_orders
    FROM order_groups g
    WHERE {bd} = :business_date
"""


def _stage_start(stage: str, start: str, end: str) -> str:
    """扣掉延後出酒之後，這一站的逾時起點：原本進站的時間，和這一站最後一次
    延後的恢復時間，取比較晚的。延後期間與延後前等的時間都不算（從恢復重新計時）。"""
    return (
        f"GREATEST(g.{start}, (SELECT MAX(COALESCE(d.ended_at, d.resume_at)) "
        f"FROM order_delays d WHERE d.group_id = g.id AND d.stage = '{stage}' "
        f"AND d.delayed_at >= g.{start} AND d.delayed_at <= g.{end}))"
    )


def _day_numbers_sql(with_delays: bool):
    new_start = _stage_start("new", "placed_at", "started_at") if with_delays else "placed_at"
    completed_start = (
        _stage_start("completed", "completed_at", "delivered_at")
        if with_delays else "completed_at"
    )
    return text(
        _DAY_NUMBERS_SQL.replace("{bd}", _BD)
        .replace("{new_start}", new_start)
        .replace("{completed_start}", completed_start)
    )


# 超時訂單數扣掉延後出酒；還沒跑 migration（沒有 order_delays 表）時照舊
_DAY_NUMBERS = _day_numbers_sql(with_delays=False)
_DAY_NUMBERS_WITH_DELAYS = _day_numbers_sql(with_delays=True)

_DAY_TOP_DRINKS = text(
    """
    SELECT d.name, SUM(i.quantity)::int AS qty
    FROM order_items i
    JOIN order_groups g ON g.id = i.group_id
    JOIN drinks d ON d.id = i.drink_id
    WHERE {bd_g} = :business_date AND i.status <> 'cancelled'
    GROUP BY d.name
    ORDER BY qty DESC, d.name
    """.replace("{bd_g}", _BD_G)
)

_UPSERT = text(
    """
    INSERT INTO daily_summary (
        business_date, total_orders, drinks_sold, avg_prep_minutes,
        max_wait_minutes, overdue_orders, edit_rate, unpaid_orders, top_drinks
    ) VALUES (
        :business_date, :total_orders, :drinks_sold, :avg_prep_minutes,
        :max_wait_minutes, :overdue_orders, :edit_rate, :unpaid_orders,
        CAST(:top_drinks AS JSONB)
    )
    ON CONFLICT (business_date) DO UPDATE SET
        total_orders     = EXCLUDED.total_orders,
        drinks_sold      = EXCLUDED.drinks_sold,
        avg_prep_minutes = EXCLUDED.avg_prep_minutes,
        max_wait_minutes = EXCLUDED.max_wait_minutes,
        overdue_orders   = EXCLUDED.overdue_orders,
        edit_rate        = EXCLUDED.edit_rate,
        unpaid_orders    = EXCLUDED.unpaid_orders,
        top_drinks       = EXCLUDED.top_drinks,
        created_at       = NOW()
    """
)


# 當日訂單原始紀錄，供事後自行計算指標。{notes} 是備註欄的寫法，見下方兩種
_SNAPSHOT_ORDERS_SQL = """
    INSERT INTO historical_orders (
        business_date, order_id, table_number, items, notes, item_count, quantity, status,
        placed_at, started_at, completed_at, delivered_at,
        payment_status, payment_completed_at, is_modified, modify_count
    )
    SELECT {bd_g}, g.id, g.table_number,
           COALESCE((SELECT string_agg(d.name || ' x' || i.quantity, ' | '
                                       ORDER BY i.id)
                     FROM order_items i JOIN drinks d ON d.id = i.drink_id
                     WHERE i.group_id = g.id), ''),
           {notes},
           (SELECT COUNT(*) FROM order_items i WHERE i.group_id = g.id),
           (SELECT COALESCE(SUM(i.quantity), 0) FROM order_items i
            WHERE i.group_id = g.id),
           g.status,
           g.placed_at, g.started_at, g.completed_at, g.delivered_at,
           g.payment_status, g.payment_completed_at,
           g.edit_count > 0, g.edit_count
    FROM order_groups g
    WHERE {bd_g} = :business_date
"""

# 各品項的備註組成一串，沒寫備註的品項略過；整張都沒有就是 NULL
_NOTES_PLAIN = """
           (SELECT string_agg(d.name || '：' || i.special_request, ' | ' ORDER BY i.id)
            FROM order_items i JOIN drinks d ON d.id = i.drink_id
            WHERE i.group_id = g.id
              AND i.special_request IS NOT NULL
              AND btrim(i.special_request) <> '')"""

# 同上，再把換酒接在備註後面，例如「Gin Fizz：少冰；換 琴酒→Bombay」；
# 沒寫備註只有換酒的杯子是「Gin Fizz：換 琴酒→Bombay」。
# 名稱用換酒當下存的快照，之後原料改名或刪掉都不影響
_NOTES_WITH_SWAPS = """
           (SELECT string_agg(
                       d.name || '：' || concat_ws('；',
                           CASE WHEN btrim(i.special_request) <> ''
                                THEN i.special_request END,
                           sw.swaps),
                       ' | ' ORDER BY i.id)
            FROM order_items i JOIN drinks d ON d.id = i.drink_id
            LEFT JOIN LATERAL (
                SELECT '換 ' || string_agg(x.from_name || '→' || x.to_name, '、'
                                           ORDER BY x.id) AS swaps
                FROM order_item_substitutions x WHERE x.order_item_id = i.id
            ) sw ON TRUE
            WHERE i.group_id = g.id
              AND ((i.special_request IS NOT NULL AND btrim(i.special_request) <> '')
                   OR sw.swaps IS NOT NULL))"""

_SNAPSHOT_ORDERS = text(_SNAPSHOT_ORDERS_SQL.format(notes=_NOTES_PLAIN, bd_g=_BD_G))
_SNAPSHOT_ORDERS_WITH_SWAPS = text(
    _SNAPSHOT_ORDERS_SQL.format(notes=_NOTES_WITH_SWAPS, bd_g=_BD_G)
)


def _trim_to_limit(conn: Connection) -> int:
    """只保留最新的 HISTORY_LIMIT 個營業日，多的從最舊的開始刪。

    historical_orders 跟著 daily_summary 一起裁，兩邊的日期永遠一致。
    回傳刪掉的營業日數。
    """
    trimmed = conn.execute(
        text(
            """
            DELETE FROM daily_summary
            WHERE business_date NOT IN (
                SELECT business_date FROM daily_summary
                ORDER BY business_date DESC LIMIT :limit
            )
            """
        ),
        {"limit": HISTORY_LIMIT},
    ).rowcount
    conn.execute(
        text(
            "DELETE FROM historical_orders WHERE business_date NOT IN "
            "(SELECT business_date FROM daily_summary)"
        )
    )
    return trimmed


def settle_day(conn: Connection, business_date: date) -> dict | None:
    """結算某一天並寫入歷史資料（未 commit）。當天沒有訂單則回傳 None。"""
    params = {
        "business_date": business_date,
        "t_new": ANDON_THRESHOLDS["new"],
        "t_preparing": ANDON_THRESHOLDS["preparing"],
        "t_completed": ANDON_THRESHOLDS["completed"],
    }
    day_sql = _DAY_NUMBERS_WITH_DELAYS if delays_ready(conn) else _DAY_NUMBERS
    numbers = conn.execute(day_sql, params).fetchone()
    if not numbers.total_orders:
        return None  # 今日沒有實際訂單，不儲存

    top_drinks = rows_to_dicts(
        conn.execute(_DAY_TOP_DRINKS, {"business_date": business_date})
    )
    edit_rate = round(numbers.edited_orders / numbers.total_orders * 100, 1)

    record = {
        "business_date": business_date,
        "total_orders": numbers.total_orders,
        "drinks_sold": numbers.drinks_sold,
        "avg_prep_minutes": numbers.avg_prep_minutes,
        "max_wait_minutes": numbers.max_wait_minutes,
        "overdue_orders": numbers.overdue_orders,
        "edit_rate": edit_rate,
        "unpaid_orders": numbers.unpaid_orders,
    }
    conn.execute(
        _UPSERT,
        {**record, "top_drinks": json.dumps(top_drinks, ensure_ascii=False)},
    )
    # 營業額另外寫：還沒跑 migration、沒有 revenue 欄位的資料庫照常結算其他數字
    record["revenue"] = None
    if _column_exists(conn, "daily_summary", "revenue"):
        record["revenue"] = day_revenue(conn, business_date)["revenue"]
        conn.execute(
            text("UPDATE daily_summary SET revenue = :revenue "
                 "WHERE business_date = :business_date"),
            {"revenue": record["revenue"], "business_date": business_date},
        )

    # 原始訂單紀錄整日重存一次，重跑同一天不會產生重複
    conn.execute(
        text("DELETE FROM historical_orders WHERE business_date = :business_date"),
        {"business_date": business_date},
    )
    # 還沒跑 migration、沒有換酒表的資料庫照舊只寫備註
    snapshot_sql = (
        _SNAPSHOT_ORDERS_WITH_SWAPS if substitutions_ready(conn) else _SNAPSHOT_ORDERS
    )
    snapshot = conn.execute(snapshot_sql, {"business_date": business_date}).rowcount

    # 寫入後再裁切，確保永遠不超過上限
    trimmed = _trim_to_limit(conn)

    record["business_date"] = business_date.isoformat()
    record["top_drinks"] = top_drinks
    record["orders_archived"] = snapshot
    record["trimmed"] = trimmed
    return record


def settle_today() -> dict | None:
    """結算目前這個營業日（後台「立刻結算」用；重複執行會覆蓋同一天）。"""
    with engine.connect() as conn:
        today = conn.execute(text(f"SELECT {TODAY_SQL}")).scalar()
        return _settle_and_log(conn, today)


def settle_previous() -> dict | None:
    """結算剛結束的營業日（排程每天 05:01 呼叫，那時已經換到新的營業日）。"""
    with engine.connect() as conn:
        day = conn.execute(text(f"SELECT {TODAY_SQL} - 1")).scalar()
        return _settle_and_log(conn, day)


def _settle_and_log(conn: Connection, day: date) -> dict | None:
    result = settle_day(conn, day)
    conn.commit()
    if result:
        logger.info(
            "每日結算完成 %s：訂單 %s 筆、售出 %s 杯",
            result["business_date"],
            result["total_orders"],
            result["drinks_sold"],
        )
    else:
        logger.info("營業日 %s 沒有訂單，略過結算", day)
    return result


def backfill_missing() -> list[str]:
    """補結算過去日期，兩種情況都補：

    1. 有訂單但沒有彙總紀錄：服務在 05:01 前後重啟或部署時錯過排程。
    2. 有彙總但沒有原始訂單紀錄：那天是加入 historical_orders 之前結算的。
       原始訂單一直都留在 orders 裡，重跑一次就能補齊。

    只往回補 HISTORY_LIMIT 天，再舊的反正也會被裁掉。
    """
    filled = []
    with engine.connect() as conn:
        missing = conn.execute(
            text(
                """
                SELECT DISTINCT {bd} AS business_date
                FROM order_groups
                WHERE {bd} < {today}
                  AND {bd} > {today} - :limit
                  AND (
                    {bd} NOT IN (SELECT business_date FROM daily_summary)
                    OR {bd} NOT IN (
                        SELECT DISTINCT business_date FROM historical_orders)
                  )
                ORDER BY business_date
                """.replace("{bd}", _BD).replace("{today}", TODAY_SQL)
            ),
            {"limit": HISTORY_LIMIT},
        ).fetchall()
        for row in missing:
            if settle_day(conn, row.business_date):
                filled.append(row.business_date.isoformat())
        conn.commit()
    if filled:
        logger.info("補上遺漏的每日結算：%s", "、".join(filled))
    return filled
