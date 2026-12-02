#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
迟到账本 · reelring-20-late-frame-sealed 可复跑回放器
=====================================================

这张单只处理“对着已封口、索引已提交的序号再来的一帧”，并且只听一种处理：
    拆开重开（REOPEN）：帧数 +1、段回到写入中、索引回到未提交、环面撤下已封口；
    之后按门槛继续送满，才重新封口并提交索引。
另一种候选“拒绝”（帧数/索引都不动）在本脚本里作为**对照参考模型**存在，
用来做“同一帧两种处理的观测必须相反”的状态对拍；真实服务绝不走拒绝分支
（虚号 / 已覆盖 / 空洞等非法序号仍然拒绝且不开新段）。

四个必跑检查：
  1. 迟到状态对拍   parity   —— 真实服务状态 vs 账本参考模型逐步一致；
                               并用“修前基线（忽略序号、照常开段）”做变异，
                               证明对拍能抓到多开出来的段（对拍必须失败/报警）。
  2. 虚号拒开新段   phantom  —— 册上没有的序号：404，段行数/索引行数不变。
  3. 后挡旁读保全   rear     —— 后挡用前挡序号送帧：拒绝，前挡帧数不变，后挡不开段。
  4. 迟到半截回退   rollback —— 帧已加上、索引还没改完时掐断：整笔回退到送出之前。
另含：已覆盖序号拒绝 covered、平路按门槛送满仍封口 refill、再次起进程持久化 restart、
浏览路径视图一致 views。

用法：
  python3 scripts/late_ledger.py                 # 进程内全量回放（临时库，零污染）
  python3 scripts/late_ledger.py --mode http --base-url http://127.0.0.1:12600
                                                 # 对已起的服务做黑盒走查（会产生走查数据）
  python3 -m pytest backend/tests/test_late_frame.py -q   # 常规 pytest 覆盖
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import traceback
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

PASS, FAIL = "PASS", "FAIL"
results: list[dict] = []


def record(group: str, name: str, ok: bool, detail: str = "") -> bool:
    results.append({"group": group, "name": name, "ok": bool(ok), "detail": detail})
    mark = "✅ PASS" if ok else "❌ FAIL"
    print(f"[{mark}] {group} · {name}" + (f" —— {detail}" if detail else ""))
    return ok


# ---------------------------------------------------------------------------
# 参考账本模型：本单选定的 REOPEN 裁决 + REJECT 对照
# ---------------------------------------------------------------------------

