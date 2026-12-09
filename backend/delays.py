"""延後出酒，以及「扣掉延後」之後的逾時計時基準。

規則：
- 只有新訂單（new）和待送達（completed）可以延後
- 新訂單：預計送酒時間至少在 20 分鐘後，在預計送酒時間前 20 分鐘自動恢復
  （剛好是新訂單的逾時門檻：恢復後到預計送酒時間還沒開始做，就會變紅）
- 待送達：預計送酒時間在未來即可，時間到就自動恢復
- 預計送酒時間不能超過這個營業日（凌晨 5 點換日）
- 延後期間不計逾時；恢復（自動、按「繼續」、或開始製作／送達）的那一刻起
  逾時從 0 重新計時。下單、開始製作、完成、送達的時間戳一律不改

逾時的計時基準（andon_ref_sql）= 進入目前這一站的時間，和這一站最後一次
延後的恢復時間，取比較晚的那一個。恢復時間還在未來就代表正在延後中。
"""

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection

from backend import order_log
from backend.business_day import TODAY_SQL
from backend.database import APP_TIMEZONE, DISPLAY_TZ, delays_ready, rows_to_dicts

# 新訂單在預計送酒時間前多久恢復；等於新訂單的逾時門檻（stats.ANDON_THRESHOLDS）
NEW_RESUME_LEAD = timedelta(minutes=20)
# 網路延遲的寬限：畫面上按「+20 分」到請求抵達之間會過幾秒
_SLACK = timedelta(minutes=1)

DELAYABLE = ("new", "completed")
AUTO_ACTOR = "系統（自動恢復）"

# 延後因為「狀態改變」結束時，把預計出酒時間寫進備註，標籤消失後吧台仍看得到。
# 自動恢復（close_expired）也會寫；按「繼續」（resume）代表客人回來了、
# 重新選時間（replaced）會有新的延後，這兩種不寫
NOTE_ON_END = ("started", "delivered", "cancelled")


def append_serve_note(conn: Connection, group_id: int, serve_at: datetime) -> None:
    """把「(21:30出酒)」接在這張單每一杯的備註後面（未 commit）。

    例：「藍衣服外國人」→「藍衣服外國人 (21:30出酒)」；沒有備註就是「(21:30出酒)」。
    已經寫過同一個時間就不再重複。這是系統寫入的，不算服務生修改訂單。
    """
    tag = f"({_hhmm(serve_at)}出酒)"
    conn.execute(
        text(
            """
            UPDATE order_items
            SET special_request = CASE
                WHEN special_request IS NULL OR btrim(special_request) = '' THEN :tag
                ELSE special_request || ' ' || :tag END
            WHERE group_id = :g
              AND (special_request IS NULL OR position(:tag IN special_request) = 0)
            """
        ),
        {"g": group_id, "tag": tag},
    )


END_DETAIL = {
    "resume": "提前結束延後",
    "started": "開始製作，延後結束",
    "delivered": "已送達，延後結束",
    "cancelled": "訂單取消，延後結束",
    "replaced": "重新選擇延後時間",
}


def stage_ref_sql(g: str = "g") -> str:
    """進入目前這一站的時間（逾時原本的計時起點）。"""
    return (f"CASE {g}.status WHEN 'new' THEN {g}.placed_at "
            f"WHEN 'preparing' THEN {g}.started_at "
            f"WHEN 'completed' THEN {g}.completed_at END")


def andon_ref_sql(g: str = "g", ready: bool = True) -> str:
    """扣掉延後之後的逾時計時起點。還在延後中時會落在未來（停留分鐘數為負，不會超時）。"""
    ref = stage_ref_sql(g)
    if not ready:
        return ref
    return (f"GREATEST({ref}, (SELECT MAX(COALESCE(d.ended_at, d.resume_at)) "
            f"FROM order_delays d WHERE d.group_id = {g}.id AND d.delayed_at >= {ref}))")


def _hhmm(ts: datetime) -> str:
    return ts.astimezone(DISPLAY_TZ).strftime("%H:%M")


