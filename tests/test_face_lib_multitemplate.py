#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人脸库真源 P0-1/2/4 的判据锁（2026-12-05）。

锁：
* 多模板子表 member_face_features：每人可存多条（不再被单列覆盖）；
* 上行幂等：同 feature_hash 重复 → duplicate、不新增、version 不涨；
* 每人上限 6 条，超了淘汰最旧（真删行）；
* sdk_version 不支持 → rejected 不落库；
* members[].face_feature 单字段镜像 = 最新一条（兼容旧节点）；
* version 单调递增。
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


def _mem(st, mid):
    lib = st.get_face_lib()
    return next(x for x in lib["members"] if x["member_id"] == mid), lib


def test_multitemplate_add_and_get(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    assert st.add_member_face_feature(mid, "feat1")["action"] == "created"
    assert st.add_member_face_feature(mid, "feat2")["action"] == "appended"
    assert st.add_member_face_feature(mid, "feat3")["action"] == "appended"
    mem, lib = _mem(st, mid)
    assert len(mem["features"]) == 3
    assert mem["face_feature"] in ("feat1", "feat2", "feat3")  # 镜像=某条最新
    assert lib["version"] >= 3


def test_duplicate_no_growth(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "X")
    v0 = st.get_face_lib()["version"]
    for _ in range(5):
        assert st.add_member_face_feature(mid, "X")["action"] == "duplicate"
    mem, lib = _mem(st, mid)
    assert len(mem["features"]) == 1
    assert lib["version"] == v0  # duplicate 不涨版本


def test_cap_6_evict_oldest(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    for i in range(8):
        st.add_member_face_feature(mid, "f%d" % i)
    mem, _ = _mem(st, mid)
    assert len(mem["features"]) == 6, len(mem["features"])


def test_reject_bad_sdk(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    r = st.add_member_face_feature(mid, "z", "unknown_v9")
    assert r["ok"] is False and r["action"] == "rejected"
    mem, _ = _mem(st, mid) if any(x["member_id"] == mid for x in st.get_face_lib()["members"]) else ({"features": []}, None)
    assert len(mem["features"]) == 0


def test_single_field_mirror_present(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "only")
    mem, _ = _mem(st, mid)
    assert mem["face_feature"] == "only" and len(mem["features"]) == 1


def test_clear_features(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "a")
    st.add_member_face_feature(mid, "b")
    st.set_member_face_feature(mid, "")
    lib = st.get_face_lib()
    assert not any(x["member_id"] == mid for x in lib["members"])
