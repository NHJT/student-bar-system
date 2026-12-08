"""營業日：全系統唯一的定義。

營業日 = APP_TIMEZONE 當地時間往前推 BUSINESS_DAY_START_HOUR 小時後的日期，
也就是凌晨 5 點才換日。營業是 19:00–22:00，收尾（洗杯、補單）拖過午夜
仍然算同一個營業夜。

服務生頁的清單、後台 KPI、今日營業額、每日結算、補貨用量的「每晚」、
刪除營業日、cleanup_test_orders.py --date 全部用這裡的 SQL，不要再各自寫
placed_at::date——那會依連線的 session 時區而定（連線池 rollback 後會變回
UTC），而且是午夜換日。

時區寫在 SQL 裡（AT TIME ZONE），不依賴連線的 session 時區，
什麼時候、從哪條連線呼叫結果都一樣。APP_TIMEZONE 在 database.py 匯入時
就驗證過是合法時區名稱，可以安全地放進 SQL 字串。
"""

from backend.database import APP_TIMEZONE

BUSINESS_DAY_START_HOUR = 5

_LOCAL = f"AT TIME ZONE '{APP_TIMEZONE}'"


def business_date_sql(column: str = "placed_at") -> str:
    """某個時間欄位（timestamptz）所屬的營業日，SQL 運算式，型別是 date。"""
    return f"(({column} {_LOCAL}) - interval '{BUSINESS_DAY_START_HOUR} hours')::date"


# 現在所在的營業日
TODAY_SQL = business_date_sql("NOW()")
