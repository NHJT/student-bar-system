"""歷史數據 API：讀取每日結算紀錄、下載原始訂單、手動觸發結算。"""

import csv
import io
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import text
from sqlalchemy.engine import Connection

from backend import day_delete, inventory, summary
from backend.database import (
    DISPLAY_TZ,
    _column_exists,
    get_db,
    row_to_dict,
    rows_to_dicts,
)
from backend.models import DayDeleteIn
from backend.ws import manager

router = APIRouter(prefix="/api/history", tags=["history"])

# raw_orders：該日留存的原始訂單筆數。舊版結算的日子沒有原始紀錄，
# 前端據此決定要不要顯示「下載 CSV」，避免點了得到壞掉的檔案。
# revenue：營業額，這個欄位出現之前結算的日子是 null；還沒跑 migration 時整欄都是 null
_SELECT = """
    SELECT d.business_date, d.total_orders, d.drinks_sold, d.avg_prep_minutes,
           d.max_wait_minutes, d.overdue_orders, d.edit_rate, d.unpaid_orders,
           d.top_drinks, d.created_at, {revenue} AS revenue,
           (SELECT COUNT(*) FROM historical_orders h
            WHERE h.business_date = d.business_date)::int AS raw_orders
    FROM daily_summary d
"""


def _select(db: Connection) -> str:
    has = _column_exists(db, "daily_summary", "revenue")
    return _SELECT.replace("{revenue}", "d.revenue" if has else "NULL::int")


@router.get("")
def list_history(db: Connection = Depends(get_db)):
    """所有歷史營業日，新的在前。最多 90 筆，一次回傳供前端展開明細。"""
    return {
        "limit": summary.HISTORY_LIMIT,
        "days": rows_to_dicts(
            db.execute(text(_select(db) + " ORDER BY d.business_date DESC"))
        ),
    }


@router.get("/deletions")
def list_deletions(db: Connection = Depends(get_db)):
    """刪除營業日的紀錄，新的在前。要排在 /{business_date} 前面，才不會被當成日期。"""
    return day_delete.list_deletions(db)


def _parse_day(business_date: str) -> date:
    try:
        return date.fromisoformat(business_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式應為 YYYY-MM-DD")


@router.get("/{business_date}/delete-preview")
def delete_preview(business_date: str, db: Connection = Depends(get_db)):
    """刪除前的確認內容：訂單數、杯數、營業額、會加回的原料，以及不能刪的原因。唯讀。"""
    return day_delete.preview(db, _parse_day(business_date))


@router.post("/{business_date}/delete")
async def delete_business_day(
    business_date: str, payload: DayDeleteIn, db: Connection = Depends(get_db)
):
    """刪除一個營業日的全部資料，全部在同一個 transaction，任何一步失敗就整個不算。"""
    day = _parse_day(business_date)
    try:
        result = day_delete.delete_day(
            db, day, confirm_date=payload.confirm_date, restock=payload.restock
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    await manager.broadcast({"event": "day_deleted", "business_date": day.isoformat()})
    if result["ingredient_ids"]:
        await inventory.broadcast_stock_events(db, manager, result["ingredient_ids"])
    return result


@router.get("/{business_date}/orders")
def list_history_orders(business_date: str, db: Connection = Depends(get_db)):
    """該營業日的逐筆歷史訂單。唯讀，只有 SELECT，不寫入任何東西。

    資料來源是 historical_orders，欄位與 CSV 下載完全相同。
    notes 是結算當下組出來的備註；這個欄位出現之前結算的日子會是 null。
    """
    try:
        day = date.fromisoformat(business_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式應為 YYYY-MM-DD")
    return rows_to_dicts(
        db.execute(
            text(
                f"SELECT {', '.join(col for _, col in _CSV_COLUMNS)} "
                "FROM historical_orders WHERE business_date = :d ORDER BY order_id"
            ),
            {"d": day},
        )
    )


@router.get("/{business_date}")
def get_history(business_date: str, db: Connection = Depends(get_db)):
    row = db.execute(
        text(_select(db) + " WHERE d.business_date = :d"), {"d": business_date}
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="這一天沒有歷史紀錄")
    return row_to_dict(row)


# CSV 欄位：(標題, 資料庫欄位)
_CSV_COLUMNS = [
    ("business_date", "business_date"),
    ("order_id", "order_id"),
    ("table_number", "table_number"),
    ("items", "items"),
    ("notes", "notes"),
    ("item_count", "item_count"),
    ("quantity", "quantity"),
    ("status", "status"),
    ("placed_at", "placed_at"),
    ("started_at", "started_at"),
    ("completed_at", "completed_at"),
    ("delivered_at", "delivered_at"),
    ("payment_status", "payment_status"),
    ("payment_completed_at", "payment_completed_at"),
    ("is_modified", "is_modified"),
    ("modify_count", "modify_count"),
]

#: CSV 最後再補一欄，從 table_number 推導出來的送達方式。
#: 沒有對應的資料表欄位，也不需要 migration——桌號本來就存在歷史紀錄裡，
#: 舊資料一樣算得出來。前端的判斷在 common.js 的 isBarReachable()。
_DELIVERED_BY_COLUMN = "delivered_by"


def _delivered_by(table_number: str) -> str:
    """誰把酒送到客人手上：依桌號類別推導。

    吧台（含舊訂單只存「吧台」的）與外帶由調酒師直接遞給客人；
    站位兩邊都可能送，分不出來就說分不出來，不要猜。
    """
    seat = str(table_number or "")
    if seat.startswith("吧台") or seat == "外帶":
        return "吧台"
    if seat == "站位":
        return "未區分"
    return "服務生"


def _csv_value(value):
    """時間輸出成 Excel 認得的當地時間字串；其餘原樣輸出。"""
    if isinstance(value, datetime):
        return value.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
    if value is None:
        return ""
    return value


@router.get("/{business_date}/orders.csv")
def download_orders_csv(business_date: str, db: Connection = Depends(get_db)):
    """下載該營業日的原始訂單紀錄（CSV）。

    時間欄位一律輸出 APP_TIMEZONE 當地時間的 "YYYY-MM-DD HH:MM:SS"，
    Excel 與 pandas 都能直接當成時間解析。
    """
    try:
        day = date.fromisoformat(business_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式應為 YYYY-MM-DD")

    rows = db.execute(
        text(
            f"SELECT {', '.join(col for _, col in _CSV_COLUMNS)} "
            "FROM historical_orders WHERE business_date = :d ORDER BY order_id"
        ),
        {"d": day},
    ).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail="這一天沒有原始訂單紀錄")

    table_index = [col for _, col in _CSV_COLUMNS].index("table_number")
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([title for title, _ in _CSV_COLUMNS] + [_DELIVERED_BY_COLUMN])
    for row in rows:
        writer.writerow(
            [_csv_value(v) for v in row] + [_delivered_by(row[table_index])]
        )

    # 加上 BOM，Excel 開啟時才不會把中文品名顯示成亂碼
    body = "﻿" + buffer.getvalue()
    return Response(
        content=body.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="orders-{day.isoformat()}.csv"'
        },
    )


@router.post("/settle")
async def settle_now():
    """手動結算目前這個營業日（排程每天 05:01 會自動結算前一個營業夜）。

    同一天重複執行會覆蓋既有紀錄，不會產生重複資料。
    """
    result = summary.settle_today()
    if result is None:
        return {"settled": False, "reason": "今日沒有訂單，未儲存"}
    await manager.broadcast(
        {"event": "day_settled", "business_date": result["business_date"]}
    )
    return {"settled": True, "summary": result}
