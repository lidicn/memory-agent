#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ArcFace 节点化拓扑锁（2026-12-04 出资人定：docker 主节点、电视副节点）。

只锁「节点池选路」这层纯逻辑（不碰网络/容器）：
* docker 版权重最高（主节点），电视端次之（副节点）；
* 同时在线时选 docker；docker 不在线/未注册时回落电视。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.face_node_registry import (  # noqa: E402
    FaceNodeRegistry,
    _NODE_WEIGHTS,
)


def test_docker_is_primary_highest_weight():
    assert _NODE_WEIGHTS["docker"] > _NODE_WEIGHTS["tv"], "docker 必须比电视端权重高（主节点）"
    assert _NODE_WEIGHTS["docker"] > _NODE_WEIGHTS.get("phone", 0)
    assert max(_NODE_WEIGHTS, key=_NODE_WEIGHTS.get) == "docker", "docker 应是权重最高的主节点"


def test_select_prefers_docker_over_tv_when_both_online():
    reg = FaceNodeRegistry()
    reg.register("docker-arcface", "docker", "http://192.168.2.200:18081")
    reg.register("tv-客厅", "tv", "http://192.168.2.200:9999")
    node = reg.select_node()
    assert node is not None and node.node_id == "docker-arcface"


def test_falls_back_to_tv_when_docker_absent():
    reg = FaceNodeRegistry()
    reg.register("tv-客厅", "tv", "http://192.168.2.200:9999")
    node = reg.select_node()
    assert node is not None and node.node_id == "tv-客厅"


def test_room_preference_still_works_among_same_weight():
    """同房优先只在同权重内部生效，⛔ 越过主节点高权重。"""
    reg = FaceNodeRegistry()
    reg.register("docker-arcface", "docker", "http://h:1", room="")
    reg.register("tv-书房", "tv", "http://h:2", room="书房")
    # docker 权重 200 > tv 20，即便 tv 同房，仍选 docker（主节点）
    assert reg.select_node(room="书房").node_id == "docker-arcface"


def test_same_weight_prefers_same_room():
    """同为电视副节点（同权重）时，仍按「同房间」优先。"""
    reg = FaceNodeRegistry()
    reg.register("tv-客厅", "tv", "http://h:1", room="客厅")
    reg.register("tv-书房", "tv", "http://h:2", room="书房")
    assert reg.select_node(room="书房").node_id == "tv-书房"
