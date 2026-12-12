#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""faceid 在场采集 + 历史时间线判据锁（2026-12-08）。

锁：
* `_face_presence_tick`：取帧→ArcFace 命中→写 behavior_event（via=arcface、带 room/member_id），
  并受「同(房间,人)写入冷却」约束（冷却内不重复写）；
* `store.presence_history`：按人/房间返回出现时间线，跳过未识别/陌生人；
* 配置默认开启人脸在场采集且周期 ≥30s。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.config import Config  # noqa: E402
from memory_agent.store import Store  # noqa: E402


def _store(tmp_path):
    st = Store(str(tmp_path / "t.db"), tz_offset_hours=0.0)
    st.init_schema()
    return st


def test_config_face_presence_defaults():
    c = Config()
    assert c.vision_face_presence_enabled is True
    assert int(c.vision_face_presence_interval_s) >= 30
    assert int(c.vision_face_presence_write_cooldown_s) >= 0


def test_presence_history_skips_unknown_and_filters(tmp_path):
    st = _store(tmp_path)
    st.insert_behavior_event({
        "room": "客厅", "trigger": "face_presence", "server_ts": "2026-12-08T10:00:00",
        "persons": [
            {"name": "甲", "via": "arcface", "member_id": "m1", "match_confidence": 0.9},
            {"name": "未识别", "via": "vlm"},
        ],
        "count": 2,
    })
    st.insert_behavior_event({
        "room": "书房", "trigger": "edge_ai", "server_ts": "2026-12-08T11:00:00",
        "persons": [{"name": "乙", "via": "edge_ai", "member_id": "m2"}],
        "count": 1,
    })
    hist = st.presence_history()
    names = {h["name"] for h in hist}
    assert names == {"甲", "乙"}  # 未识别被跳过
    # 按人过滤
    only = st.presence_history(member="甲")
    assert len(only) == 1 and only[0]["room"] == "客厅" and only[0]["member_id"] == "m1"
    assert st.presence_history(member="丙") == []
    # 按房间过滤
    assert [h["name"] for h in st.presence_history(room="书房")] == ["乙"]


def test_face_presence_tick_writes_and_cools_down(tmp_path):
    from memory_agent.vision_service import VisionService

    st = _store(tmp_path)
    mid = st.create_member("P1")["id"]
    cfg = Config()
    cfg.vision_cameras = [{"room": "测试房", "stream": "s1", "enabled": True, "light_gate": False}]

    v = object.__new__(VisionService)
    v.config = cfg
    v.store = st
    v.face = object()
    v._face_presence_last = {}
    v.room_light_state = lambda room, cam: {"gate_on": True}
    v.fetch_frame = lambda stream, timeout=None: (b"jpeg", 10)
    v.recognize_face = lambda frame, room, min_conf=None: {
        "name": "P1", "confidence": 0.9, "node": "n1", "via": "arcface"}

    n = v._face_presence_tick()
    assert n == 1
    hist = st.presence_history(member="P1")
    assert hist and hist[0]["room"] == "测试房"
    assert hist[0]["member_id"] == mid and hist[0]["via"] == "arcface"
    # 冷却期内同一(房间,人)不重复写
    assert v._face_presence_tick() == 0


def test_face_presence_tick_skips_disabled_and_no_hit(tmp_path):
    from memory_agent.vision_service import VisionService

    st = _store(tmp_path)
    cfg = Config()
    cfg.vision_cameras = [{"room": "房A", "stream": "a", "enabled": False}]
    v = object.__new__(VisionService)
    v.config = cfg
    v.store = st
    v.face = object()
    v._face_presence_last = {}
    v.room_light_state = lambda room, cam: {"gate_on": True}
    v.fetch_frame = lambda stream, timeout=None: (b"jpeg", 10)
    v.recognize_face = lambda frame, room, min_conf=None: None
    assert v._face_presence_tick() == 0  # 摄像头禁用

    cfg.vision_cameras = [{"room": "房A", "stream": "a", "enabled": True, "light_gate": False}]
    assert v._face_presence_tick() == 0  # 未命中不写
    assert st.presence_history() == []


def test_face_presence_keeps_raw_score(tmp_path):
    """识别结果命中时也要把 raw_score/candidate 带进事件，不因 matched 与否丢分。"""
    from memory_agent.vision_service import VisionService

    st = _store(tmp_path)
    st.create_member("P1")
    cfg = Config()
    cfg.vision_cameras = [{"room": "房R", "stream": "s", "enabled": True, "light_gate": False}]
    v = object.__new__(VisionService)
    v.config = cfg
    v.store = st
    v.face = object()
    v._face_presence_last = {}
    v.room_light_state = lambda room, cam: {"gate_on": True}
    v.fetch_frame = lambda stream, timeout=None: (b"jpeg", 10)
    v.recognize_face = lambda frame, room, min_conf=None: {
        "name": "P1", "confidence": 0.9, "node": "n", "via": "arcface",
        "raw_score": 0.55, "candidate": "P1"}
    assert v._face_presence_tick() == 1
    ev = [e for e in st.list_behavior_events(limit=5) if e["room"] == "房R"][0]
    p = ev["persons"][0]
    assert p.get("raw_score") == 0.55
    assert p.get("candidate") == "P1"


def test_face_presence_skip_rooms_and_timeout(tmp_path):
    """T1：命中 skip_rooms 的房间不取帧；其余路取帧时按配置超时透传。"""
    from memory_agent.vision_service import VisionService

    st = _store(tmp_path)
    st.create_member("P1")
    cfg = Config()
    cfg.vision_face_presence_skip_rooms = ["跳过房"]
    cfg.vision_presence_fetch_timeout_s = 8.0
    cfg.vision_cameras = [
        {"room": "跳过房", "stream": "s0", "enabled": True, "light_gate": False},
        {"room": "房B", "stream": "s1", "enabled": True, "light_gate": False},
    ]
    v = object.__new__(VisionService)
    v.config = cfg
    v.store = st
    v.face = object()
    v._face_presence_last = {}
    v.room_light_state = lambda room, cam: {"gate_on": True}
    seen = []

    def _ff(stream, timeout=None):
        seen.append((stream, timeout))
        return (b"jpeg", 10)

    v.fetch_frame = _ff
    v.recognize_face = lambda frame, room, min_conf=None: {
        "name": "P1", "confidence": 0.9, "node": "n", "via": "arcface"}

    assert v._face_presence_tick() == 1          # 只 房B 写入
    assert [s for s, _t in seen] == ["s1"]        # 跳过房 完全没取帧
    assert seen[0][1] == 8.0                       # 超时按配置透传