class RefWorld:
    """与 SQLite 表同构的最小参考世界。policy: 'reopen'（本单）或 'reject'（对照）。"""

    def __init__(self, policy: str = "reopen"):
        self.policy = policy
        self.cameras = {1: {"id": 1, "name": "前挡", "rec_state": "停录"},
                        2: {"id": 2, "name": "后挡", "rec_state": "停录"}}
        self.segments = [
            {"id": 1, "camera_id": 1, "slot_no": 0, "seq": 1, "state": "已封口",
             "frames": 4, "index_state": "已提交", "sealed_at": "2026-12-01T01:04:00Z"},
            {"id": 2, "camera_id": 1, "slot_no": 1, "seq": 2, "state": "已封口",
             "frames": 4, "index_state": "已提交", "sealed_at": "2026-12-01T01:08:00Z"},
        ]
        self.index_lines = {
            1: {"id": 1, "segment_id": 1, "state": "已提交"},
            2: {"id": 2, "segment_id": 2, "state": "已提交"},
        }
        self.events: list[dict] = []
        self._next_seg_id = 3

    def find(self, camera_id: int, seq: int):
        return next((s for s in self.segments if s["camera_id"] == camera_id and s["seq"] == seq), None)

    def late(self, camera_id: int, seq: int) -> dict:
        """返回 {outcome, http_status, ...}，并在 reopen 策略下推进参考状态。"""
        seg = self.find(camera_id, seq)
        if seg is None:
            return {"outcome": "phantom", "http_status": 404, "mutated": False}
        if seg["state"] == "已覆盖" or seg["index_state"] == "作废":
            return {"outcome": "covered", "http_status": 409, "mutated": False}
        if seg["state"] == "空洞":
            return {"outcome": "hole", "http_status": 409, "mutated": False}
        if seg["state"] == "写入中":
            return {"outcome": "writing", "http_status": 200, "mutated": "append"}
        if not (seg["state"] == "已封口" and seg["index_state"] == "已提交"):
            return {"outcome": "other", "http_status": 409, "mutated": False}

        before = {"frames": seg["frames"], "state": seg["state"], "index_state": seg["index_state"]}
        if self.policy == "reject":
            return {"outcome": "reject", "http_status": 200, "mutated": False, "before": before}

        # reopen（本单裁决）
        seg["frames"] += 1
        seg["state"] = "写入中"
        seg["index_state"] = "未提交"
        seg["sealed_at"] = None
        self.index_lines[seg["id"]]["state"] = "未提交"
        ev = {"camera_id": camera_id, "segment_id": seg["id"], "seq": seq,
              "verdict": "拆开重开", "frames_before": before["frames"], "frames_after": seg["frames"],
              "index_before": before["index_state"], "index_after": "未提交"}
        self.events.append(ev)
        return {"outcome": "reopen", "http_status": 200, "mutated": True,
                "before": before, "after": {"frames": seg["frames"], "state": seg["state"],
                                            "index_state": seg["index_state"]}}

    def snapshot(self) -> dict:
        return {
            "segments": sorted(
                ({k: s[k] for k in ("id", "camera_id", "slot_no", "seq", "state", "frames",
                                    "index_state", "sealed_at")} for s in self.segments),
                key=lambda x: x["id"],
            ),
            "index": sorted((dict(v) for v in self.index_lines.values()), key=lambda x: x["id"]),
            "events": list(self.events),
        }


# ---------------------------------------------------------------------------
# 进程内回放（直接驱动真实服务层 + 真实 SQLite）
# ---------------------------------------------------------------------------

def _fresh_db() -> tuple[str, object]:
    """新建一个临时库并把 app.db 的连接目标切过去，返回 (路径, app.db 模块)。"""
    import app.db as dbmod  # noqa: WPS433
    fd, path = tempfile.mkstemp(prefix="rr-ledger-", suffix=".db")
    os.close(fd)
    for suffix in ("", "-wal", "-shm"):
        p = Path(path + suffix)
        if p.exists():
            p.unlink()
    from pathlib import Path as _P
    dbmod.DB_PATH = _P(path)
    import app.config as cfg
    cfg.DB_PATH = _P(path)
    from app.seed import seed_if_empty
    seed_if_empty()
    return path, dbmod


def _real_snapshot(conn) -> dict:
    segs = [dict(r) for r in conn.execute(
        "SELECT id,camera_id,slot_no,seq,state,frames,index_state,sealed_at FROM segments ORDER BY id")]
    idxs = [dict(r) for r in conn.execute(
        "SELECT id,segment_id,state,at FROM index_lines ORDER BY id")]
    evs = [dict(r) for r in conn.execute(
        "SELECT camera_id,segment_id,seq,verdict,frames_before,frames_after,index_before,index_after "
        "FROM late_events ORDER BY id")]
    return {"segments": segs, "index": idxs, "events": evs}


def _cmp_snapshot(real: dict, ref: dict) -> list[str]:
    diffs: list[str] = []
    if real["segments"] != ref["segments"]:
        diffs.append(f"segments 不一致：real={real['segments']} ref={ref['segments']}")
    real_idx = [{k: r[k] for k in ("id", "segment_id", "state")} for r in real["index"]]
    if real_idx != ref["index"]:
        diffs.append(f"index 不一致：real={real_idx} ref={ref['index']}")
    if real["events"] != ref["events"]:
        diffs.append(f"events 不一致：real={real['events']} ref={ref['events']}")
    return diffs


