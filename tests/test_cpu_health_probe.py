#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CPU 排查辅助件判据锁（2026-12-11）。

- collect_thread_stacks：能采到本进程线程 python 栈（免装 py-spy 定位 CPU 占用线程）；
- _require_device_ready：DB 未 ready 时设备端点返回 503（修启动期 no such table 500）。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import memory_agent.startup_health as sh  # noqa: E402
from memory_agent.api.debug_routes import collect_thread_stacks  # noqa: E402
from memory_agent.api.face_routes import _require_device_ready  # noqa: E402


def test_collect_thread_stacks():
    d = collect_thread_stacks(limit=5)
    assert d["count"] >= 1
    assert all("stack" in t and isinstance(t["stack"], list) for t in d["threads"])


def test_device_ready_gate():
    orig = sh.get_state()
    try:
        sh.set_state("db_check")
        r = _require_device_ready()
        assert r is not None and getattr(r, "status_code", None) == 503
        sh.set_state("ready")
        assert _require_device_ready() is None
    finally:
        sh.set_state(orig)
