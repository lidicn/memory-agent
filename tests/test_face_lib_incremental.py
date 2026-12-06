#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人脸库 P0-2/P0-3：?since= 精确增量 + 删除/清空 tombstone 的判据锁（2026-12-07）。

锁：
* since=0 → 全量下发全部有脸的成员、deleted 恒空；
* since>=日志起点 → 只回 since 之后有变更的成员（最新态）；
* 删除成员 / 清空模板 → 以 deleted(tombstone) 下发，members 里不再出现；
* 同一成员追加模板 → 增量回该成员的最新全部模板；
* 返回 version 单调前进（本次变更后的当前版本）。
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


def test_full_dump_when_since_zero(tmp_path):
    st = _store(tmp_path)
    a = st.create_member("A")["id"]
    b = st.create_member("B")["id"]
    st.add_member_face_feature(a, "fa")
    st.add_member_face_feature(b, "fb")
    lib = st.get_face_lib(0)
    ids = {m["member_id"] for m in lib["members"]}
    assert ids == {a, b}, ids
    assert lib["deleted"] == []


def test_incremental_only_changed_members(tmp_path):
    st = _store(tmp_path)
    a = st.create_member("A")["id"]
    st.add_member_face_feature(a, "fa")
    v = st.get_face_lib(0)["version"]  # 节点已同步到此版本（只有 A）
    b = st.create_member("B")["id"]
    st.add_member_face_feature(b, "fb")  # 之后新增 B
    lib = st.get_face_lib(v)
    ids = {m["member_id"] for m in lib["members"]}
    assert ids == {b}, ids  # 只回 B，不回 A
    assert lib["deleted"] == []
    assert lib["version"] > v


def test_incremental_updates_existing_member(tmp_path):
    st = _store(tmp_path)
    a = st.create_member("A")["id"]
    st.add_member_face_feature(a, "fa1")
    v = st.get_face_lib(0)["version"]
    st.add_member_face_feature(a, "fa2")  # 同一成员追加模板
    lib = st.get_face_lib(v)
    ids = {m["member_id"] for m in lib["members"]}
    assert ids == {a}, ids
    mem = lib["members"][0]
    assert len(mem["features"]) == 2  # 最新态（两条模板全给）


def test_delete_member_tombstone(tmp_path):
    st = _store(tmp_path)
    a = st.create_member("A")["id"]
    b = st.create_member("B")["id"]
    st.add_member_face_feature(a, "fa")
    st.add_member_face_feature(b, "fb")
    v = st.get_face_lib(0)["version"]  # 节点已同步 A、B
    st.delete_member(b)
    lib = st.get_face_lib(v)
    assert b in lib["deleted"], lib  # B 走 tombstone
    assert not any(m["member_id"] == b for m in lib["members"])


def test_clear_features_tombstone(tmp_path):
    st = _store(tmp_path)
    a = st.create_member("A")["id"]
    st.add_member_face_feature(a, "fa")
    v = st.get_face_lib(0)["version"]
    st.set_member_face_feature(a, "")  # 清空 A 的全部模板
    lib = st.get_face_lib(v)
    assert a in lib["deleted"], lib
    assert not any(m["member_id"] == a for m in lib["members"])
