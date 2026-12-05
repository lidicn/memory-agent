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
    assert {"docker-arcface", "tv-livingroom", "phone-mix-3"} <= ids


def test_static_nodes_types_and_urls():
    c = Config()
    m = {n["node_id"]: n for n in c.face_static_nodes}
    assert m["docker-arcface"]["node_type"] == "docker"
    assert m["tv-livingroom"]["node_type"] == "tv"
    assert m["phone-mix-3"]["node_type"] == "phone"
    for n in c.face_static_nodes:
        assert n.get("url", "").startswith("http://")
