"""後台「刪除營業日」：預覽、檢查能不能刪、實際刪除並留下紀錄。

刪除範圍是一個營業日（凌晨 5 點換日，backend/business_day.py）的全部資料：

    order_groups / order_items / order_events      那天的訂單與事件紀錄
    order_delays                                   那些訂單的延後出酒紀錄
    order_item_substitutions                       那些訂單的換酒紀錄
    stock_movements                                那些訂單的庫存異動紀錄
    historical_orders / daily_summary              那天的結算紀錄
    ingredients.current_stock                      只有選「加回庫存」才會改
    business_day_deletions                         新增一筆刪除紀錄

刪除與加回庫存的實作在 backend/purge.py，和 cleanup_test_orders.py 共用。
"""

from datetime import date

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection

from backend import purge
from backend.business_day import TODAY_SQL
from backend.database import rows_to_dicts, table_exists
from backend.revenue import day_revenue

UNFINISHED = {"new": "新訂單", "preparing": "製作中", "completed": "待送達"}


def preview(conn: Connection, day: date) -> dict:
    """這一天會刪掉什麼、能不能刪。純查詢。"""
    group_where, params = purge.scope_for_day(day)
    counts = conn.execute(
        text(
            f"""
            SELECT COUNT(*)::int AS orders,
                   COALESCE(SUM((SELECT SUM(i.quantity) FROM order_items i
                                 WHERE i.group_id = g.id AND i.status <> 'cancelled')),
                            0)::int AS cups
            FROM order_groups g WHERE {group_where}
            """
        ),
        params,
    ).fetchone()
    unfinished = dict(
        conn.execute(
            text(f"SELECT status, COUNT(*) FROM order_groups WHERE {group_where} "
                 "AND status = ANY(:open) GROUP BY status"),
            {**params, "open": list(UNFINISHED)},
        ).fetchall()
    )
    is_today = conn.execute(
        text(f"SELECT CAST(:day AS date) = {TODAY_SQL}"), {"day": day}
    ).scalar()
    settled = conn.execute(
        text("SELECT COUNT(*) FROM daily_summary WHERE business_date = :day"), {"day": day}
    ).scalar()
    raw_orders = conn.execute(
        text("SELECT COUNT(*) FROM historical_orders WHERE business_date = :day"),
        {"day": day},
    ).scalar()

    blockers = []
    if is_today:
        blockers.append("這是目前正在營業的營業日，不能刪除。")
    if unfinished:
        detail = "、".join(f"{UNFINISHED[s]} {n} 張" for s, n in unfinished.items())
        blockers.append(f"這天還有未完成的訂單（{detail}），請先處理完再刪。")
    if not table_exists(conn, "business_day_deletions"):
        blockers.append("資料庫還沒有刪除紀錄表，請先執行 python init_db.py。")

    links = purge.survey(conn, group_where, params)
    return {
        "business_date": day.isoformat(),
        "orders": counts.orders,
        "cups": counts.cups,
        "revenue": day_revenue(conn, day)["revenue"],
        "settled": bool(settled),
        "raw_orders": raw_orders,
        "restock": [
            {k: r[k] for k in ("name", "unit", "back", "still_exists")}
            for r in links["restock"]
        ],
        "legacy_cups": links["legacy_items"],
        "records": links["counts"],
        "blockers": blockers,
        "deletable": not blockers and bool(counts.orders or settled),
    }


def delete_day(conn: Connection, day: date, *, confirm_date: str, restock: bool) -> dict:
    """刪除一個營業日（不 commit；呼叫端 commit，出錯就 rollback，整個不算）。

    confirm_date 要和 day 完全一樣（使用者手動輸入的日期）。
    """
    if confirm_date.strip() != day.isoformat():
        raise HTTPException(status_code=400, detail="輸入的日期和要刪除的營業日不一致，沒有刪除")
    info = preview(conn, day)
    if info["blockers"]:
        raise HTTPException(status_code=409, detail=" ".join(info["blockers"]))
    if not info["deletable"]:
        raise HTTPException(status_code=404, detail="這一天沒有任何資料可以刪除")

    group_where, params = purge.scope_for_day(day)
    links = purge.survey(conn, group_where, params)
    deleted = purge.restock_and_unlink(conn, group_where, params, links, restock=restock)
    deleted.update(purge.delete_orders(conn, group_where, params, links))
    for table in ("historical_orders", "daily_summary"):
        deleted[table] = conn.execute(
            text(f"DELETE FROM {table} WHERE business_date = :day"), {"day": day}
        ).rowcount
    conn.execute(
        text(
            "INSERT INTO business_day_deletions "
            "(business_date, restocked, orders_deleted, cups_deleted, revenue) "
            "VALUES (:day, :restock, :orders, :cups, :revenue)"
        ),
        {"day": day, "restock": restock, "orders": deleted["order_groups"],
         "cups": info["cups"], "revenue": info["revenue"]},
    )
    return {
        "business_date": day.isoformat(),
        "restocked": restock,
        "restock": info["restock"] if restock else [],
        "ingredient_ids": [r["ingredient_id"] for r in links["restock"]] if restock else [],
        "deleted": deleted,
    }


def list_deletions(conn: Connection) -> list[dict]:
    if not table_exists(conn, "business_day_deletions"):
        return []
    return rows_to_dicts(
        conn.execute(
            text("SELECT id, deleted_at, business_date, restocked, orders_deleted, "
                 "cups_deleted, revenue FROM business_day_deletions ORDER BY id DESC")
        )
    )
