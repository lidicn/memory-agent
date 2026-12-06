#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""orphan 人工归属（P1-2）判据锁（2026-12-07）。

锁：
* get_face_orphans 列出 pending，**不泄漏特征 blob 本体**，只报 has_feature；
* resolve 'new' → 新建成员并写入该人脸特征，pending 移除；
* resolve 'merge' → 并入已有成员并写入特征；
* resolve 'ignore' → 只从 pending 丢弃、不建成员、不写特征；
* 不存在的 orphan → ok=False。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.store import Store  # noqa: E402


def _store(tmp_path):
    st = Store(str(tmp_path / "t.db"), tz_offset_hours=0.0)
    st.init_schema()
    return st


def test_list_orphans_no_feature_leak(tmp_path):
    st = _store(tmp_path)
    st.add_face_orphans("n1", [{"name": "X", "feature": "featX",
                                "sdk_version": "arcsoft_3.0_android"}])
    lst = st.get_face_orphans()
    assert len(lst) == 1
    o = lst[0]
    assert o["name"] == "X" and o["node_id"] == "n1"
    assert o["has_feature"] is True
    assert "feature" not in o  # 特征本体不外泄给 WebUI


def test_resolve_new_creates_member_with_feature(tmp_path):
    st = _store(tmp_path)
    st.add_face_orphans("n1", [{"name": "X", "feature": "featX",
                                "sdk_version": "arcsoft_3.0_android"}])
    r = st.resolve_face_orphan("n1", "X", "new")
    assert r["ok"] and r["action"] == "new" and r["member_id"]
    assert r["remaining"] == 0
    lib = st.get_face_lib(0)
    mem = [m for m in lib["members"] if m["member_id"] == r["member_id"]]
    assert mem and len(mem[0]["features"]) == 1
    assert st.get_face_orphans() == []


def test_resolve_merge_into_existing(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("Y")["id"]
    st.add_face_orphans("n1", [{"name": "X", "feature": "featX",
                                "sdk_version": "arcsoft_3.0_android"}])
    r = st.resolve_face_orphan("n1", "X", "merge", member_id=mid)
    assert r["ok"] and r["member_id"] == mid
    lib = st.get_face_lib(0)
    mem = [m for m in lib["members"] if m["member_id"] == mid][0]
    assert len(mem["features"]) == 1
    assert st.get_face_orphans() == []


def test_resolve_ignore_drops_without_member(tmp_path):
    st = _store(tmp_path)
    st.add_face_orphans("n1", [{"name": "X", "feature": "f"}])
    r = st.resolve_face_orphan("n1", "X", "ignore")
    assert r["ok"] and r["remaining"] == 0
    assert st.get_face_orphans() == []
    assert st.get_face_lib(0)["members"] == []  # 未建成员、未写特征


def test_resolve_missing_orphan_fails(tmp_path):
    st = _store(tmp_path)
    r = st.resolve_face_orphan("nope", "X", "new")
    assert r["ok"] is False


def test_orphan_without_feature_flag(tmp_path):
    st = _store(tmp_path)
    st.add_face_orphans("n1", [{"name": "Z"}])
    o = st.get_face_orphans()[0]
    assert o["has_feature"] is False