def delay_info(conn: Connection, group_ids: list[int]) -> dict[int, dict]:
    """訂單清單用：{group_id: {"andon_restart_at", "delay"}}。

    andon_restart_at：目前這一站最後一次延後的恢復時間（在未來＝延後中）。
    delay：正在延後中的那一筆（預計送酒時間、恢復時間、誰延的），沒有就是 None。
    """
    if not group_ids or not delays_ready(conn):
        return {}
    ref = stage_ref_sql("g")
    rows = rows_to_dicts(
        conn.execute(
            text(
                f"""
                SELECT g.id AS group_id,
                       MAX(COALESCE(d.ended_at, d.resume_at)) AS andon_restart_at,
                       (ARRAY_AGG(d.serve_at ORDER BY d.id DESC)
                            FILTER (WHERE d.ended_at IS NULL AND d.resume_at > NOW()))[1]
                           AS serve_at,
                       (ARRAY_AGG(d.resume_at ORDER BY d.id DESC)
                            FILTER (WHERE d.ended_at IS NULL AND d.resume_at > NOW()))[1]
                           AS resume_at,
                       (ARRAY_AGG(d.delayed_by ORDER BY d.id DESC)
                            FILTER (WHERE d.ended_at IS NULL AND d.resume_at > NOW()))[1]
                           AS delayed_by
                FROM order_groups g
                JOIN order_delays d ON d.group_id = g.id AND d.delayed_at >= {ref}
                WHERE g.id = ANY(:ids)
                GROUP BY g.id
                """
            ),
            {"ids": group_ids},
        )
    )
    return {
        r["group_id"]: {
            "andon_restart_at": r["andon_restart_at"],
            "delay": (
                {"serve_at": r["serve_at"], "resume_at": r["resume_at"],
                 "delayed_by": r["delayed_by"]}
                if r["serve_at"] else None
            ),
        }
        for r in rows
    }


def close_expired(conn: Connection, group_id: int | None = None) -> list[int]:
    """把時間到了、自動恢復的延後補上結束時間，並在事件紀錄記一筆「自動恢復」
    （時間記成實際恢復的那一刻）。未 commit。回傳有動到的訂單 id。

    逾時計算不依賴這一步（直接看 resume_at），這裡只是讓紀錄完整。
    """
    if not delays_ready(conn):
        return []
    where = "AND d.group_id = :g" if group_id is not None else ""
    rows = conn.execute(
        text(
            f"""
            UPDATE order_delays d
            SET ended_at = d.resume_at, end_reason = 'auto', ended_by = :actor
            FROM order_groups g
            WHERE g.id = d.group_id AND d.ended_at IS NULL AND d.resume_at <= NOW() {where}
            RETURNING d.group_id, d.resume_at, d.serve_at, g.status
            """
        ),
        {"actor": AUTO_ACTOR, "g": group_id},
    ).fetchall()
    for r in rows:
        append_serve_note(conn, r.group_id, r.serve_at)
        order_log.log_event(
            conn, group_id=r.group_id, event_type="resume", from_status=r.status,
            to_status=r.status, actor=AUTO_ACTOR, detail="自動恢復",
            created_at=r.resume_at,
        )
    return [r.group_id for r in rows]


def end_active(conn: Connection, group_id: int, status: str, reason: str,
               actor: str | None) -> bool:
    """結束這張單正在進行的延後（未 commit）。回傳原本有沒有在延後。"""
    if not delays_ready(conn):
        return False
    close_expired(conn, group_id)  # 已經自動恢復的先補紀錄，時間才不會記錯
    ended = conn.execute(
        text(
            "UPDATE order_delays SET ended_at = NOW(), end_reason = :reason, "
            "ended_by = :actor "
            "WHERE group_id = :g AND ended_at IS NULL AND resume_at > NOW() "
            "RETURNING id, serve_at"
        ),
        {"g": group_id, "reason": reason, "actor": order_log.clean_actor(actor)},
    ).fetchall()
    if ended and reason in NOTE_ON_END:
        append_serve_note(conn, group_id, ended[-1].serve_at)
    if ended:
        order_log.log_event(
            conn, group_id=group_id, event_type="resume", from_status=status,
            to_status=status, actor=actor, detail=END_DETAIL.get(reason, reason),
        )
    return bool(ended)


# 退回時，哪一種結束原因代表「延後是被剛才那一步結束的」：
# 退回新訂單 ← 開始製作結束的；退回待送達 ← 送達結束的
_UNDO_REASON = {"new": "started", "completed": "delivered"}