def _call_real_late(dbmod, ring, camera_id, seq):
    """走与路由相同的 db() 事务边界调用真实裁决；返回 (ok, status, payload_or_error)。"""
    from fastapi import HTTPException
    try:
        with dbmod.db() as conn:
            seg = ring.push_addressed_frame(conn, camera_id, seq)
        return True, 200, seg
    except HTTPException as e:
        return False, e.status_code, str(e.detail)
    except Exception as e:  # 故障注入等
        return False, 500, f"{type(e).__name__}: {e}"


def run_inprocess() -> int:
    print("=" * 78)
    print("迟到账本 · 进程内回放（真实服务层 + 临时 SQLite，本单裁决=拆开重开）")
    print("=" * 78)
    import app.db as dbmod  # noqa: WPS433
    from app.services import ring
    from fastapi import HTTPException

    # ---- 1. 迟到状态对拍（含变异抓错） -------------------------------------
    path, _ = _fresh_db()
    ref = RefWorld(policy="reopen")
    parity_diffs: list[str] = []

    # 事件 E1：规范场景——前挡序号 1（已封口/4 帧/已提交）迟到一帧
    ok, status, payload = _call_real_late(dbmod, ring, 1, 1)
    ref_out = ref.late(1, 1)
    record("对拍", "E1 规范迟到帧受理为拆开重开",
           ok and status == 200 and payload.get("late", {}).get("verdict") == "拆开重开"
           and payload["frames"] == 5 and payload["state"] == "写入中"
           and payload["index_state"] == "未提交",
           f"http={status} frames={payload.get('frames') if ok else payload}")
    with dbmod.connect() as conn:
        real_snap = _real_snapshot(conn)
    parity_diffs += _cmp_snapshot(real_snap, ref.snapshot())
    record("对拍", "E1 后真实库状态与参考账本逐步一致", not parity_diffs,
           "; ".join(parity_diffs)[:300])

    # E2：虚号（两边都拒绝）
    ok2, st2, _ = _call_real_late(dbmod, ring, 1, 999)
    ref2 = ref.late(1, 999)
    record("对拍", "E2 虚号双方都拒绝", (not ok2) and st2 == ref2["http_status"] == 404,
           f"real={st2} ref={ref2['http_status']}")

    # E3：后挡拿前挡序号（对后挡是虚号）
    ok3, st3, _ = _call_real_late(dbmod, ring, 2, 1)
    ref3 = ref.late(2, 1)
    record("对拍", "E3 后挡用前挡序号双方都拒绝", (not ok3) and st3 == ref3["http_status"] == 404,
           f"real={st3} ref={ref3['http_status']}")

    with dbmod.connect() as conn:
        real_snap2 = _real_snapshot(conn)
    parity_diffs2 = _cmp_snapshot(real_snap2, ref.snapshot())
    record("对拍", "E2/E3 拒绝后账本快照仍一致（无新增段/索引/事件）", not parity_diffs2,
           "; ".join(parity_diffs2)[:300])

    # 对照：同一帧在“拒绝”参考世界里必须保持已封口/4 帧 —— 两种处理观测相反
    rej = RefWorld(policy="reject")
    out_rej = rej.late(1, 1)
    reopen_state = (ref.snapshot()["segments"][0]["state"], ref.snapshot()["segments"][0]["frames"],
                    ref.snapshot()["segments"][0]["index_state"])
    reject_state = ("已封口", 4, "已提交")
    opposite = (reopen_state == ("写入中", 5, "未提交") and out_rej["outcome"] == "reject"
                and reject_state == ("已封口", 4, "已提交")
                and reopen_state[0] != reject_state[0] and reopen_state[1] != reject_state[1]
                and reopen_state[2] != reject_state[2])
    record("对拍", "同一帧两种处理的封口状态/帧数/索引必须相反", opposite,
           f"拆开={reopen_state} vs 拒绝={reject_state}")

    # 变异牙齿：修前基线（seq 被忽略，按平路送帧；停录先开录）会多开一段，
    # 对拍必须抓到差异（即对拍检查对 buggy 实现必须“失败”）。
    _fresh_db()  # 新库模拟未修基线
    with dbmod.db() as conn:
        ring.start_rec(conn, 1)
    buggy_diffs: list[str] = []
    try:
        with dbmod.db() as conn:
            # 故意不传 seq 语义：基线里 /采集/送帧 只有 camera_id，迟到标记被忽略
            ring.push_frame(conn, 1)
        with dbmod.connect() as conn:
            buggy_snap = _real_snapshot(conn)
        expect = RefWorld(policy="reopen").snapshot()
        buggy_diffs = _cmp_snapshot(buggy_snap, expect)
        extra = [s for s in buggy_snap["segments"] if s["seq"] == 3]
        teeth = bool(buggy_diffs) and bool(extra) and buggy_snap["segments"][0]["frames"] == 4
        record("对拍", "变异牙齿：未修基线多开 seq3 段时对拍必须报警失败", teeth,
               f"抓到额外段 seq3={bool(extra)}，差异条数={len(buggy_diffs)}")
    except Exception:
        record("对拍", "变异牙齿：未修基线多开段被对拍抓到", False, traceback.format_exc()[-300:])

    # ---- 2. 虚号拒开新段（独立干净库，行数不变） ---------------------------
    _fresh_db()
    with dbmod.connect() as c:
        seg_n0 = c.execute("SELECT COUNT(*) c FROM segments").fetchone()["c"]
        idx_n0 = c.execute("SELECT COUNT(*) c FROM index_lines").fetchone()["c"]
    okp, stp, detailp = _call_real_late(dbmod, ring, 1, 99999)
    with dbmod.connect() as c:
        seg_n1 = c.execute("SELECT COUNT(*) c FROM segments").fetchone()["c"]
        idx_n1 = c.execute("SELECT COUNT(*) c FROM index_lines").fetchone()["c"]
        phantom_rows = c.execute("SELECT COUNT(*) c FROM segments WHERE seq=99999").fetchone()["c"]
    record("虚号", "不存在序号返回 404 且册上段行数不变",
           (not okp) and stp == 404 and seg_n0 == seg_n1 == 2 and idx_n0 == idx_n1 == 2 and phantom_rows == 0,
           f"status={stp} seg {seg_n0}->{seg_n1} idx {idx_n0}->{idx_n1}")

    # ---- 3. 对已覆盖的序号再送也拒绝（走真实覆盖流程造出现场） ---------------
    _fresh_db()
    with dbmod.db() as conn:
        ring.start_rec(conn, 1)
    # 前卡 6 槽：seed 占槽 0/1（seq1/2）。连送 16 帧封满 seq3..6（每段 4 帧），
    # 第 17 次分配槽位时按“覆盖最旧”盖掉 seq1 并新开 seq7。
    for _ in range(17):
        with dbmod.db() as conn:
            ring.push_frame(conn, 1)
    with dbmod.connect() as c:
        cov = c.execute("SELECT state,index_state,frames FROM segments WHERE id=1").fetchone()
        seg_total = c.execute("SELECT COUNT(*) c FROM segments").fetchone()["c"]
    okc, stc, detailc = _call_real_late(dbmod, ring, 1, 1)
    with dbmod.connect() as c:
        after = c.execute("SELECT state,index_state,frames FROM segments WHERE id=1").fetchone()
        ev_cov = c.execute("SELECT COUNT(*) c FROM late_events WHERE seq=1").fetchone()["c"]
    record("已覆盖", "覆盖流程确实把 seq1 置为已覆盖/作废",
           cov["state"] == "已覆盖" and cov["index_state"] == "作废",
           f"seq1={dict(cov)} 总段数={seg_total}")
    record("已覆盖", "对已覆盖序号再送迟到帧被 409 拒绝且状态不动",
           (not okc) and stc == 409 and after["state"] == "已覆盖"
           and after["index_state"] == "作废" and after["frames"] == 4 and ev_cov == 0,
           f"status={stc} after={dict(after)} 账本事件={ev_cov}")

    # ---- 4. 后挡旁读保全 ---------------------------------------------------
    _fresh_db()
    with dbmod.connect() as c:
        front_before = c.execute("SELECT frames,state,index_state FROM segments WHERE id=1").fetchone()
    okr, str_, _ = _call_real_late(dbmod, ring, 2, 1)  # 后挡 camera_id=2 用前挡 seq=1
    with dbmod.connect() as c:
        front_after = c.execute("SELECT frames,state,index_state FROM segments WHERE id=1").fetchone()
        rear_segs = c.execute("SELECT COUNT(*) c FROM segments WHERE camera_id=2").fetchone()["c"]
        total = c.execute("SELECT COUNT(*) c FROM segments").fetchone()["c"]
    record("后挡", "后挡用前挡序号送帧被拒（404 虚号）", (not okr) and str_ == 404, f"status={str_}")
    record("后挡", "前挡这段帧数/状态/索引原样保全",
           tuple(front_before) == tuple(front_after) == (4, "已封口", "已提交"),
           f"before={tuple(front_before)} after={tuple(front_after)}")
    record("后挡", "后挡没有因此新开段，册总行数仍为 2", rear_segs == 0 and total == 2,
           f"后挡段数={rear_segs} 总行数={total}")

    # ---- 5. 迟到半截回退（帧已加、索引未改时掐断） -------------------------
    _fresh_db()
    fault_state = {"raised": False}

    def one_shot_fault(stage: str):
        if stage == "after_frames_update" and not fault_state["raised"]:
            fault_state["raised"] = True
            raise RuntimeError("掐断：帧 UPDATE 已完成，索引 UPDATE 尚未执行")

    ring.late_fault_hook = one_shot_fault
    rollback_err = None
    try:
        with dbmod.db() as conn:
            ring.push_addressed_frame(conn, 1, 1)
    except RuntimeError as e:
        rollback_err = str(e)
    finally:
        ring.late_fault_hook = None
    with dbmod.connect() as c:
        s = c.execute("SELECT frames,state,index_state,sealed_at FROM segments WHERE id=1").fetchone()
        i = c.execute("SELECT state FROM index_lines WHERE segment_id=1").fetchone()
        ev = c.execute("SELECT COUNT(*) c FROM late_events").fetchone()["c"]
    rb_ok = (rollback_err is not None and fault_state["raised"]
             and s["frames"] == 4 and s["state"] == "已封口" and s["index_state"] == "已提交"
             and bool(s["sealed_at"]) and i["state"] == "已提交" and ev == 0)
    record("回退", "半截失败后帧数/段状态/索引/账本全部回到送出之前", rb_ok,
           f"err={rollback_err} seg={dict(s)} idx={i['state']} events={ev}")

    # ---- 6. 没有迟到帧时，平路按门槛连送仍封口并提交索引 -------------------
    _fresh_db()
    with dbmod.db() as conn:
        ring.start_rec(conn, 1)
    seals = []
    for i in range(4):
        with dbmod.db() as conn:
            r = ring.push_frame(conn, 1)
        seals.append((r["seq"], r["frames"], r["state"], r["index_state"]))
    with dbmod.connect() as c:
        seq3 = c.execute("SELECT frames,state,index_state FROM segments WHERE seq=3 AND camera_id=1").fetchone()
        idx3 = c.execute("SELECT state FROM index_lines WHERE segment_id=(SELECT id FROM segments WHERE seq=3 AND camera_id=1)").fetchone()
    record("平路封口", "不带序号连送 4 帧：新段 seq3 恰在门槛 4 封口并提交索引",
           seals[-1] == (3, 4, "已封口", "已提交") and seq3["state"] == "已封口"
           and seq3["index_state"] == "已提交" and idx3["state"] == "已提交",
           f"四次结果={seals}")

    # 6b. 拆开后的段继续送帧，会重新封口并提交（同一序号，不另开段）
    _fresh_db()
    with dbmod.db() as conn:
        ring.push_addressed_frame(conn, 1, 1)  # seq1 -> 5/写入中/未提交
    with dbmod.db() as conn:
        ring.start_rec(conn, 1)
    with dbmod.db() as conn:
        r = ring.push_frame(conn, 1)  # 5+1=6 >= 门槛 -> 重新封口
    with dbmod.connect() as c:
        s1 = c.execute("SELECT frames,state,index_state FROM segments WHERE id=1").fetchone()
        i1 = c.execute("SELECT state FROM index_lines WHERE segment_id=1").fetchone()
        n_seg = c.execute("SELECT COUNT(*) c FROM segments").fetchone()["c"]
    record("重新封口", "拆开后继续送帧：同一 seq1 重新封口并提交索引，未另开段",
           r["seq"] == 1 and r["state"] == "已封口" and r["index_state"] == "已提交"
           and s1["state"] == "已封口" and s1["index_state"] == "已提交" and i1["state"] == "已提交"
           and n_seg == 2,
           f"push={ (r['seq'],r['frames'],r['state'],r['index_state']) } db={dict(s1)} idx={i1['state']} 段数={n_seg}")

    # ---- 7. compose 起停一轮：同一库文件重开连接/重跑 seed，状态还在 -------
    path, _ = _fresh_db()
    with dbmod.db() as conn:
        ring.push_addressed_frame(conn, 1, 1)
    # 模拟容器重启：进程内连接全部随 with 关闭；这里用全新连接打开同一文件，
    # 并像 app.main 启动那样再跑一次 seed_if_empty（幂等）。
    from app.seed import seed_if_empty
    seed_if_empty()
    with dbmod.connect() as c:
        s1 = c.execute("SELECT frames,state,index_state FROM segments WHERE id=1").fetchone()
        i1 = c.execute("SELECT state FROM index_lines WHERE segment_id=1").fetchone()
        ev = c.execute("SELECT verdict,frames_after,index_after FROM late_events WHERE seq=1").fetchone()
    restart_ok = (s1["frames"] == 5 and s1["state"] == "写入中" and s1["index_state"] == "未提交"
                  and i1["state"] == "未提交" and ev is not None and ev["verdict"] == "拆开重开")
    record("持久化", "再次 up（重开库 + 幂等 seed）后这段帧数/索引/账本还在", restart_ok,
           f"seg={dict(s1)} idx={i1['state']} event={dict(ev) if ev else None} db={path}")

    # ---- 8. 浏览路径视图一致：环面/片段/索引/卡面与表对得上 ---------------
    _fresh_db()
    with dbmod.db() as conn:
        ring.push_addressed_frame(conn, 1, 1)  # seq1 拆开
    with dbmod.connect() as conn:
        face = ring.ring_face(conn, 1)
    slot0 = next(s for s in face["slots"] if s["slot_no"] == 0)
    with dbmod.db() as conn:
        from app.routers.ring import segments as seg_api, index_lines as idx_api
        from app.routers.card import cards as card_api
        seg_rows = seg_api()
        idx_rows = idx_api()
        card_rows = card_api()
    seg1_view = next(r for r in seg_rows if r["camera_id"] == 1 and r["seq"] == 1)
    idx1_view = next(r for r in idx_rows if r["segment_id"] == 1)
    card1 = next(r for r in card_rows if r["camera_id"] == 1)
    views_ok = (
        slot0["seq"] == 1 and slot0["frames"] == 5 and slot0["state"] == "写入中"
        and slot0["index_state"] == "未提交" and slot0["segment_id"] == 1
        and seg1_view["frames"] == 5 and seg1_view["state"] == "写入中"
        and seg1_view["index_state"] == "未提交"
        and idx1_view["state"] == "未提交" and idx1_view["seg_state"] == "写入中"
        and card1["sealed"] == 1 and card1["writing"] == 1 and card1["holes"] == 0
    )
    record("视图对拍", "片段册/索引/环面/卡面对拆开后的 seq1 全部一致", views_ok,
           f"环面槽0={ {k:slot0[k] for k in ('seq','frames','state','index_state')} }；"
           f"索引行={idx1_view['state']}/{idx1_view['seg_state']}；卡面 封口={card1['sealed']} 在写={card1['writing']}")

    return _summary("inprocess")


