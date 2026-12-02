from __future__ import annotations
from fastapi import HTTPException
from app.services.common import now_iso, row_dict

# 本单（reelring-20-late-frame-sealed）对“对着已封口、索引已提交序号再来的一帧”
# 只听一种处理：拆开重开。
#   帧数 +1；片段 state 回到 '写入中'、index_state 回到 '未提交'；
#   索引行同步回到 '未提交'；环面不再把该槽画成已封口；
#   之后按门槛继续送帧，写满时走原有封口逻辑重新封口并提交索引。
# 另一种候选处理是“拒绝”（帧数/索引都不动），仅在迟到账本的状态对拍里作为
# 对照模型出现，不进入本服务的实际行为。
LATE_POLICY = "拆开重开"

# 迟到这笔的故障注入点（仅供迟到账本/测试使用）。
# 置为 callable(stage: str)，可在指定步骤后抛异常，用来验证整笔事务回退。
late_fault_hook = None


def _run_late_fault(stage: str) -> None:
    hook = globals().get("late_fault_hook")
    if callable(hook):
        hook(stage)


def rules(conn):
    return conn.execute("SELECT * FROM ring_rules WHERE id=1").fetchone()


def camera(conn, camera_id: int):
    row = conn.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if not row:
        raise HTTPException(404, "机位不存在")
    return row


def card_for(conn, camera_id: int):
    row = conn.execute("SELECT * FROM media_cards WHERE camera_id=?", (camera_id,)).fetchone()
    if not row:
        raise HTTPException(404, "这台机位没有卡")
    return row


def open_segment(conn, camera_id: int):
    return conn.execute(
        "SELECT * FROM segments WHERE camera_id=? AND state='写入中' ORDER BY id DESC LIMIT 1",
        (camera_id,),
    ).fetchone()


def _next_seq(conn, camera_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq),0)+1 AS n FROM segments WHERE camera_id=?",
        (camera_id,),
    ).fetchone()
    return int(row["n"])


def alloc_slot(conn, camera_id: int) -> int:
    card = card_for(conn, camera_id)
    rule = rules(conn)
    occupied = conn.execute(
        "SELECT slot_no FROM segments WHERE camera_id=? AND state IN ('写入中','已封口')",
        (camera_id,),
    ).fetchall()
    used = {int(r["slot_no"]) for r in occupied}
    for n in range(int(card["slot_count"])):
        if n not in used:
            return n
    if rule["full_policy"] != "覆盖最旧":
        raise HTTPException(409, "卡满，按停录停下")
    oldest = conn.execute(
        "SELECT * FROM segments WHERE camera_id=? AND state='已封口' ORDER BY seq ASC LIMIT 1",
        (camera_id,),
    ).fetchone()
    if not oldest:
        raise HTTPException(409, "没有可覆盖的封口片段")
    conn.execute("UPDATE segments SET state='已覆盖', index_state='作废' WHERE id=?", (oldest["id"],))
    conn.execute(
        "UPDATE index_lines SET state='作废', at=? WHERE segment_id=? AND state='已提交'",
        (now_iso(), oldest["id"]),
    )
    return int(oldest["slot_no"])


def start_rec(conn, camera_id: int):
    camera(conn, camera_id)
    conn.execute("UPDATE cameras SET rec_state='录制中' WHERE id=?", (camera_id,))
    return row_dict(camera(conn, camera_id))


def stop_rec(conn, camera_id: int):
    camera(conn, camera_id)
    conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
    return row_dict(camera(conn, camera_id))


