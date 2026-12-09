"""刪除一批訂單：加回庫存（可選）、刪庫存異動紀錄與換酒紀錄、刪訂單本身。

後台「刪除營業日」（backend/day_delete.py）和 cleanup_test_orders.py 共用這一套，
不要另外再寫一份。

一批訂單用 group_where 指定（挑 order_groups 的 SQL 條件）＋ params。
所有函式都不 commit，由呼叫端把加回、刪除、刪歷史紀錄包在同一個 transaction。

加回庫存的量 = 這批訂單在庫存異動紀錄上的淨扣除量（營業扣除 + 取消加回）。
已經取消退過料的杯淨額是 0，不會重複加；換過酒的加回的是換上的那支。
紀錄上線前的舊訂單沒有扣料紀錄，無從加回（survey 會回報杯數）。
"""

from sqlalchemy import text
from sqlalchemy.engine import Connection

from backend.business_day import business_date_sql
from backend.database import _column_exists, table_exists


def scope_for_day(day) -> tuple[str, dict]:
    """某個營業日（凌晨 5 點換日）的訂單。"""
    return f"{business_date_sql('placed_at')} = CAST(:day AS date)", {"day": day}


def _groups_sql(group_where: str) -> str:
    return f"SELECT id FROM order_groups WHERE {group_where}"


def _items_sql(group_where: str) -> str:
    return f"SELECT id FROM order_items WHERE group_id IN ({_groups_sql(group_where)})"


def _movement_cond(group_where: str) -> str:
    """這批訂單的庫存異動紀錄：group_id 或 order_item_id 任一個對上就算。"""
    return (
        f"(group_id IN ({_groups_sql(group_where)}) "
        f"OR order_item_id IN ({_items_sql(group_where)}))"
    )


def _restock_rows_sql(group_where: str) -> str:
    """每個原料要加回多少：淨扣除量（只取淨額為負的）。"""
    return f"""
        SELECT m.ingredient_id,
               MIN(m.ingredient_name) AS name, MIN(m.unit) AS unit,
               -SUM(m.quantity) AS back,
               (SELECT COUNT(*) FROM ingredients i WHERE i.id = m.ingredient_id) > 0
                   AS still_exists
        FROM stock_movements m
        WHERE {_movement_cond(group_where)}
          AND m.kind IN ('sale_deduct', 'cancel_return')
        GROUP BY m.ingredient_id
        HAVING SUM(m.quantity) < 0
        ORDER BY name
    """


def survey(conn: Connection, group_where: str, params: dict) -> dict:
    """盤點：會加回哪些料、會一起刪掉的紀錄筆數、沒有扣料紀錄的舊杯數。純查詢。

    回傳 {"ledger", "subs", "events": 各表存不存在,
          "restock": [{ingredient_id, name, unit, back, still_exists}],
          "counts": {"stock_movements": n, "order_item_substitutions": n},
          "legacy_items": n}
    """
    info = {
        "ledger": table_exists(conn, "stock_movements"),
        "subs": table_exists(conn, "order_item_substitutions"),
        "events": table_exists(conn, "order_events"),
        "delays": table_exists(conn, "order_delays"),
        "restock": [],
        "counts": {},
    }
    if info["ledger"]:
        info["restock"] = [
            dict(r)
            for r in conn.execute(text(_restock_rows_sql(group_where)), params).mappings()
        ]
        info["counts"]["stock_movements"] = conn.execute(
            text(f"SELECT COUNT(*) FROM stock_movements WHERE {_movement_cond(group_where)}"),
            params,
        ).scalar()
    if info["subs"]:
        info["counts"]["order_item_substitutions"] = conn.execute(
            text("SELECT COUNT(*) FROM order_item_substitutions "
                 f"WHERE order_item_id IN ({_items_sql(group_where)})"),
            params,
        ).scalar()
    # 沒有扣料紀錄的舊訂單：已取消的杯本來就退過料，不算
    logged = (
        "AND stock_logged IS NULL"
        if _column_exists(conn, "order_items", "stock_logged")
        else ""
    )
    info["legacy_items"] = conn.execute(
        text(
            f"SELECT COUNT(*) FROM order_items WHERE group_id IN ({_groups_sql(group_where)}) "
            f"AND status <> 'cancelled' {logged}"
        ),
        params,
    ).scalar()
    return info


def link_tables(info: dict) -> list[str]:
    """會跟著訂單一起刪的紀錄表（資料庫有的才算）。"""
    return [t for t in ("stock_movements", "order_item_substitutions") if t in info["counts"]]


def restock_and_unlink(conn: Connection, group_where: str, params: dict, info: dict,
                       *, restock: bool) -> dict:
    """restock=True 時先依紀錄加回庫存；不論選哪個，都刪掉這批訂單的
    庫存異動紀錄與換酒紀錄。回傳各表刪了幾筆。

    必須在刪訂單之前呼叫（條件要靠訂單還在才找得到）。
    """
    deleted = {}
    if info["ledger"]:
        if restock:
            # ROUND 的寫法和 backend/inventory.py 扣料時相同，避免浮點誤差累積
            conn.execute(
                text(
                    f"""
                    UPDATE ingredients i
                    SET current_stock =
                        ROUND((i.current_stock + r.back)::numeric, 3)::double precision
                    FROM ({_restock_rows_sql(group_where)}) r
                    WHERE i.id = r.ingredient_id
                    """
                ),
                params,
            )
        deleted["stock_movements"] = conn.execute(
            text(f"DELETE FROM stock_movements WHERE {_movement_cond(group_where)}"),
            params,
        ).rowcount
    if info["subs"]:
        deleted["order_item_substitutions"] = conn.execute(
            text("DELETE FROM order_item_substitutions "
                 f"WHERE order_item_id IN ({_items_sql(group_where)})"),
            params,
        ).rowcount
    return deleted


def delete_orders(conn: Connection, group_where: str, params: dict, info: dict) -> dict:
    """刪訂單本身：品項、事件紀錄、延後紀錄、訂單。要在 restock_and_unlink 之後呼叫。

    order_items 設了 ON DELETE CASCADE、order_events 沒設外鍵，兩張都明確先刪，
    一來不依賴 cascade，二來 rowcount 才報得出各表刪了幾筆。
    """
    groups = _groups_sql(group_where)
    deleted = {
        "order_items": conn.execute(
            text(f"DELETE FROM order_items WHERE group_id IN ({groups})"), params
        ).rowcount
    }
    if info["events"]:
        deleted["order_events"] = conn.execute(
            text(f"DELETE FROM order_events WHERE group_id IN ({groups})"), params
        ).rowcount
    if info.get("delays"):
        deleted["order_delays"] = conn.execute(
            text(f"DELETE FROM order_delays WHERE group_id IN ({groups})"), params
        ).rowcount
    deleted["order_groups"] = conn.execute(
        text(f"DELETE FROM order_groups WHERE {group_where}"), params
    ).rowcount
    return deleted
