"""庫存補貨計算：安全庫存、補貨點、經濟訂購量（EOQ）。

分兩層：
- compute()：純計算，給一串每晚用量和參數就算出結果，不碰資料庫（有獨立測試）
- nightly_usage()：從庫存異動紀錄撈出每個原料每個營業夜的淨用量

用量的資料來源是 stock_movements：USAGE_KINDS 裡各類型的數量加總後取負號
（營業扣除是負數、取消加回是正數，相加就是淨用量）。之後開始記「非營業使用」
（non_sale_use，同樣記成負數）時，只要把它加進 USAGE_KINDS 就會一起算進去。

數量單位一律是原料自己的單位（酒類是 ml），最後才用「每瓶容量」換算成瓶。
"""

import math
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Connection

# 注意：這個檔案頂層不 import backend.database／business_day。
# compute() 是純計算，測試要能在沒有資料庫的環境直接 import；
# 用到資料庫的函式才在裡面載入營業日的 SQL。

# 算進「用量」的庫存異動類型。非營業使用開始記錄後加上 "non_sale_use"
USAGE_KINDS = ("sale_deduct", "cancel_return")

# 少於這麼多個營業夜就不算，顯示「資料不足」
MIN_NIGHTS = 8

DEFAULT_WINDOW = 12            # 預設看最近幾個營業夜
DEFAULT_NIGHTS_PER_YEAR = 30   # 預設一年營業幾晚
DEFAULT_HOLDING_RATE = 20.0    # 年持有成本率（%）
DEFAULT_LEAD_TIME = 1          # 前置時間（營業夜）
DEFAULT_SERVICE_LEVEL = 95     # 服務水準（%）

# 服務水準 → z 值（常態分配單尾）
Z_BY_SERVICE_LEVEL = {90: 1.28, 95: 1.65, 99: 2.33}

STATUS_OK = "正常"
STATUS_NO_DATA = "資料不足"
STATUS_NO_PARAMS = "缺少參數"


@dataclass
class Params:
    """一個原料的補貨參數。None 代表沒填，用預設值或視為缺少。"""

    bottle_ml: float | None = None       # 每瓶容量
    bottle_price: float | None = None    # 每瓶單價（元）
    order_cost: float | None = None      # 每次訂購成本（元）
    holding_rate: float | None = None    # 年持有成本率（%），預設 20
    lead_time: float | None = None       # 前置時間（營業夜），預設 1
    service_level: int | None = None     # 90／95／99，預設 95


def mean_and_std(values: list[float]) -> tuple[float, float]:
    """平均與樣本標準差（n−1）。只有一個值時標準差為 0。"""
    n = len(values)
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    return mean, math.sqrt(var)


def compute(nightly: list[float], current_stock: float, params: Params,
            nights_per_year: float = DEFAULT_NIGHTS_PER_YEAR) -> dict:
    """依每晚用量算補貨建議。

    nightly 是已經取好的最近 N 個營業夜用量（沒用到的那晚要放 0）。
    回傳的數量單位都是原料自己的單位；bottles 開頭的是換算成瓶。
    """
    result = {
        "nights": len(nightly),
        "status": STATUS_OK,
        "avg_per_night": None, "std_per_night": None,
        "safety_stock": None, "reorder_point": None,
        "should_reorder": None,
        "annual_demand": None, "eoq_bottles": None, "suggested_bottles": None,
        "missing": [],
    }
    if len(nightly) < MIN_NIGHTS:
        result["status"] = STATUS_NO_DATA
        return result

    z = Z_BY_SERVICE_LEVEL[params.service_level or DEFAULT_SERVICE_LEVEL]
    lead = params.lead_time if params.lead_time is not None else DEFAULT_LEAD_TIME
    d, sigma = mean_and_std(nightly)
    ss = z * sigma * math.sqrt(lead)
    rop = d * lead + ss
    result.update(
        avg_per_night=d, std_per_night=sigma,
        safety_stock=ss, reorder_point=rop,
        should_reorder=current_stock <= rop,
        annual_demand=d * nights_per_year,
    )

    # EOQ 要三個參數都有，而且容量、單價要大於 0 才能除
    missing = [label for label, value in (
        ("每瓶容量", params.bottle_ml), ("每瓶單價", params.bottle_price),
        ("每次訂購成本", params.order_cost),
    ) if not value]
    rate = params.holding_rate if params.holding_rate is not None else DEFAULT_HOLDING_RATE
    if not missing and not rate:
        missing.append("年持有成本率")
    if missing:
        result["status"] = STATUS_NO_PARAMS
        result["missing"] = missing
        return result

    demand_bottles = result["annual_demand"] / params.bottle_ml
    holding = params.bottle_price * rate / 100  # 每瓶每年持有成本 H
    eoq = math.sqrt(2 * demand_bottles * params.order_cost / holding)
    # 先四捨五入到小數第 6 位再無條件進位，避免 3.0000000001 被進位成 4
    result["eoq_bottles"] = eoq
    result["suggested_bottles"] = max(1, math.ceil(round(eoq, 6)))
    return result


