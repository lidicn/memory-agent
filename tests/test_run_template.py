"""run_analysis_template 引擎测试。

不依赖真实数据库 / LLM：用桩 rt 模拟 runtime，验证
- 模板模型（metric/default_days/interpretation）序列化往返
- run_template 按 metric 正确分发到对应算力并返回结构化结果
- _build_summary 对四种 metric 的解读话术
- run_analysis_template 已在 MCP 注册、route_question 指向 plan_question
"""

import os
import sys

import pytest

_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
if _SRC not in sys.path:
    sys.path.insert(0, os.path.abspath(_SRC))

from memory_agent.templates import (  # noqa: E402
    BehaviorInsight,
    EntityQuery,
    run_template,
)


# ── 桩 ─────────────────────────────────────────────────────────────────────

class _FakeInsights:
    """模拟 InsightService 的算力方法，返回固定结构，便于断言分发逻辑。"""

    def resolve_range(self, days=7, start="", end=""):
        return "2026-08-01T00:00:00", "2026-08-08T00:00:00", {
            "start": "2026-08-01T00:00:00",
            "end": "2026-08-08T00:00:00",
            "days": 7,
            "timezone": "UTC+8",
        }

    def name_map(self):
        return {}

    def _fallback_name(self, eid):
        return eid

    def _usage_one(self, entity_id, start_iso, end_iso, allow_on, debounce, include_timeline, time_range=""):
        return {
            "entity_id": entity_id,
            "total_on_human": "1小时",
            "sessions": 2,
            "daily_average_human": "0.5小时",
            "total_seconds": 3600,
            "timeline": [{"ts": start_iso}] if include_timeline else [],
        }

    def _usage_by_attr(self, entity_id, attribute, value, pattern, start_iso, end_iso, debounce=60, include_timeline=True, time_range=""):
        return {
            "entity_id": entity_id,
            "attribute": attribute,
            "value": value,
            "total_on_human": "30分钟",
            "sessions": 1,
            "daily_average_human": "30分钟",
            "total_seconds": 1800,
            "timeline": [{"ts": start_iso}] if include_timeline else [],
        }

    def _count_by_filter(self, entity_id, attribute, value, pattern, start_iso, end_iso):
        return {
            "entity_id": entity_id,
            "attribute": attribute,
            "value": value,
            "match_count": 5,
            "by_day_count": {"2026-08-05": 3, "2026-08-06": 2},
        }

    def _numeric_sum(self, rt, ins, eq, start_iso, end_iso):
        return {
            "entity_id": eq.entity_id,
            "unit": "L",
            "liters": 12.5,
            "count": 3,
            "total_value": 12.5,
            "by_day_value": {"2026-08-05": 6.0, "2026-08-06": 6.5},
        }


class _FakeTemplates:
    def __init__(self, tpl):
        self._tpl = tpl

    def get(self, template_id):
        return self._tpl if self._tpl.id == template_id else None

    def list_all(self):
        return [self._tpl]


class _FakeRT:
    def __init__(self, tpl):
        self.templates = _FakeTemplates(tpl)
        self.insights = _FakeInsights()


def _tpl(metric, attribute="", value="", pattern="exact", interpretation=""):
    return BehaviorInsight(
        id="tpl_x",
        name="测试模板",
        description="desc",
        category="media",
        entities=[EntityQuery(entity_id="sensor.test", attribute=attribute, pattern=pattern, value=value, metric=metric)],
        default_days=7,
        interpretation=interpretation,
    )


# ── 序列化 ─────────────────────────────────────────────────────────────────

def test_template_model_roundtrip():
    t = _tpl("duration", attribute="state", value="on", interpretation="{name}：{total_human}")
    d = t.to_dict()
    assert d["entities"][0]["metric"] == "duration"  # metric 挂在 EntityQuery 上
    assert d["default_days"] == 7
    assert d["interpretation"] == "{name}：{total_human}"
    t2 = BehaviorInsight.from_dict(d)
    assert t2.default_days == 7
    assert t2.interpretation == t.interpretation
    assert t2.entities[0].metric == "duration"


# ── 分发 ───────────────────────────────────────────────────────────────────

def test_run_template_duration_state():
    rt = _FakeRT(_tpl("duration", attribute="state", value="on"))
    out = run_template(rt, "tpl_x", days=7)
    assert out["ok"] is True
    r = out["entities"][0]["result"]
    assert r["total_seconds"] == 3600
    assert "累计 1小时" in out["summary_text"]


def test_run_template_duration_attr():
    rt = _FakeRT(_tpl("duration", attribute="source", value="xbox"))
    out = run_template(rt, "tpl_x")
    assert out["ok"]
    assert out["entities"][0]["result"]["attribute"] == "source"