def restore_after_revert(conn: Connection, group_id: int, status: str,
                         actor: str | None) -> bool:
    """誤按後退回：如果這張單的延後是被剛才退掉的那一步（開始製作／送達）結束的，
    就把延後接回去（未 commit）。回傳有沒有接回去。

    - 新訂單：在預計出酒前 20 分鐘才恢復計時；那個時間已經過了就不接，照常計時
    - 待送達：預計出酒時間還沒到才接
    - 誤按時寫進備註的「(21:30出酒)」拿掉，因為延後標籤又會出現；
      之後真的開始製作或送達時會再寫一次
    """
    reason = _UNDO_REASON.get(status)
    if reason is None or not delays_ready(conn):
        return False
    last = conn.execute(
        text("SELECT stage, serve_at, end_reason, NOW() AS now FROM order_delays "
             "WHERE group_id = :g ORDER BY id DESC LIMIT 1"),
        {"g": group_id},
    ).fetchone()
    if last is None or last.stage != status or last.end_reason != reason:
        return False
    resume = last.serve_at - NEW_RESUME_LEAD if status == "new" else last.serve_at
    if resume <= last.now:
        return False
    conn.execute(
        text("INSERT INTO order_delays (group_id, stage, serve_at, resume_at, delayed_by) "
             "VALUES (:g, :stage, :serve, :resume, :actor)"),
        {"g": group_id, "stage": status, "serve": last.serve_at, "resume": resume,
         "actor": order_log.clean_actor(actor)},
    )
    tag = f"({_hhmm(last.serve_at)}出酒)"
    conn.execute(
        text(
            """
            UPDATE order_items
            SET special_request = NULLIF(btrim(replace(special_request, :tag, '')), '')
            WHERE group_id = :g AND position(:tag IN special_request) > 0
            """
        ),
        {"g": group_id, "tag": tag},
    )
    order_log.log_event(
        conn, group_id=group_id, event_type="delay", from_status=status, to_status=status,
        actor=actor,
        detail=f"退回後接回延後：延後至 {_hhmm(last.serve_at)} 出酒，{_hhmm(resume)} 恢復計時",
    )
    return True


def _parse(serve_at: str) -> datetime:
    try:
        ts = datetime.fromisoformat(serve_at.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="預計送酒時間格式不正確")
    if ts.tzinfo is None:
        raise HTTPException(status_code=400, detail="預計送酒時間要帶時區")
    return ts


def start_delay(conn: Connection, order: dict, serve_at: str, actor: str | None) -> dict:
    """延後一張單（未 commit）。不合規則一律 400／409，什麼都不改。"""
    if not delays_ready(conn):
        raise HTTPException(
            status_code=503, detail="資料庫還沒有 order_delays 表，請先執行 init_db.py"
        )
    status = order["status"]
    if status not in DELAYABLE:
        raise HTTPException(status_code=409, detail="只有新訂單和待送達可以延後")
    serve = _parse(serve_at)
    now, day_end = conn.execute(
        text(
            f"SELECT NOW(), ((({TODAY_SQL}) + 1)::timestamp + interval '5 hours') "
            f"AT TIME ZONE '{APP_TIMEZONE}'"
        )
    ).one()
    if status == "new" and serve < now + NEW_RESUME_LEAD - _SLACK:
        raise HTTPException(
            status_code=400,
            detail="新訂單只能選 20 分鐘以後的時間（會在預計送酒前 20 分鐘恢復）",
        )
    if serve <= now:
        raise HTTPException(status_code=400, detail="預計送酒時間要在未來")
    if serve > day_end:
        raise HTTPException(
            status_code=400,
            detail=f"預計送酒時間不能超過這個營業日（{_hhmm(day_end)} 換日）",
        )
    resume = max(serve - NEW_RESUME_LEAD, now) if status == "new" else serve

    end_active(conn, order["id"], status, "replaced", actor)
    conn.execute(
        text(
            "INSERT INTO order_delays (group_id, stage, serve_at, resume_at, delayed_by) "
            "VALUES (:g, :stage, :serve, :resume, :actor)"
        ),
        {"g": order["id"], "stage": status, "serve": serve, "resume": resume,
         "actor": order_log.clean_actor(actor)},
    )
    minutes = round((serve - now).total_seconds() / 60)
    order_log.log_event(
        conn, group_id=order["id"], event_type="delay", from_status=status,
        to_status=status, actor=actor,
        detail=f"延後至 {_hhmm(serve)} 出酒（{minutes} 分鐘後），{_hhmm(resume)} 恢復計時",
    )
    return {"serve_at": serve, "resume_at": resume}
