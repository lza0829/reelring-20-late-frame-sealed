from __future__ import annotations
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.db import db
from app.services.ring import push_frame, push_addressed_frame

router = APIRouter(tags=["采集"])


class PushIn(BaseModel):
    camera_id: int
    # 迟到帧标明属于哪一段：机位内的片段序号。留空（None）= 不带迟到标记的平路送帧。
    seq: int | None = None


@router.post("/采集/送帧")
def push(body: PushIn):
    try:
        with db() as conn:
            if body.seq is None:
                return push_frame(conn, body.camera_id)
            return push_addressed_frame(conn, body.camera_id, body.seq)
    except HTTPException as e:
        if e.status_code == 409 and "卡满" in str(e.detail):
            with db() as conn:
                conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (body.camera_id,))
        raise