def test_run_template_count():
    rt = _FakeRT(_tpl("count", attribute="state", value="motion"))
    out = run_template(rt, "tpl_x")
    assert out["entities"][0]["result"]["match_count"] == 5
    assert "命中 5 次" in out["summary_text"]


def test_run_template_numeric_sum(monkeypatch):
    from memory_agent import templates as tpl_mod

    def _fake_num(rt, ins, eq, start_iso, end_iso):
        return {
            "entity_id": eq.entity_id,
            "unit": "mL",
            "total_liters": 12.5,
            "count": 3,
            "total_value": 12500,
            "by_day_value": {"2026-08-05": 6.0, "2026-08-06": 6.5},
        }

    monkeypatch.setattr(tpl_mod, "_numeric_sum", _fake_num)
    rt = _FakeRT(_tpl("numeric_sum"))
    out = run_template(rt, "tpl_x")
    assert "共 12.5 升（3 次）" in out["summary_text"]


def test_run_template_interpretation_format():
    rt = _FakeRT(_tpl("duration", attribute="state", value="on", interpretation="{name}（{window}）：{body}"))
    out = run_template(rt, "tpl_x")
    assert "测试模板（" in out["summary_text"]
    assert "累计 1小时" in out["summary_text"]


def test_run_template_empty_entities():
    t = BehaviorInsight(id="tpl_empty", name="空", description="", category="media", entities=[], default_days=7)
    rt = _FakeRT(t)
    out = run_template(rt, "tpl_empty")
    assert out["ok"] and out["entities"] == []


def test_run_template_not_found():
    rt = _FakeRT(_tpl("duration"))
    out = run_template(rt, "nope")
    assert out["ok"] is False and "模板不存在" in out["error"]


# ── 注册一致性（轻量，可离线）──────────────────────────────────────────────

def test_run_analysis_template_registered_in_spec():
    from memory_agent.tool_schema import SPEC_BY_NAME
    assert "run_analysis_template" in SPEC_BY_NAME
    spec = SPEC_BY_NAME["run_analysis_template"]
    assert "mcp" in spec.expose
    param_names = [p.name for p in spec.params]
    assert "template_id" in param_names
    assert spec.params[param_names.index("template_id")].required is True


def test_route_question_maps_to_plan_question():
    from memory_agent.tool_schema import SPEC_BY_NAME
    assert SPEC_BY_NAME["route_question"].method == "plan_question"


mcp_server_mod = None
try:
    import memory_agent.mcp_server as mcp_server_mod  # noqa: E402
except Exception:  # pragma: no cover - 本地无 mcp 时跳过
    mcp_server_mod = None

skip_mcp = pytest.mark.skipif(
    mcp_server_mod is None, reason="mcp 不可用，跳过 MCP 注册检查"
)


@skip_mcp
def test_run_analysis_template_function_registered():
    # run_analysis_template 是 _build_server() 内的 @mcp.tool() 嵌套函数，
    # 不在模块级；验证源码中有定义且 spec 已登记即可。
    import inspect
    src = inspect.getsource(mcp_server_mod)
    assert "def run_analysis_template(" in src
    from memory_agent.tool_schema import SPEC_BY_NAME
    assert "run_analysis_template" in SPEC_BY_NAME


# ── 内置「空调时长」聚合模板（ADM 联动计划第 4 步 ②）────────────────────────

def _builtin(template_id: str):
    from memory_agent.templates import BUILTIN_INSIGHTS
    return next((t for t in BUILTIN_INSIGHTS if t.id == template_id), None)


def test_builtin_ac_runtime_template_shape():
    t = _builtin("ac_runtime_daily")
    assert t is not None, "计划卡 ② 要求内置「空调时长」聚合模板"
    assert t.category == "climate"
    assert len(t.entities) >= 2, "多房间汇总才有意义，单实体不算聚合"
    for eq in t.entities:
        assert eq.entity_id.startswith("climate."), eq.entity_id
        assert eq.metric == "duration"
        assert eq.attribute == "state"
        # value 留空才走 OFF_STATES 判定；写死 "cool" 会把 heat/auto/dry 模式漏掉
        assert eq.value in ("", None), eq.value
        # 不裁剪时段：00:00-23:59 会每天丢掉 23:59-00:00 这段运行时长
        assert eq.time_range == "", eq.time_range
        assert eq.logical_id, "必须带逻辑引用，HA 重登导致实体漂移时才能自愈"
    assert "{window}" in t.interpretation
    # 多实体模板若只用 {total_human}，话术会退化成「只报第一台」
    assert "{body}" in t.interpretation, t.interpretation


