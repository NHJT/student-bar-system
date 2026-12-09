"""每日結算排程。

每天 05:01（APP_TIMEZONE 當地時間）結算剛結束的營業夜。營業日是凌晨 5 點換日
（backend/business_day.py），過了午夜才收尾的單也算同一晚，所以等換日後才結算。
railway.toml 固定單一副本，所以只會有一個排程器在跑；
就算日後開多副本，結算是以 business_date 覆寫的，重複執行也不會產生重複資料。
"""

import asyncio
import logging
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from backend import delays, summary
from backend.database import APP_TIMEZONE, engine
from backend.ws import manager

logger = logging.getLogger("uvicorn.error")

SETTLE_HOUR = 5
SETTLE_MINUTE = 1

_scheduler: AsyncIOScheduler | None = None


async def run_daily_settlement() -> None:
    """排程進入點。資料庫操作丟到執行緒，避免卡住事件迴圈。"""
    try:
        result = await asyncio.to_thread(summary.settle_previous)
    except Exception:
        logger.exception("每日結算失敗")
        return
    if result:
        # 讓開著儀表板的頁面知道要刷新
        await manager.broadcast(
            {"event": "day_settled", "business_date": result["business_date"]}
        )


def _close_expired_delays() -> list[int]:
    with engine.connect() as conn:
        ids = delays.close_expired(conn)
        conn.commit()
    return ids


async def run_close_expired_delays() -> None:
    """每分鐘把時間到、自動恢復的延後出酒補上「自動恢復」紀錄。

    逾時計算與畫面不依賴這一步（直接看恢復時間），這裡只是讓事件紀錄完整，
    並通知各頁重抓一次。
    """
    try:
        ids = await asyncio.to_thread(_close_expired_delays)
    except Exception:
        logger.exception("補記延後出酒的自動恢復失敗")
        return
    for group_id in ids:
        await manager.broadcast({"event": "order_updated", "group_id": group_id})


def start() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = AsyncIOScheduler(timezone=ZoneInfo(APP_TIMEZONE))
    _scheduler.add_job(
        run_daily_settlement,
        CronTrigger(hour=SETTLE_HOUR, minute=SETTLE_MINUTE),
        id="daily-settlement",
        replace_existing=True,
        misfire_grace_time=3600,  # 服務稍晚才起來也補跑
    )
    _scheduler.add_job(
        run_close_expired_delays,
        CronTrigger(minute="*"),
        id="close-expired-delays",
        replace_existing=True,
        coalesce=True,
    )
    _scheduler.start()
    logger.info(
        "每日結算排程已啟動：每天 %02d:%02d（%s）",
        SETTLE_HOUR,
        SETTLE_MINUTE,
        APP_TIMEZONE,
    )


def shutdown() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
