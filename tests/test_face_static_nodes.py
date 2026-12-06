#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态人脸节点清单（MA 自愈补池）判据锁（2026-12-05）。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.config import Config  # noqa: E402


def test_static_nodes_default_has_three():
    c = Config()
    ids = {n.get("node_id") for n in c.face_static_nodes}
    assert {"docker200", "tv-livingroom", "phone-mix-3"} <= ids


def test_static_nodes_types_and_urls():
    c = Config()
    m = {n["node_id"]: n for n in c.face_static_nodes}
    assert m["docker200"]["node_type"] == "docker"
    assert m["tv-livingroom"]["node_type"] == "tv"
    assert m["phone-mix-3"]["node_type"] == "phone"
    for n in c.face_static_nodes:
        assert n.get("url", "").startswith("http://")


def test_face_node_timeout_default_tolerant():
    """节点识别超时默认须够宽（≥8s），避免重启后 docker200 冷首帧 >3s 判降级。"""
    c = Config()
    assert float(c.face_node_timeout_s) >= 8.0


def test_has_online_url_dedup():
    """同 url 已有 app 自注册在线节点时，静态兜底应判「已覆盖」跳过（防重复节点）。"""
    from memory_agent.face_node_registry import FaceNodeRegistry

    reg = FaceNodeRegistry()
    reg.register("phone-mix-3-6f1276fb", "phone", "http://192.168.2.144:8080")
    # app 已自注册该 url → 静态 phone-mix-3 应判「同 url 已在线」
    assert reg.has_online_url("http://192.168.2.144:8080", "phone-mix-3") is True
    # 排除自身时不算（静态节点自己刷新不受阻）
    assert reg.has_online_url("http://192.168.2.144:8080", "phone-mix-3-6f1276fb") is False
    # 不同 url 不算
    assert reg.has_online_url("http://192.168.2.200:18080", "phone-mix-3") is False