# ---------------------------------------------------------------------------
# 從資料庫撈每晚用量
# ---------------------------------------------------------------------------
def _sql():
    """(異動所屬營業夜的運算式, 目前營業夜的運算式)。營業夜以異動發生時間分。"""
    from backend.business_day import TODAY_SQL, business_date_sql

    return business_date_sql("m.created_at"), TODAY_SQL


def logged_nights(conn: Connection, window: int) -> list:
    """最近 window 個「有庫存異動紀錄的營業夜」，不含還在進行中的這一晚，新到舊。

    營業夜以庫存異動發生的時間分（凌晨 5 點換日）。系統沒營業的日子沒有任何紀錄，
    不會被當成用量 0 的一晚。
    """
    bd, today = _sql()
    return conn.execute(
        text(
            f"""
            SELECT DISTINCT {bd} AS night
            FROM stock_movements m
            WHERE m.kind = ANY(:kinds) AND {bd} < {today}
            ORDER BY night DESC
            LIMIT :window
            """
        ),
        {"kinds": list(USAGE_KINDS), "window": window},
    ).scalars().all()


def nightly_usage(conn: Connection, window: int) -> dict[int, list[float]]:
    """{原料 id: 每晚淨用量（舊到新）}。

    每個原料只從它「第一次出現用量紀錄的那晚」開始算，之後沒用到的晚上記 0。
    這樣後來才加進來的牌子，不會被前面還沒進貨的晚上拉低平均。
    「已累積幾晚」就是這串的長度。
    """
    nights = logged_nights(conn, window)
    if not nights:
        return {}
    bd, _ = _sql()
    rows = conn.execute(
        text(
            f"""
            SELECT m.ingredient_id, {bd} AS night, -SUM(m.quantity) AS used
            FROM stock_movements m
            WHERE m.kind = ANY(:kinds) AND {bd} = ANY(:nights)
            GROUP BY m.ingredient_id, night
            """
        ),
        {"kinds": list(USAGE_KINDS), "nights": list(nights)},
    ).fetchall()
    first_seen = dict(
        conn.execute(
            text(
                f"""
                SELECT m.ingredient_id, MIN({bd})
                FROM stock_movements m WHERE m.kind = ANY(:kinds)
                GROUP BY m.ingredient_id
                """
            ),
            {"kinds": list(USAGE_KINDS)},
        ).fetchall()
    )
    used: dict[int, dict] = {}
    for r in rows:
        used.setdefault(r.ingredient_id, {})[r.night] = float(r.used)
    ordered = sorted(nights)
    return {
        ing: [used.get(ing, {}).get(n, 0.0) for n in ordered if n >= start]
        for ing, start in first_seen.items()
    }


def suggestions(conn: Connection, window: int = DEFAULT_WINDOW,
                nights_per_year: float = DEFAULT_NIGHTS_PER_YEAR) -> list[dict]:
    """後台「補貨建議」每個原料一列。無限制供應的原料不扣庫存、沒有用量，不列。"""
    usage = nightly_usage(conn, window)
    rows = conn.execute(
        text(
            "SELECT id, name, unit, current_stock, bottle_ml, bottle_price, order_cost, "
            "holding_rate, lead_time_nights, service_level "
            "FROM ingredients WHERE NOT is_unlimited ORDER BY name"
        )
    ).mappings().all()
    out = []
    for ing in rows:
        params = Params(
            bottle_ml=ing["bottle_ml"], bottle_price=ing["bottle_price"],
            order_cost=ing["order_cost"], holding_rate=ing["holding_rate"],
            lead_time=ing["lead_time_nights"], service_level=ing["service_level"],
        )
        calc = compute(usage.get(ing["id"], []), ing["current_stock"], params,
                       nights_per_year)
        bottles = (ing["current_stock"] / ing["bottle_ml"]) if ing["bottle_ml"] else None
        out.append({
            "ingredient_id": ing["id"], "name": ing["name"], "unit": ing["unit"],
            "current_stock": ing["current_stock"], "current_bottles": bottles,
            "min_nights": MIN_NIGHTS, **calc,
        })
    return out
