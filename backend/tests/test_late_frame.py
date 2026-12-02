# -*- coding: utf-8 -*-
"""reelring-20-late-frame-sealed 迟到帧（拆开重开）回归测试。

运行：
  /tmp/rr-venv/bin/python -m pytest /workspace/backend/tests -q
或在 backend 目录：python -m pytest tests -q
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

# 导入 app.main 前给一个引导库；每个用例的 fresh_db fixture 会把连接目标切到独立临时库。
os.environ.setdefault("REELRING_DB", "/tmp/rr-pytest-bootstrap.db")

import app.db as dbmod  # noqa: E402
import app.config as cfg  # noqa: E402
from app.seed import seed_if_empty  # noqa: E402
from app.services import ring  # noqa: E402


@pytest.fixture()
def fresh_db(tmp_path):
    db_path = tmp_path / "reelring.db"
    dbmod.DB_PATH = db_path
    cfg.DB_PATH = db_path
    seed_if_empty()
    ring.late_fault_hook = None
    yield db_path
    ring.late_fault_hook = None


def _late(camera_id: int, seq: int):
    with dbmod.db() as conn:
        return ring.push_addressed_frame(conn, camera_id, seq)


def _scalar(sql: str, args=()):
    with dbmod.connect() as conn:
        return conn.execute(sql, args).fetchone()


# ---------------------------------------------------------------- 拆开重开主路径

def test_canonical_late_frame_reopens_sealed_segment(fresh_db):
    seg = _late(1, 1)
    assert seg["seq"] == 1
    assert seg["frames"] == 5
    assert seg["state"] == "写入中"
    assert seg["index_state"] == "未提交"
    assert seg["sealed_at"] is None
    assert seg["late"]["verdict"] == "拆开重开"
    assert seg["late"]["frames_before"] == 4
    assert seg["late"]["frames_after"] == 5
    assert seg["late"]["new_segment_opened"] is False

    row = _scalar("SELECT frames,state,index_state,sealed_at FROM segments WHERE id=1")
    assert tuple(row) == (5, "写入中", "未提交", None)
    idx = _scalar("SELECT state FROM index_lines WHERE segment_id=1")
    assert idx["state"] == "未提交"
    ev = _scalar("SELECT verdict,frames_before,frames_after,index_before,index_after FROM late_events WHERE seq=1")
    assert tuple(ev) == ("拆开重开", 4, 5, "已提交", "未提交")
    # 没有多开段
    assert _scalar("SELECT COUNT(*) c FROM segments")["c"] == 2


def test_ring_face_no_longer_shows_sealed(fresh_db):
    _late(1, 1)
    with dbmod.db() as conn:
        face = ring.ring_face(conn, 1)
    slot0 = next(s for s in face["slots"] if s["slot_no"] == 0)
    assert slot0["seq"] == 1
    assert slot0["state"] == "写入中"
    assert slot0["index_state"] == "未提交"
    # 未被拆开的 seq2 仍是已封口/已提交
    slot1 = next(s for s in face["slots"] if s["slot_no"] == 1)
    assert slot1["seq"] == 2 and slot1["state"] == "已封口" and slot1["index_state"] == "已提交"


# ---------------------------------------------------------------- 虚号拒开新段

def test_phantom_seq_rejected_without_new_segment(fresh_db):
    with pytest.raises(HTTPException) as ei:
        _late(1, 99999)
    assert ei.value.status_code == 404
    assert "不存在" in ei.value.detail
    assert _scalar("SELECT COUNT(*) c FROM segments")["c"] == 2
    assert _scalar("SELECT COUNT(*) c FROM index_lines")["c"] == 2
    assert _scalar("SELECT COUNT(*) c FROM late_events")["c"] == 0


# ---------------------------------------------------------------- 后挡旁读保全

def test_rear_camera_using_front_seq_is_isolated(fresh_db):
    with pytest.raises(HTTPException) as ei:
        _late(2, 1)
    assert ei.value.status_code == 404  # 后挡册上没有序号 1
    front = _scalar("SELECT frames,state,index_state FROM segments WHERE id=1")
    assert tuple(front) == (4, "已封口", "已提交")
    assert _scalar("SELECT COUNT(*) c FROM segments WHERE camera_id=2")["c"] == 0
    assert _scalar("SELECT COUNT(*) c FROM segments")["c"] == 2


# ---------------------------------------------------------------- 已覆盖拒绝

def test_covered_seq_rejected_and_unchanged(fresh_db):
    with dbmod.db() as conn:
        ring.start_rec(conn, 1)
    # 封满 seq3..6（16 帧），第 17 次送帧按覆盖最旧盖掉 seq1 并新开 seq7
    for _ in range(17):
        with dbmod.db() as conn:
            ring.push_frame(conn, 1)
    cov = _scalar("SELECT state,index_state,frames FROM segments WHERE id=1")
    assert tuple(cov) == ("已覆盖", "作废", 4)

    with pytest.raises(HTTPException) as ei:
        _late(1, 1)
    assert ei.value.status_code == 409
    after = _scalar("SELECT state,index_state,frames FROM segments WHERE id=1")
    assert tuple(after) == ("已覆盖", "作废", 4)
    assert _scalar("SELECT COUNT(*) c FROM late_events WHERE seq=1")["c"] == 0


# ---------------------------------------------------------------- 半截回退

def test_fault_between_frames_and_index_rolls_back(fresh_db):
    def hook(stage):
        if stage == "after_frames_update":
            raise RuntimeError("模拟帧已加、索引未改时进程被掐断")

    ring.late_fault_hook = hook
    with pytest.raises(RuntimeError):
        with dbmod.db() as conn:
            ring.push_addressed_frame(conn, 1, 1)

    seg = _scalar("SELECT frames,state,index_state,sealed_at FROM segments WHERE id=1")
    assert seg["frames"] == 4
    assert seg["state"] == "已封口"
    assert seg["index_state"] == "已提交"
    assert seg["sealed_at"] == "2026-12-01T01:04:00Z"
    assert _scalar("SELECT state FROM index_lines WHERE segment_id=1")["state"] == "已提交"
    assert _scalar("SELECT COUNT(*) c FROM late_events")["c"] == 0


# ---------------------------------------------------------------- 平路回归与重新封口

def test_plain_four_frames_seal_new_segment_at_threshold(fresh_db):
    with dbmod.db() as conn:
        ring.start_rec(conn, 1)
    results = []
    for _ in range(4):
        with dbmod.db() as conn:
            results.append(ring.push_frame(conn, 1))
    assert [(r["seq"], r["frames"], r["state"], r["index_state"]) for r in results] == [
        (3, 1, "写入中", "未提交"),
        (3, 2, "写入中", "未提交"),
        (3, 3, "写入中", "未提交"),
        (3, 4, "已封口", "已提交"),
    ]


def test_reopened_segment_reseals_on_next_frames_same_seq(fresh_db):
    _late(1, 1)  # seq1: 4 -> 5, 拆开
    with dbmod.db() as conn:
        ring.start_rec(conn, 1)
    with dbmod.db() as conn:
        r = ring.push_frame(conn, 1)  # 5 -> 6 >= 门槛
    assert r["id"] == 1 and r["seq"] == 1
    assert (r["frames"], r["state"], r["index_state"]) == (6, "已封口", "已提交")
    assert _scalar("SELECT state FROM index_lines WHERE segment_id=1")["state"] == "已提交"
    assert _scalar("SELECT COUNT(*) c FROM segments")["c"] == 2  # 没有另开段


# ---------------------------------------------------------------- 重启持久化

def test_reopen_survives_reopen_of_db_file(fresh_db):
    _late(1, 1)
    # 模拟 compose 起停：新连接打开同一文件，并像启动时一样幂等 seed
    seed_if_empty()
    row = _scalar("SELECT frames,state,index_state FROM segments WHERE id=1")
    assert tuple(row) == (5, "写入中", "未提交")
    ev = _scalar("SELECT verdict FROM late_events WHERE seq=1")
    assert ev["verdict"] == "拆开重开"


# ---------------------------------------------------------------- HTTP 路由层

def test_api_push_addressed_and_ledger(fresh_db):
    from app.main import app

    client = TestClient(app)
    r = client.post("/api/采集/送帧", json={"camera_id": 1, "seq": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["frames"] == 5 and body["state"] == "写入中"
    assert body["late"]["verdict"] == "拆开重开"

    r = client.get("/api/迟到账本")
    assert r.status_code == 200
    ledger = r.json()
    assert any(e["verdict"] == "拆开重开" and e["seq"] == 1 for e in ledger)

    r = client.post("/api/采集/送帧", json={"camera_id": 1, "seq": 99999})
    assert r.status_code == 404
    assert client.get("/api/片段").json().__len__() == 2


def test_api_push_without_seq_still_works_after_start(fresh_db):
    from app.main import app

    client = TestClient(app)
    assert client.post("/api/机位/1/开录").status_code == 200
    r = client.post("/api/采集/送帧", json={"camera_id": 1})
    assert r.status_code == 200
    assert r.json()["seq"] == 3 and r.json()["frames"] == 1
