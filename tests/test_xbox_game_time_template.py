#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Xbox「真游戏时长」模板（in_game 判据）的判据锁。

背景（2026-12-02，出资人新增 Xbox HA 集成）：客厅 GoluckyJupiter1 共 20 个实体，
其中 ``binary_sensor.*_in_game`` 是**设备自报「正在游戏」**。此前 `xbox_daily_usage`
只能按 HDMI 3 输入「在位」算（待机/桌面/看片都算），实测单日 21h19m、占用 88.8% 明显
不是游戏时长。本文件锁住新增的 `xbox_game_time` 模板：

* 判据形状正确：state=on、metric=duration，最终走 `_usage_one` 且 ``allow_on == {"on"}``；
* **变异**：把 value 改成 off ⇒ ``allow_on`` 变 ``{"off"}``，证明该字段真被消费而不是摆设；
* 端到端 summary_text 带「Xbox 实际游戏」+ 时长（用桩算力，不碰库）；
* `is_device_on` 对 on/off 的判断；
* 实体**未采集/无数据**时 `check_executable` 显式拦下（missing），⛔ 静默返回 0。
"""
from __future__ import annotations

import os
import sys
from dataclasses import replace

import pytest

_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
if _SRC not in sys.path:
    sys.path.insert(0, os.path.abspath(_SRC))

from memory_agent import template_validate  # noqa: E402
from memory_agent.insights.utils import is_device_on  # noqa: E402
from memory_agent.templates import (  # noqa: E402
    BUILTIN_INSIGHTS,
    _compute_entity,
    run_template,
)

XBOX_IN_GAME = "binary_sensor.ke_ting_goluckyjupiter1_in_game"


def _tpl():
    for t in BUILTIN_INSIGHTS:
        if t.id == "xbox_game_time":
            return t
    raise AssertionError("内置模板 xbox_game_time 不在 BUILTIN_INSIGHTS 里")


# ─────────────────────────── 模板定义 ───────────────────────────

def test_builtin_template_present_and_shape():
    tpl = _tpl()
    assert tpl.category == "media"
    assert tpl.entities, "模板没有任何实体条件"
    eq = tpl.entities[0]
    assert eq.entity_id == XBOX_IN_GAME
    assert eq.attribute == "state"
    assert eq.pattern == "equals"
    assert eq.value == "on", "真游戏判据必须是 in_game == on"
    assert eq.metric == "duration"
    # 与「HDMI 3 在位」模板分开，且解读里指向它，避免两个口径混用
    assert "xbox_daily_usage" in tpl.interpretation


# ─────────────────────────── 判据接线（含变异） ───────────────────────────

class _CapturingIns:
    def __init__(self):
        self.calls = []

    def _usage_one(self, entity_id, start_iso, end_iso, allow_on, debounce,
                   include_timeline, time_range=""):
        self.calls.append({"entity_id": entity_id, "allow_on": allow_on})
        return {
            "entity_id": entity_id,
            "total_on_human": "2小时",
            "total_seconds": 7200,
            "sessions": 1,
            "daily_average_human": "2小时",
            "timeline": [],
        }


def test_state_on_routes_to_usage_one_with_allow_on():
    eq = _tpl().entities[0]
    ins = _CapturingIns()
    res = _compute_entity(None, ins, eq, "duration", eq.entity_id,
                          "2026-12-01T00:00:00", "2026-12-02T00:00:00", False)
    assert ins.calls and ins.calls[0]["allow_on"] == {"on"}
    assert ins.calls[0]["entity_id"] == XBOX_IN_GAME
    assert res["total_seconds"] == 7200


def test_mutation_value_off_changes_allow_on():
    """变异：把判据值改成 off ⇒ allow_on 必须跟着变，证明 value 真被消费。"""
    eq = _tpl().entities[0]
    eq_off = replace(eq, value="off")
    ins = _CapturingIns()
    _compute_entity(None, ins, eq_off, "duration", eq_off.entity_id,
                    "2026-12-01T00:00:00", "2026-12-02T00:00:00", False)
    assert ins.calls[0]["allow_on"] == {"off"}
    assert ins.calls[0]["allow_on"] != {"on"}


# ─────────────────────────── 端到端（桩算力） ───────────────────────────

class _FakeInsights:
    def resolve_range(self, days=7, start="", end=""):
        return "2026-12-01T00:00:00+08:00", "2026-12-02T00:00:00+08:00", {
            "start": "2026-12-01T00:00:00", "end": "2026-12-02T00:00:00",
            "days": days, "timezone": "UTC+8", "label": "2026-12-01",
        }

    def name_map(self):
        return {}

    def _fallback_name(self, eid):
        return eid

    def _usage_one(self, entity_id, start_iso, end_iso, allow_on, debounce,
                   include_timeline, time_range=""):
        return {
            "entity_id": entity_id,
            "total_on_human": "2小时",
            "total_seconds": 7200,
            "sessions": 1,
            "daily_average_human": "2小时",
            "timeline": [],
        }


class _FakeTemplates:
    def __init__(self, tpl):
        self._tpl = tpl

    def get(self, template_id):
        return self._tpl if self._tpl.id == template_id else None

    def is_builtin(self, template_id):
        return True


class _FakeRT:
    def __init__(self, tpl):
        self.templates = _FakeTemplates(tpl)
        self.insights = _FakeInsights()
        self.identity = None


def test_run_template_summary_mentions_game():
    out = run_template(_FakeRT(_tpl()), "xbox_game_time", days=1)
    assert out["ok"] is True
    assert "Xbox 实际游戏" in out["summary_text"]
    assert "2小时" in out["summary_text"]
    assert out["template"]["id"] == "xbox_game_time"


# ─────────────────────────── on/off 语义 ───────────────────────────

@pytest.mark.parametrize("state,expected", [
    ("on", True), ("ON", True), ("off", False), ("unavailable", False), ("", False),
])
def test_is_device_on_with_allow_on(state, expected):
    assert is_device_on(state, {"on"}) is expected


# ─────────────────────────── 未采集/无数据 ⇒ 显式拦，不静默 0 ───────────────────────────

class _Cfg:
    def __init__(self, data_dir):
        self.data_dir = str(data_dir)


class _EmptyStore:
    def get_device_health(self, ref):
        return None

    def entity_last_seen(self, refs):
        return {}


class _ValidateRT:
    def __init__(self, tpl, data_dir):
        self.templates = _FakeTemplates(tpl)
        self.identity = None
        self.store = _EmptyStore()
        self.config = _Cfg(data_dir)


def test_uncollected_entity_blocks_executable(tmp_path):
    """实体没进采集/库中无记录 ⇒ 校验为 missing、执行被硬阻止（⛔ 静默返回 0）。"""
    rt = _ValidateRT(_tpl(), tmp_path)
    # 未校验：放行但带 unchecked 提示
    pre = template_validate.check_executable(rt, "xbox_game_time")
    assert pre["allowed"] is True and pre["status"] == "unchecked"

    result = template_validate.validate_template(rt, _tpl())
    assert result["status"] == "missing", result

    post = template_validate.check_executable(rt, "xbox_game_time")
    assert post["allowed"] is False
    assert post["status"] == "missing"
