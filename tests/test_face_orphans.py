#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""orphan 上报（节点本地有、MA 无）落 pending 的判据锁（2026-12-07）。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.store import Store  # noqa: E402


def _store(tmp_path):
    st = Store(str(tmp_path / "t.db"), tz_offset_hours=0.0)
    st.init_schema()
    return st


def _pending(st):
    conn = sqlite3.connect(str(st.db_path))
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='face_orphans'").fetchone()
    finally:
        conn.close()
    return json.loads(row[0]) if row and row[0] else []


def test_orphans_land_pending_not_auto_create(tmp_path):
    st = _store(tmp_path)
    n = st.add_face_orphans("phone-x", [{"name": "Kevin", "feature": "f1", "sdk_version": "arcsoft_3.0_android"}])
    assert n == 1
    pend = _pending(st)
    assert any(o["name"] == "Kevin" and o["node_id"] == "phone-x" for o in pend)
    # 不自动建成员
    assert not any(m.get("name") == "Kevin" for m in st.list_members())


def test_orphans_dedup_by_node_and_name(tmp_path):
    st = _store(tmp_path)
    st.add_face_orphans("phone-x", [{"name": "Kevin"}])
    n = st.add_face_orphans("phone-x", [{"name": "Kevin"}, {"name": "Others"}])
    assert n == 2
