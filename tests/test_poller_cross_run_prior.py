#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集差分判据锁（2026-12-04）。

两件事：
1. **跨采集轮次状态延续**：每轮 `_events_from_series` 的 `prev_state` 原从 ``None`` 起、
   没接上「上一轮结束时的状态」⇒「上轮末 on → 本轮首条 off」被丢。
2. **首个有效状态也要记**：`now_playing` 这类「除游戏名外全是 unknown/unavailable(SKIP)」的
   实体，若首条因 `prev_state is None` 被跳过、后续同名又不算变化 ⇒ 永远 0 事件。
   实测 HA 有 6 个游戏名点、MA 一条没记。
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


def test_no_prior_window_records_first_and_changes():
    """不传 prior：窗口内首个有效状态 + 之后的变化都要记（now_playing 类实体的救星）。"""
    evs = _svc()._events_from_series(
        "客厅", "binary_sensor.x",
        [_rec("on", "2026-12-04T14:00:00+08:00"),
         _rec("off", "2026-12-04T14:05:00+08:00")])
    assert len(evs) == 2, evs
    assert evs[0]["new_state"] == "on" and evs[1]["old_state"] == "on" and evs[1]["new_state"] == "off"


def test_all_skip_then_value_emits_first():
    """整段 unknown/unavailable 后首个游戏名：必须记一条（修复前 0 事件）。"""
    evs = _svc()._events_from_series(
        "客厅", "sensor.now_playing",
        [_rec("unknown", "2026-12-04T14:00:00+08:00"),
         _rec("Assassin's Creed Black Flag Resynced", "2026-12-04T14:04:57+08:00")])
    assert len(evs) == 1, evs
    assert evs[0]["new_state"] == "Assassin's Creed Black Flag Resynced"


def test_same_value_twice_no_dup():
    """同名重复点不重复记。"""
    evs = _svc()._events_from_series(
        "客厅", "sensor.now_playing",
        [_rec("Game A", "2026-12-04T14:04:00+08:00"),
         _rec("Game A", "2026-12-04T14:40:00+08:00")])
    assert len(evs) == 1, evs
