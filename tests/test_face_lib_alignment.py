#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多模板与分数口径对齐的判据锁（2026-12-10，按端侧请求）。

锁：
* `/api/face/node/lib` 每人带 `templates_count`/`feature_len`，模板带 `image_id`；
* 重复特征上传 → `already_exists=True`、不新增版本、模板数不涨；
* 每人不超 6 条；
* 心跳阈值：全局默认 + 按节点覆盖，非法覆盖回落全局。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.api.face_routes import _resolve_match_threshold  # noqa: E402
from memory_agent.config import Config  # noqa: E402
from memory_agent.store import Store  # noqa: E402


def _store(tmp_path):
    st = Store(str(tmp_path / "t.db"), tz_offset_hours=0.0)
    st.init_schema()
    return st


def _member(lib, mid):
    return next(m for m in lib["members"] if m["member_id"] == mid)


def test_lib_templates_count_and_image_id(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "feat1", image_id="img-1")
    st.add_member_face_feature(mid, "feat2", image_id="img-2")
    m = _member(st.get_face_lib(0), mid)
    assert m["templates_count"] == 2
    assert m["feature_len"] == 1032
    assert {f["image_id"] for f in m["features"]} == {"img-1", "img-2"}


def test_duplicate_already_exists_no_version_growth(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    st.add_member_face_feature(mid, "same-feature")
    v0 = st.get_face_lib(0)["version"]
    r = st.add_member_face_feature(mid, "same-feature", image_id="another-image")
    assert r["action"] == "duplicate"
    assert r["already_exists"] is True
    assert st.get_face_lib(0)["version"] == v0
    m = _member(st.get_face_lib(0), mid)
    assert m["templates_count"] == 1  # 同特征只一条，image_id 不新增


def test_lib_never_exceeds_six_templates(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("A")["id"]
    for i in range(8):
        st.add_member_face_feature(mid, "f%d" % i, image_id="img-%d" % i)
    m = _member(st.get_face_lib(0), mid)
    assert m["templates_count"] == 6
    assert len(m["features"]) == 6


def test_match_threshold_default_and_override():
    c = Config()
    assert _resolve_match_threshold(c, "docker200") == 0.8
    c.face_match_threshold = 0.85
    assert _resolve_match_threshold(c, "any") == 0.85
    c.face_node_thresholds = [{"node_id": "tv-livingroom", "threshold": 0.9}]
    assert _resolve_match_threshold(c, "tv-livingroom") == 0.9
    assert _resolve_match_threshold(c, "docker200") == 0.85
    c.face_node_thresholds = [{"node_id": "bad", "threshold": "oops"}]
    assert _resolve_match_threshold(c, "bad") == 0.85  # 非法覆盖不改全局


def test_phone_is_fallback_below_tv():
    from memory_agent.face_node_registry import _NODE_WEIGHTS

    assert _NODE_WEIGHTS["tv"] > _NODE_WEIGHTS["phone"], "电视副节点应高于手机兜底"
    assert _NODE_WEIGHTS["phone"] <= _NODE_WEIGHTS["default"]