def test_builtin_ac_runtime_template_roundtrip_and_builtin_protection(tmp_path):
    from memory_agent.templates import BehaviorInsight, TemplateManager
    t = _builtin("ac_runtime_daily")
    t2 = BehaviorInsight.from_dict(t.to_dict())
    assert [e.logical_id for e in t2.entities] == [e.logical_id for e in t.entities]
    assert [e.value for e in t2.entities] == ["" for _ in t.entities]
    assert [e.time_range for e in t2.entities] == ["" for _ in t.entities]
    mgr = TemplateManager(str(tmp_path))
    assert mgr.is_builtin("ac_runtime_daily") is True
    assert mgr.get("ac_runtime_daily") is not None
    assert mgr.delete("ac_runtime_daily") is False, "内置模板不可删"


def test_run_template_ac_runtime_aggregates_every_room():
    t = _builtin("ac_runtime_daily")
    rt = _FakeRT(t)
    out = run_template(rt, "ac_runtime_daily")
    assert out["ok"] is True
    assert len(out["entities"]) == len(t.entities)
    assert out["summary_text"].count("累计 1小时") == len(t.entities)
    assert "空调运行情况" in out["summary_text"]
    assert out["template"]["id"] == "ac_runtime_daily"


def test_run_template_ac_runtime_prefers_logical_ref_resolution():
    """身份层给出新实体时，模板必须用新实体而不是写死的 entity_id。"""
    t = _builtin("ac_runtime_daily")
    mapping = {
        eq.logical_id: [f"climate.migrated_{i}"]
        for i, eq in enumerate(t.entities)
    }
    rt = _FakeRT(t)
    rt.identity = _FakeIdentity(mapping)
    out = run_template(rt, "ac_runtime_daily")
    used = [e["entity_id"] for e in out["entities"]]
    assert used == [f"climate.migrated_{i}" for i in range(len(t.entities))]
    assert all(e["stale"] is False for e in out["entities"])


class _FakeIdentity:
    def __init__(self, mapping):
        self._mapping = mapping

    def resolve(self, ref):
        eids = self._mapping.get(ref) or []
        return (list(eids), None) if eids else ([], "unresolved")


# ── 跨候选合并的时区轴归一（AF 联调 2026-11-28：xbox_daily_usage 稳定 INTERNAL）──
# 崩点：`_merge_attr_usage` 里 `wend = fromisoformat(end_iso)` 是 **aware**
# （`resolve_range` 明确返回带时区后缀），而 `_usage_by_attr` 的 timeline 段由脱掉
# tzinfo 的本地窗口算出 ⇒ **naive**；`e >= wend` 抛
# 「can't compare offset-naive and offset-aware datetimes」。
# 修法：把两侧统一到「窗口所在时区的 naive 本地墙钟」，⛔ 在比较处 try/except 吞掉。

from memory_agent import templates as _tpl_mod  # noqa: E402

_AWARE_END = "2026-11-28T23:59:00+08:00"


def _seg(start, end):
    return {"start": start, "end": end}


def test_merge_attr_usage_aware_end_with_naive_segments():
    """aware end_iso ＋ naive 段（线上真实形状）⛔ 抛 TypeError。"""
    a = {"timeline": [_seg("2026-11-28T09:00:00", "2026-11-28T10:00:00")]}
    b = {"timeline": [_seg("2026-11-28T10:30:00", "2026-11-28T23:59:00")]}
    out = _tpl_mod._merge_attr_usage(a, b, _AWARE_END)
    assert out["total_on_seconds"] == 52140.0
    assert out["sessions"] == 2
    assert out["timeline"][-1]["still_on"] is True
    assert out["timeline"][0]["still_on"] is False


def test_merge_attr_usage_naive_end_with_naive_segments():
    """naive end_iso ＋ naive 段：原有路径行为不变（不因修时区而放宽）。"""
    a = {"timeline": [_seg("2026-11-28T09:00:00", "2026-11-28T12:00:00")]}
    b = {"timeline": [_seg("2026-11-28T11:00:00", "2026-11-28T13:00:00")]}
    out = _tpl_mod._merge_attr_usage(a, b, "2026-11-28T23:59:00")
    assert out["total_on_seconds"] == 4 * 3600.0  # 11:00-12:00 重叠只算一次
    assert out["sessions"] == 1
    assert out["timeline"][0]["still_on"] is False