def push_frame(conn, camera_id: int):
    cam = camera(conn, camera_id)
    if cam["rec_state"] != "录制中":
        raise HTTPException(409, "机位未在录制")
    rule = rules(conn)
    seg = open_segment(conn, camera_id)
    if not seg:
        slot = alloc_slot(conn, camera_id)
        cur = conn.execute(
            """INSERT INTO segments(camera_id, slot_no, seq, state, frames, index_state, opened_at)
               VALUES (?,?,?,'写入中',0,'未提交',?)""",
            (camera_id, slot, _next_seq(conn, camera_id), now_iso()),
        )
        conn.execute(
            "INSERT INTO index_lines(segment_id, state, at) VALUES (?,?,?)",
            (cur.lastrowid, "未提交", now_iso()),
        )
        seg = conn.execute("SELECT * FROM segments WHERE id=?", (cur.lastrowid,)).fetchone()
    frames = int(seg["frames"]) + 1
    if frames >= int(rule["frames_per_seg"]):
        conn.execute(
            """UPDATE segments
               SET frames=?, state='已封口', index_state='已提交', sealed_at=?
               WHERE id=?""",
            (frames, now_iso(), seg["id"]),
        )
        conn.execute(
            "UPDATE index_lines SET state='已提交', at=? WHERE segment_id=? AND state='未提交'",
            (now_iso(), seg["id"]),
        )
    else:
        conn.execute("UPDATE segments SET frames=? WHERE id=?", (frames, seg["id"]))
    return row_dict(conn.execute("SELECT * FROM segments WHERE id=?", (seg["id"],)).fetchone())


def find_segment_by_seq(conn, camera_id: int, seq: int):
    """按“机位 + 册上序号”定位片段；序号在同一机位内唯一（覆盖也不复用序号）。"""
    return conn.execute(
        "SELECT * FROM segments WHERE camera_id=? AND seq=? ORDER BY id DESC LIMIT 1",
        (camera_id, int(seq)),
    ).fetchone()


def record_late_event(conn, *, camera_id, segment_id, seq, verdict, reason,
                     frames_before, frames_after, index_before, index_after) -> int:
    cur = conn.execute(
        """INSERT INTO late_events
               (camera_id, segment_id, seq, verdict, reason,
                frames_before, frames_after, index_before, index_after, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (camera_id, segment_id, int(seq), verdict, reason,
         frames_before, frames_after, index_before, index_after, now_iso()),
    )
    return int(cur.lastrowid)


def push_addressed_frame(conn, camera_id: int, seq: int):
    """采集送来一帧并标明属于某段序号时的唯一裁决入口。

    本单只实现“拆开重开”一种：
      * 序号在该机位册上不存在 -> 404 拒绝，不新开段、不动任何行数；
      * 段已被覆盖（索引作废）/已是空洞 -> 409 拒绝；
      * 段正在写入 -> 视为对当前在写段的普通送帧，走原有累加/封口；
      * 段已封口且索引已提交 -> 拆开：帧数 +1、段回到写入中、索引回到未提交、
        环面撤下已封口；同一笔事务内落迟到账本，任一步失败整体回退。
    """
    cam = camera(conn, camera_id)  # 机位不存在 -> 404
    target = find_segment_by_seq(conn, camera_id, seq)
    if target is None:
        # 虚号：两边（服务与账本对拍）都拒绝，且绝不新开段。
        raise HTTPException(
            404,
            f"序号 {seq} 在机位「{cam['name']}」的片段册上不存在：迟到帧拒绝，不新开段",
        )

    state = target["state"]
    if state == "已覆盖" or target["index_state"] == "作废":
        raise HTTPException(
            409,
            f"序号 {seq} 的片段已被覆盖、索引已作废：迟到帧拒绝，帧数与索引均不动",
        )
    if state == "空洞":
        raise HTTPException(
            409,
            f"序号 {seq} 的片段是掉电残留空洞：迟到帧拒绝，不拆空洞",
        )
    if state == "写入中":
        # 标明的正是当前在写段：与不带序号的平路送帧同一条路。
        return push_frame(conn, camera_id)

    if state != "已封口" or target["index_state"] != "已提交":
        raise HTTPException(
            409,
            f"序号 {seq} 当前状态为 {state}/{target['index_state']}，不是已封口且索引已提交：迟到帧不受理",
        )

    # —— 唯一受理路径：拆开这段 ——
    frames_before = int(target["frames"])
    index_before = target["index_state"]
    frames_after = frames_before + 1
    ts = now_iso()

    # 第一步：帧已经加上（段状态与帧计数先落）。
    conn.execute(
        """UPDATE segments
           SET frames=?, state='写入中', index_state='未提交', sealed_at=NULL
           WHERE id=? AND camera_id=?""",
        (frames_after, target["id"], camera_id),
    )
    # 故障注入窗口：帧已加、索引尚未改。账本的“迟到半截回退”在这里掐断。
    _run_late_fault("after_frames_update")

    # 第二步：索引回到未提交（与段状态同一笔事务）。
    conn.execute(
        "UPDATE index_lines SET state='未提交', at=? WHERE segment_id=?",
        (ts, target["id"]),
    )
    if conn.execute(
        "SELECT COUNT(*) AS c FROM index_lines WHERE segment_id=?", (target["id"],)
    ).fetchone()["c"] == 0:
        conn.execute(
            "INSERT INTO index_lines(segment_id, state, at) VALUES (?,?,?)",
            (target["id"], "未提交", ts),
        )

    event_id = record_late_event(
        conn,
        camera_id=camera_id,
        segment_id=target["id"],
        seq=seq,
        verdict=LATE_POLICY,
        reason="已封口且索引已提交的序号收到迟到帧：拆开重开，帧数+1、索引回到未提交、环面不再画已封口；再次写满才重新封口并提交索引",
        frames_before=frames_before,
        frames_after=frames_after,
        index_before=index_before,
        index_after="未提交",
    )

    seg = row_dict(
        conn.execute("SELECT * FROM segments WHERE id=?", (target["id"],)).fetchone()
    )
    seg["late"] = {
        "ledger_id": event_id,
        "verdict": LATE_POLICY,
        "seq": int(seq),
        "frames_before": frames_before,
        "frames_after": frames_after,
        "index_before": index_before,
        "index_after": "未提交",
        "reopened": True,
        "new_segment_opened": False,
        "message": f"序号 {seq} 的已封口片段已拆开：{frames_before}→{frames_after} 帧，索引回到未提交，环面撤下已封口",
    }
    return seg


def list_late_events(conn, camera_id: int | None = None):
    if camera_id is None:
        rows = conn.execute(
            """SELECT e.*, c.name AS camera_name, s.slot_no
               FROM late_events e
               JOIN cameras c ON c.id=e.camera_id
               LEFT JOIN segments s ON s.id=e.segment_id
               ORDER BY e.id DESC"""
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT e.*, c.name AS camera_name, s.slot_no
               FROM late_events e
               JOIN cameras c ON c.id=e.camera_id
               LEFT JOIN segments s ON s.id=e.segment_id
               WHERE e.camera_id=?
               ORDER BY e.id DESC""",
            (camera_id,),
        ).fetchall()
    return [row_dict(r) for r in rows]