# ---------------------------------------------------------------------------
# HTTP 黑盒走查（对已运行的服务；标准库 urllib，无需第三方依赖）
# ---------------------------------------------------------------------------

def _http(method: str, base: str, path: str, body: dict | None = None):
    # 路由含中文（/api/机位 等），urllib 要求 ASCII，这里对路径/查询做百分号编码。
    parts = urlsplit(path)
    url = base.rstrip("/") + quote(parts.path, safe="/")
    if parts.query:
        url += "?" + quote(parts.query, safe="=&")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(text)
        except Exception:
            return e.code, {"detail": text}


def run_http(base: str) -> int:
    print("=" * 78)
    print(f"迟到账本 · HTTP 黑盒走查  base={base}（本单裁决=拆开重开）")
    print("=" * 78)

    st, cams = _http("GET", base, "/api/机位")
    record("HTTP", "服务与机位列表可达", st == 200 and isinstance(cams, list) and len(cams) >= 2,
           f"status={st} cameras={[c.get('name') for c in cams] if isinstance(cams, list) else cams}")

    st, segs0 = _http("GET", base, "/api/片段")
    s1 = next((s for s in segs0 if s["camera_id"] == 1 and s["seq"] == 1), None) if st == 200 else None
    n0 = len(segs0) if isinstance(segs0, list) else -1
    record("HTTP", "走查起点：前挡序号1 已封口/4帧/已提交",
           s1 is not None and s1["state"] == "已封口" and s1["frames"] == 4 and s1["index_state"] == "已提交",
           f"seq1={None if s1 is None else {k: s1[k] for k in ('frames','state','index_state')}} 片段行数={n0}")

    # 规范迟到帧
    st, r = _http("POST", base, "/api/采集/送帧", {"camera_id": 1, "seq": 1})
    late = (r or {}).get("late") or {}
    record("HTTP", "片段册点序号→采集带序号送帧：拆开重开（5帧/写入中/未提交）",
           st == 200 and r.get("frames") == 5 and r.get("state") == "写入中"
           and r.get("index_state") == "未提交" and late.get("verdict") == "拆开重开"
           and late.get("new_segment_opened") is False,
           f"status={st} resp={ {k: r.get(k) for k in ('seq','frames','state','index_state')} if isinstance(r, dict) else r }")

    st, face = _http("GET", base, "/api/环面?camera_id=1")
    slot0 = next((s for s in face.get("slots", []) if s["slot_no"] == 0), None) if st == 200 else None
    record("HTTP", "环面槽0 不再画已封口（写入中/未提交，无封印记）",
           slot0 is not None and slot0["state"] == "写入中" and slot0["index_state"] == "未提交"
           and slot0["seq"] == 1 and slot0["frames"] == 5,
           f"slot0={slot0}")

    st, idxs = _http("GET", base, "/api/索引")
    i1 = next((i for i in idxs if i["segment_id"] == 1), None) if st == 200 else None
    record("HTTP", "索引行状态回到未提交且文件状态为写入中",
           i1 is not None and i1["state"] == "未提交" and i1["seg_state"] == "写入中",
           f"idx1={None if i1 is None else {k: i1.get(k) for k in ('state','seg_state','frames')}}")

    # 虚号
    st, _ = _http("POST", base, "/api/采集/送帧", {"camera_id": 1, "seq": 99999})
    st2, segs1 = _http("GET", base, "/api/片段")
    n1 = len(segs1) if isinstance(segs1, list) else -1
    record("HTTP", "不存在序号两边拒绝（404）且片段册行数不变、不新开段",
           st == 404 and st2 == 200 and n1 == n0, f"post_status={st} 行数 {n0}->{n1}")

    # 后挡旁读（此时后挡尚无段）
    rear_st, _ = _http("POST", base, "/api/采集/送帧", {"camera_id": 2, "seq": 1})
    get_st, segs2 = _http("GET", base, "/api/片段")
    f1 = next((s for s in segs2 if s["camera_id"] == 1 and s["seq"] == 1), None)
    record("HTTP", "后挡拿前挡序号送帧被拒（404），前挡 seq1 帧数保持 5 不变",
           rear_st == 404 and get_st == 200 and f1 is not None and f1["frames"] == 5 and f1["state"] == "写入中",
           f"rear_post={rear_st} get_segments={get_st} front_seq1={None if f1 is None else (f1['frames'], f1['state'])}")

    # 已覆盖序号：在后挡（4 槽）造覆盖现场
    _http("POST", base, "/api/机位/2/开录")
    for _ in range(17):
        _http("POST", base, "/api/采集/送帧", {"camera_id": 2})
    cov_st, _ = _http("POST", base, "/api/采集/送帧", {"camera_id": 2, "seq": 1})
    get_st3, segs3 = _http("GET", base, "/api/片段")
    c2s1 = next((s for s in segs3 if s["camera_id"] == 2 and s["seq"] == 1), None)
    record("HTTP", "对已覆盖的序号再送也拒绝（409），覆盖段状态不动",
           cov_st == 409 and get_st3 == 200 and c2s1 is not None
           and c2s1["state"] == "已覆盖" and c2s1["index_state"] == "作废",
           f"post_status={cov_st} get_segments={get_st3} 后挡seq1={None if c2s1 is None else (c2s1['state'], c2s1['index_state'])}")

    # 不带序号按门槛连送：前挡先开录，连送 4 帧；拆开的 seq1 会在首帧重新封口提交，
    # 平路新段路径同样在进程内回放里被严格验证。
    _http("POST", base, "/api/机位/1/开录")
    last_seal = None
    for _ in range(4):
        st, r = _http("POST", base, "/api/采集/送帧", {"camera_id": 1})
        if st == 200 and r.get("state") == "已封口":
            last_seal = (r.get("seq"), r.get("frames"), r.get("index_state"))
    st, idxs2 = _http("GET", base, "/api/索引")
    committed = [i for i in idxs2 if i.get("state") == "已提交"]
    record("HTTP", "不带序号按门槛连送仍会封口并提交索引",
           last_seal is not None and any(i["segment_id"] == 1 and i["state"] == "已提交" for i in committed),
           f"最后一次封口={last_seal}；已提交索引行数={len(committed)}")

    # 迟到账本端点留痕
    st, ledger = _http("GET", base, "/api/迟到账本")
    record("HTTP", "/api/迟到账本 可查且含拆开重开记录",
           st == 200 and isinstance(ledger, list) and any(e.get("verdict") == "拆开重开" for e in ledger),
           f"status={st} 记录数={len(ledger) if isinstance(ledger, list) else ledger}")

    return _summary("http")


def _summary(mode: str) -> int:
    total = len(results)
    failed = [r for r in results if not r["ok"]]
    print("-" * 78)
    print(f"迟到账本复跑结果（{mode}）：{total - len(failed)}/{total} 通过"
          + (f"，失败 {len(failed)} 项" if failed else "，全部通过 ✅"))
    if failed:
        print("失败项：")
        for r in failed:
            print(f"  - [{r['group']}] {r['name']} :: {r['detail'][:200]}")
    report_dir = ROOT / "scripts" / "ledger_runs"
    report_dir.mkdir(parents=True, exist_ok=True)
    report = {"task": "reelring-20-late-frame-sealed", "mode": mode,
              "policy": "拆开重开(REOPEN)",
              "total": total, "passed": total - len(failed), "failed": len(failed),
              "results": results}
    (report_dir / f"latest-{mode}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (report_dir / "latest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="环录匣 迟到账本可复跑回放器")
    ap.add_argument("--mode", choices=["inprocess", "http"], default="inprocess")
    ap.add_argument("--base-url", default="http://127.0.0.1:12600")
    args = ap.parse_args()
    try:
        if args.mode == "http":
            return run_http(args.base_url)
        return run_inprocess()
    except Exception:
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
