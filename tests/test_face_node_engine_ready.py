#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-5 / P1-1：节点上报 engine_ready，选路跳过未就绪节点（2026-12-05）。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.face_node_registry import FaceNodeRegistry  # noqa: E402


def test_skip_engine_not_ready_even_if_higher_weight():
    r = FaceNodeRegistry()
    r.register("phone-1", "phone", "http://p", engine_ready=False)
    r.register("tv-1", "tv", "http://t", engine_ready=True)
    assert r.select_node().node_id == "tv-1"


def test_all_engine_not_ready_returns_none():
    r = FaceNodeRegistry()
    r.register("a", "tv", "http://a", engine_ready=False)
    assert r.select_node() is None


def test_require_false_ignores_engine_ready():
    r = FaceNodeRegistry()
    r.register("a", "tv", "http://a", engine_ready=False)
    assert r.select_node(require_engine_ready=False).node_id == "a"


def test_list_nodes_reports_engine_and_feature():
    r = FaceNodeRegistry()
    r.register("a", "tv", "http://a", engine_ready=True,
               feature_sdk_version="arcsoft_3.0_android", feature_len=1032)
    n = r.list_nodes()[0]
    assert n["engine_ready"] is True
    assert n["feature_sdk_version"] == "arcsoft_3.0_android"
    assert n["feature_len"] == 1032


def test_reregister_updates_engine_ready():
    r = FaceNodeRegistry()
    r.register("a", "tv", "http://a", engine_ready=False)
    r.register("a", "tv", "http://a", engine_ready=True)
    assert r.select_node().node_id == "a"