def power_cut(conn, camera_id: int):
    camera(conn, camera_id)
    seg = open_segment(conn, camera_id)
    if seg:
        conn.execute("UPDATE segments SET state='空洞' WHERE id=?", (seg["id"],))
        conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
        result = "在写片段变成空洞，索引仍未提交"
        seg_id = seg["id"]
    else:
        result = "没有在写片段"
        seg_id = None
    cur = conn.execute(
        "INSERT INTO power_cuts(camera_id, segment_id, result, at) VALUES (?,?,?,?)",
        (camera_id, seg_id, result, now_iso()),
    )
    return row_dict(conn.execute("SELECT * FROM power_cuts WHERE id=?", (cur.lastrowid,)).fetchone())


def ring_face(conn, camera_id: int):
    card = card_for(conn, camera_id)
    segs = conn.execute(
        """SELECT * FROM segments
           WHERE camera_id=? AND state IN ('写入中','已封口','空洞')
           ORDER BY id DESC""",
        (camera_id,),
    ).fetchall()
    by_slot = {}
    for s in segs:
        by_slot.setdefault(int(s["slot_no"]), s)
    slots = []
    for n in range(int(card["slot_count"])):
        s = by_slot.get(n)
        slots.append(
            {
                "slot_no": n,
                "state": s["state"] if s else "空",
                "seq": s["seq"] if s else None,
                "frames": s["frames"] if s else 0,
                "index_state": s["index_state"] if s else None,
                "segment_id": s["id"] if s else None,
            }
        )
    return {
        "camera": row_dict(camera(conn, camera_id)),
        "card": row_dict(card),
        "rules": row_dict(rules(conn)),
        "slots": slots,
    }
