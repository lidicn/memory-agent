#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人脸数据库管理（成员 tab）后端判据锁（2026-12-07）。

锁：
* get_face_features_ui 按成员列模板元数据，**不含特征 blob 本体**（只有长度）；
* 删单条 → 剩余数减少、单字段镜像刷新、版本前进；
* 删到空 → 成员不再出现在管理视图，且 ?since= 增量以 tombstone 下发；
* 清空成员 → 全部模板消失；
* 删不存在的模板 → ok=False。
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


def _member_ui(st, mid):
    for m in st.get_face_features_ui()["members"]:
        if m["member_id"] == mid:
            return m
    return None


def test_ui_lists_templates_without_blob(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "featA1")
    st.add_member_face_feature(mid, "featA2")
    ui = st.get_face_features_ui()
    assert ui["feature_count"] == 2 and ui["member_count"] == 1
    m = _member_ui(st, mid)
    assert m and m["count"] == 2
    for f in m["features"]:
        assert "feature" not in f  # 不外泄特征本体
        assert f["id"] and f["sdk_version"] and f["created_at"]
        assert int(f["feature_len"]) > 0


def test_delete_one_refreshes_mirror_and_version(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "featA1")
    st.add_member_face_feature(mid, "featA2")
    m = _member_ui(st, mid)
    fid = m["features"][0]["id"]
    v0 = st.get_face_features_ui()["version"]
    r = st.delete_member_face_feature(mid, fid)
    assert r["ok"] and r["remaining"] == 1 and r["version"] > v0
    m2 = _member_ui(st, mid)
    assert m2["count"] == 1
    # 单字段镜像仍等于剩下那条（非空）
    lib = st.get_face_lib(0)
    mem = [x for x in lib["members"] if x["member_id"] == mid][0]
    assert mem["face_feature"]


def test_delete_last_tombstones_and_drops(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "featA1")
    v0 = st.get_face_lib(0)["version"]
    fid = _member_ui(st, mid)["features"][0]["id"]
    r = st.delete_member_face_feature(mid, fid)
    assert r["ok"] and r["remaining"] == 0
    assert _member_ui(st, mid) is None  # 已无脸，管理视图不再列
    inc = st.get_face_lib(v0)
    assert mid in inc["deleted"]  # 节点侧收到 tombstone


def test_clear_member_faces(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "featA1")
    st.add_member_face_feature(mid, "featA2")
    r = st.clear_member_face_features(mid)
    assert r["ok"] and r["remaining"] == 0
    assert _member_ui(st, mid) is None
    assert st.get_face_features_ui()["feature_count"] == 0


def test_delete_missing_template_fails(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    r = st.delete_member_face_feature(mid, "mff_nope")
    assert r["ok"] is False