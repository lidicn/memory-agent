#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""游戏类问题的路由/模板/显式参数判据锁（链主 #W18，2026-12-11）。

- `match_game_template`：「游戏时长/xbox 玩了多久」→ xbox_game_time，「玩了什么游戏」→ game_title_daily；
- `NLQueryEngine.plan`：游戏问句的 recommended_tool 非空且指向 run_analysis_template，params 带 template_id；
- 内置模板 game_title_daily 存在且用 distinct_states；
- `_distinct_states` 能从 new_state 序列里聚合游戏名；
- `get_device_usage` 有显式 include_telemetry（默认 False）。
"""
from __future__ import annotations

import inspect
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from memory_agent.insights.api import InsightService  # noqa: E402
from memory_agent.insights.nlquery import NLQueryEngine, match_game_template  # noqa: E402
from memory_agent.templates import BUILTIN_INSIGHTS, _distinct_states  # noqa: E402


class _Resolver:
    def split_room_from_query(self, room, text):
        return "", text

    def resolve_ids(self, room=None, query=None):
        return []


def _engine():
    class _Service:
        pass

    return NLQueryEngine(_Service(), _Resolver())


def test_match_game_template():
    assert match_game_template("昨天 xbox 玩了多久") == "xbox_game_time"
    assert match_game_template("最近 7 天游戏时长") == "xbox_game_time"
    assert match_game_template("昨天玩了什么游戏") == "game_title_daily"
    assert match_game_template("xbox 游戏名") == "game_title_daily"
    assert match_game_template("书房空调开了多久") == ""


def test_plan_routes_game_questions():
    eng = _engine()
    p = eng.plan("昨天 xbox 玩了多久")
    assert p.recommended_tool == "run_analysis_template"
    assert p.params.get("template_id") == "xbox_game_time"
    p2 = eng.plan("昨天玩了什么游戏")
    assert p2.recommended_tool == "run_analysis_template"
    assert p2.params.get("template_id") == "game_title_daily"


def test_builtin_game_title_template():
    by_id = {t.id: t for t in BUILTIN_INSIGHTS}
    assert "game_title_daily" in by_id
    assert "xbox_game_time" in by_id
    assert by_id["game_title_daily"].entities[0].metric == "distinct_states"


def test_distinct_states_metric():
    rows = [
        {"new_state": "GameA", "ts": "2026-12-10T14:04:23"},
        {"new_state": "unavailable", "ts": "2026-12-10T16:00:00"},
        {"new_state": "GameA", "ts": "2026-12-10T16:04:00"},
        {"new_state": "GameB", "ts": "2026-12-10T20:00:00"},
    ]

    class _Store:
        def query_events(self, *a, **k):
            return rows

    class _Ins:
        store = _Store()

    res = _distinct_states(_Ins(), "sensor.x_now_playing", "2026-12-10", "2026-12-11")
    assert set(res["distinct"]) == {"GameA", "GameB"}
    assert res["count"] == 2
    assert res["by_day"]["2026-12-10"] == ["GameA", "GameB"]


def test_include_telemetry_param():
    sig = inspect.signature(InsightService.device_usage)
    assert "include_telemetry" in sig.parameters
    assert sig.parameters["include_telemetry"].default is False
