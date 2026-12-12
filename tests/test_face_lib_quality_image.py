"""P1 人脸三件套（图+特征+quality）：入库持久化、下行带 quality/image_sha256、裁剪图落盘/内联。

对应《定论-MA-人脸库归属与注册原图-20261212》。
"""
from __future__ import annotations

import base64
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.store import Store  # noqa: E402


def _store(tmp_path):
    st = Store(str(tmp_path / "t.db"), tz_offset_hours=0.0)
    st.init_schema()
    return st


def test_quality_image_sha_persist_and_downlink(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("P1")["id"]
    sha = "a" * 64
    r = st.add_member_face_feature(
        mid, "FEAT1", "arcsoft_3.0_android", "tv-livingroom", "imgref", 0.87, sha)
    assert r["ok"] and r["action"] in ("created", "appended")
    lib = st.get_face_lib()
    m = [x for x in lib["members"] if x["member_id"] == mid][0]
    it = m["features"][0]
    assert abs(float(it["quality"]) - 0.87) < 1e-6
    assert it["image_sha256"] == sha
    assert it["image_id"] == "imgref"  # 旧引用字段保留


def test_quality_optional_and_clamped(tmp_path):
    st = _store(tmp_path)
    mid = st.create_member("P2")["id"]
    # 不带 quality/图：默认 NULL / ''
    assert st.add_member_face_feature(mid, "FEAT2")["ok"]
    feats = [x for x in st.get_face_lib()["members"] if x["member_id"] == mid][0]["features"]
    f2 = [f for f in feats if f["feature"] == "FEAT2"][0]
    assert f2["quality"] is None and f2["image_sha256"] == ""
    # 越界 quality 夹到 [0,1]
    st.add_member_face_feature(mid, "FEAT3", quality=9.9, image_sha256="b" * 64)
    feats = [x for x in st.get_face_lib()["members"] if x["member_id"] == mid][0]["features"]
    q3 = [f for f in feats if f["feature"] == "FEAT3"][0]["quality"]
    assert abs(float(q3) - 1.0) < 1e-6


def test_save_and_attach_image(tmp_path):
    from memory_agent.api.face_routes import _attach_face_images, _save_face_image

    class _Cfg:
        data_dir = str(tmp_path)

    class _Rt:
        config = _Cfg()

    rt = _Rt()
    raw = b"\xff\xd8\xff\xe0TESTJPEGBYTES"
    b64 = base64.b64encode(raw).decode()
    sha = _save_face_image(rt, b64)
    assert sha and os.path.exists(os.path.join(str(tmp_path), "face_images", sha + ".jpg"))
    # 去重：同字节再存 sha 不变、文件不重写
    assert _save_face_image(rt, b64) == sha
    # 下行内联 image_b64
    res = {"members": [{"features": [{"image_sha256": sha}]}]}
    _attach_face_images(rt, res)
    assert res["members"][0]["features"][0]["image_b64"] == b64