def test_merge_attr_usage_aware_z_segments_normalized_into_window_tz():
    """段带 Z（UTC aware）时必须先转到窗口时区再比，⛔ 直接脱 tzinfo（会错 8 小时）。"""
    # 02:00Z = 10:00+08，与 b 的本地 10:00-11:00 完全重合 ⇒ 合并成 1 段
    a = {"timeline": [_seg("2026-11-28T02:00:00Z", "2026-11-28T03:00:00Z")]}
    b = {"timeline": [_seg("2026-11-28T10:00:00", "2026-11-28T11:00:00")]}
    out = _tpl_mod._merge_attr_usage(a, b, _AWARE_END)
    assert out["sessions"] == 1, "Z 段未归一到本地墙钟 ⇒ 误判成两段不重叠"
    assert out["total_on_seconds"] == 3600.0


def test_merge_attr_usage_still_on_only_when_segment_reaches_window_end():
    """still_on 语义：末段 end ≥ 窗口 end 才 True，且⛔ 被时区偏移污染。"""
    a = {"timeline": [_seg("2026-11-28T20:00:00", "2026-11-28T22:00:00")]}
    b = {"timeline": [_seg("2026-11-28T22:30:00", "2026-11-28T23:00:00")]}
    out = _tpl_mod._merge_attr_usage(a, b, _AWARE_END)
    assert all(s["still_on"] is False for s in out["timeline"])
    # 窗口 end 早于末段 end 时同样 True（跨窗口边界，⛔ 因 aware/naive 误判成 False）
    out2 = _tpl_mod._merge_attr_usage(a, b, "2026-11-28T22:00:00+08:00")
    assert out2["timeline"][0]["still_on"] is True


class _SegInsights(_FakeInsights):
    """resolve_range 返 aware ISO（与线上同形）＋ timeline 是 start/end 段。"""

    def resolve_range(self, days=7, start="", end=""):
        return "2026-11-28T00:00:00+08:00", _AWARE_END, {
            "start": "2026-11-28T00:00:00+08:00",
            "end": _AWARE_END,
            "days": 1,
            "timezone": "UTC+8",
            "label": "2026-11-28 00:00 ~ 23:59",
        }

    def _usage_by_attr(self, entity_id, attribute, value, pattern, start_iso, end_iso,
                       debounce=60, include_timeline=True, time_range=""):
        segs = {
            "media_player.tv_main": [_seg("2026-11-28T09:00:00", "2026-11-28T10:00:00")],
            "media_player.tv_play": [_seg("2026-11-28T10:30:00", "2026-11-28T23:59:00")],
        }.get(entity_id, [])
        return {"entity_id": entity_id, "attribute": attribute, "value": value,
                "timeline": segs, "total_on_human": "0秒", "sessions": 0}


class _SegStore:
    def entity_last_seen(self, eids):
        return {e: "2026-11-28T23:59:00" for e in eids}


def _seg_rt(tpl):
    rt = _FakeRT(tpl)
    rt.insights = _SegInsights()
    rt.store = _SegStore()
    rt.identity = _FakeIdentity(
        {"lidicn的电视电视": ["media_player.tv_main", "media_player.tv_play"]}
    )
    return rt


def test_run_template_xbox_two_candidates_merges_without_internal():
    """端到端：xbox_daily_usage(days=1) 真跑 ok:true 且 summary 带实值（AF 复现的 INTERNAL）。"""
    from memory_agent.templates import BUILTIN_INSIGHTS

    tpl = next(t for t in BUILTIN_INSIGHTS if t.id == "xbox_daily_usage")
    out = run_template(_seg_rt(tpl), "xbox_daily_usage", days=1)
    assert out["ok"] is True
    ent = out["entities"][0]
    assert ent["result"]["total_on_seconds"] == 52140.0
    assert ent["resolved"] == ["media_player.tv_main", "media_player.tv_play"]
    # summary 里的 {total_human} 必须是实值，⛔ "0秒" / ⛔ 空
    assert "14小时29分" in out["summary_text"], out["summary_text"]
    # 口径也要诚实：算的是 HDMI 3 输入**在位**时长，⛔ 冒充游戏时长（2026-11-29 定性）
    assert "在位" in out["summary_text"]
    assert "游戏时长" not in out["summary_text"].replace("≠ 实际游戏时长", "")


def test_run_template_xbox_single_candidate_still_not_crashing():
    """单候选（解析不出第二枚）时⛔ 进合并分支，结果照旧可用（不因修合并而改路径）。"""
    from memory_agent.templates import BUILTIN_INSIGHTS

    tpl = next(t for t in BUILTIN_INSIGHTS if t.id == "xbox_daily_usage")
    rt = _seg_rt(tpl)
    rt.identity = _FakeIdentity({"lidicn的电视电视": ["media_player.tv_main"]})
    out = run_template(rt, "xbox_daily_usage", days=1)
    assert out["ok"] is True
    assert out["entities"][0]["resolved"] == ["media_player.tv_main"]
