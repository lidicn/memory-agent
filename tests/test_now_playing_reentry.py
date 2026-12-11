#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""now_playing 重入采集判据锁（链主 #W17，2026-12-11）。

锁：
* `*_now_playing` 这类实体：unknown/unavailable 也更新 prev_state，
  使「unknown/unavailable → 游戏名」与「游戏名 → 游戏名」都落事件；
* 非白名单实体（如温度 sensor）维持旧行为：SKIP 态不重置 prev，避免噪声。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.config import Config  # noqa: E402
from memory_agent.poller import CollectService  # noqa: E402


def _svc():
    svc = object.__new__(CollectService)
    svc.config = Config()
    svc._person_hint = lambda: ""
    return svc


def _rec(ts, state):
    return {"state": state, "last_changed": ts, "attributes": {}}


def test_config_default_reentry_includes_now_playing():
    assert any("now_playing" in p for p in Config().collect_reentry_entities)


def test_reentry_after_unavailable_records_event():
    svc = _svc()
    recs = [
        _rec("2026-12-10T15:56:00+00:00", "GameA"),      # 与 prev 相同，继续中
        _rec("2026-12-10T16:02:00+00:00", "unavailable"),  # 跳过但更新 prev
        _rec("2026-12-10T16:04:00+00:00", "GameA"),      # unavailable → GameA：要落
    ]
    evs = svc._events_from_series("客厅", "sensor.x_now_playing", recs, prev_state="GameA")
    assert len(evs) == 1
    assert evs[0]["old_state"] == "unavailable"
    assert evs[0]["new_state"] == "GameA"


def test_game_to_game_records_event():
    svc = _svc()
    recs = [
        _rec("2026-12-10T15:56:00+00:00", "GameA"),
        _rec("2026-12-10T17:00:00+00:00", "GameB"),
    ]
    evs = svc._events_from_series("客厅", "sensor.x_now_playing", recs, prev_state=None)
    assert [e["new_state"] for e in evs] == ["GameA", "GameB"]


def test_non_target_entity_keeps_old_skip_behavior():
    svc = _svc()
    recs = [
        _rec("2026-12-10T15:56:00+00:00", "23.5"),
        _rec("2026-12-10T16:00:00+00:00", "unavailable"),
        _rec("2026-12-10T16:04:00+00:00", "23.5"),
    ]
    evs = svc._events_from_series("客厅", "sensor.temperature", recs, prev_state=None)
    assert len(evs) == 1  # SKIP 不重置 prev：第二个 23.5 不算变化
