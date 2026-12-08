"""換酒：可替換群組的管理，以及各飲品可以換的選項。

群組只是把「可以互相替換」的原料圈在一起（例如「琴酒類」裡有琴酒、Bombay、
Tanqueray）。原料要放進哪個群組，在原料的新增 / 編輯裡選。
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from backend import substitutions
from backend.database import get_db, substitutions_ready
from backend.models import SubstituteGroupCreate
from backend.ws import manager

router = APIRouter(prefix="/api/substitutes", tags=["substitutes"])

_NOT_READY = "資料庫還沒有換酒的資料表，請先執行 init_db.py"


@router.get("/groups")
def list_groups(db: Connection = Depends(get_db)):
    """所有群組與成員。ready=false 表示資料庫還沒跑 migration，畫面要把換酒藏起來。"""
    if not substitutions_ready(db):
        return {"ready": False, "groups": []}
    groups = [
        {"id": r.id, "name": r.name, "members": []}
        for r in db.execute(text("SELECT id, name FROM substitute_groups ORDER BY name"))
    ]
    by_id = {g["id"]: g for g in groups}
    members = db.execute(
        text(
            "SELECT id, name, unit, substitute_group_id FROM ingredients "
            "WHERE substitute_group_id IS NOT NULL ORDER BY name"
        )
    )
    for m in members:
        by_id[m.substitute_group_id]["members"].append(
            {"id": m.id, "name": m.name, "unit": m.unit}
        )
    return {"ready": True, "groups": groups}


@router.post("/groups", status_code=201)
async def create_group(payload: SubstituteGroupCreate, db: Connection = Depends(get_db)):
    if not substitutions_ready(db):
        raise HTTPException(status_code=503, detail=_NOT_READY)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="群組名稱不可空白")
    try:
        new_id = db.execute(
            text("INSERT INTO substitute_groups (name) VALUES (:name) RETURNING id"),
            {"name": name},
        ).scalar_one()
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="群組名稱已存在")
    await manager.broadcast({"event": "substitute_updated"})
    return {"id": new_id, "name": name, "members": []}


@router.delete("/groups/{group_id}", status_code=204)
async def delete_group(group_id: int, db: Connection = Depends(get_db)):
    """刪除群組。裡面的原料不會被刪，只是變回不屬於任何群組；
    已經成立的訂單換酒紀錄存的是名稱快照，不受影響。"""
    if not substitutions_ready(db):
        raise HTTPException(status_code=503, detail=_NOT_READY)
    deleted = db.execute(
        text("DELETE FROM substitute_groups WHERE id = :id"), {"id": group_id}
    ).rowcount
    if not deleted:
        db.rollback()
        raise HTTPException(status_code=404, detail="找不到這個群組")
    db.commit()
    await manager.broadcast({"event": "substitute_updated"})


@router.get("/options")
def list_options(drink_id: Optional[int] = None, db: Connection = Depends(get_db)):
    """各飲品可以換的原料與選項（缺貨的也列出，in_stock=false）。

    回傳 {ready, drinks: {drink_id: [{from_ingredient_id, name, unit, quantity,
    options: [{id, name, in_stock}]}]}}；沒有可換原料的飲品不會出現。
    """
    return {
        "ready": substitutions_ready(db),
        "drinks": substitutions.options(db, drink_id),
    }
