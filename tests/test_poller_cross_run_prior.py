#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集跨轮次状态延续的判据锁（2026-12-04）。

根因：`CollectService._events_from_series` 每轮差分的 `prev_state` 原先从 ``None`` 起，
没把「上一轮结束时的状态」续上 ⇒ 「上轮末 on → 本轮首条 off」这种跨轮次变化被丢。
实测后果：xbox `in_game` 漏掉一次 on→off、`now_playing` 漏掉游戏名。

锁：给 `prev_state`/`prev_attrs` 时，本轮首条与 prior 不同就补一条事件；不给时保持旧行为。
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.poller import CollectService  # noqa: E402


def _svc():
    obj = object.__new__(CollectService)
    obj.config = SimpleNamespace(tz_offset_hours=8)
    return obj


def _rec(state, ts):
    return {"state": state, "last_changed": ts, "attributes": {}}


def test_cross_run_prior_emits_transition():
    """上轮末 on → 本轮首条 off：补出 on→off（修复前会漏）。"""
    evs = _svc()._events_from_series(
        "客厅", "binary_sensor.x", [_rec("off", "2026-12-04T14:00:00+08:00")],
        prev_state="on", prev_attrs={})
    assert len(evs) == 1, evs
    assert evs[0]["old_state"] == "on" and evs[0]["new_state"] == "off"


def test_prior_same_as_first_no_spurious_event():
    """prior 与本轮首条相同（状态延续）：⛔ 多记。"""
    evs = _svc()._events_from_series(
        "客厅", "binary_sensor.x", [_rec("on", "2026-12-04T14:00:00+08:00")],
        prev_state="on")
    assert evs == [], evs


def test_no_prior_keeps_old_behavior():
    """不传 prior：本窗口内自比，仍记窗口内的 on→off。"""
    evs = _svc()._events_from_series(
        "客厅", "binary_sensor.x",
        [_rec("on", "2026-12-04T14:00:00+08:00"),
         _rec("off", "2026-12-04T14:05:00+08:00")])
    assert len(evs) == 1, evs
    assert evs[0]["old_state"] == "on" and evs[0]["new_state"] == "off"


def test_prior_unavailable_then_on_counts():
    """prior 是 unavailable（SKIP_STATES），本轮首条 on 也应记一条（状态由不可用转可用）。"""
    evs = _svc()._events_from_series(
        "客厅", "sensor.now_playing", [_rec("Some Game", "2026-12-04T14:04:00+08:00")],
        prev_state="unavailable")
    assert len(evs) == 1 and evs[0]["new_state"] == "Some Game"
