"""營業日（凌晨 5 點換日）在每日結算、cleanup、檢查腳本裡的一致性。"""

import sys
from datetime import date

from sqlalchemy import text


def _seed(engine, placed_at_list):
    """依指定的下單時間（帶時區的字串）塞已送達、已付款的訂單，回傳 id 列表。"""
    ids = []
    with engine.connect() as conn:
        drink = conn.execute(
            text("INSERT INTO drinks (name, category, price) "
                 "VALUES ('Negroni', 'GIN BASE', 150) RETURNING id")
        ).scalar()
        for ts in placed_at_list:
            gid = conn.execute(
                text("INSERT INTO order_groups (table_number, status, payment_status, "
                     "placed_at) VALUES ('1', 'delivered', 'paid', CAST(:ts AS timestamptz)) "
                     "RETURNING id"),
                {"ts": ts},
            ).scalar()
            conn.execute(
                text("INSERT INTO order_items (group_id, drink_id, quantity, status, "
                     "unit_price) VALUES (:g, :d, 1, 'delivered', 150)"),
                {"g": gid, "d": drink},
            )
            ids.append(gid)
        conn.commit()
    return ids


def test_after_midnight_order_settles_into_previous_night(fresh_db):
    # 週五晚上 21:00 和收尾拖到週六 01:30 的單是同一晚；週六 06:00 已經是下一個營業日
    friday, late, saturday = _seed(fresh_db, [
        "2026-11-20 21:00+08", "2026-11-21 01:30+08", "2026-11-21 06:00+08",
    ])
    from backend import summary

    with fresh_db.connect() as conn:
        record = summary.settle_day(conn, date(2026, 11, 20))
        conn.commit()
        rows = conn.execute(
            text("SELECT order_id, business_date FROM historical_orders ORDER BY order_id")
        ).fetchall()
    assert record["total_orders"] == 2
    assert [(r.order_id, r.business_date) for r in rows] == [
        (friday, date(2026, 11, 20)), (late, date(2026, 11, 20)),
    ]
    assert saturday not in [r.order_id for r in rows]


def test_cleanup_date_mode_uses_business_day(fresh_db, monkeypatch):
    _seed(fresh_db, ["2026-11-20 21:00+08", "2026-11-21 01:30+08", "2026-11-21 06:00+08"])
    import cleanup_test_orders

    monkeypatch.setattr(sys, "argv", ["cleanup_test_orders.py", "--date", "2026-11-20",
                                      "--execute"])
    assert cleanup_test_orders.main() == 0
    with fresh_db.connect() as conn:
        left = conn.execute(text(
            "SELECT placed_at AT TIME ZONE 'Asia/Taipei' FROM order_groups")).scalars().all()
    assert [str(t) for t in left] == ["2026-11-21 06:00:00"]


def test_check_script_flags_watch_dates(fresh_db, monkeypatch, capsys):
    """10/17 凌晨 02:00 的單：舊的 UTC 分桶是 10/16、台北日曆日是 10/17、
    新定義是 10/16，牽涉到 10/16，腳本要擋下來。"""
    _seed(fresh_db, ["2026-10-16 20:00+08", "2026-10-17 02:00+08"])
    import check_business_day_shift

    monkeypatch.setattr(sys, "argv", ["check_business_day_shift.py"])
    assert check_business_day_shift.main() == 2
    out = capsys.readouterr().out
    assert "受影響的關鍵日期：2026-10-16" in out


def test_check_script_passes_when_only_business_hours(fresh_db, monkeypatch, capsys):
    _seed(fresh_db, ["2026-10-16 20:00+08", "2026-10-30 21:30+08", "2026-11-06 19:10+08"])
    import check_business_day_shift

    monkeypatch.setattr(sys, "argv", ["check_business_day_shift.py"])
    assert check_business_day_shift.main() == 0
    out = capsys.readouterr().out
    assert "四天都不受影響" in out
    assert "postgresql://" not in out
