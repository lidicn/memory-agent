"""2026-11-30 链主派单两项优化的判据：

1. `_prepare_events` 的 tags 按实体缓存（14 天 42k 事件只对应几百个实体，
   旧实现逐事件重算 `tags_of` ⇒ 现网 prepare 18s）；
2. `InsightService._agent_memory_health` 优先用注入的 rt——量具进程里⛔ 冷启第二个
   runtime（chroma 106s 会被错记成 `get_data_quality` 的耗时）。
"""

from __future__ import annotations

from types import SimpleNamespace

from memory_agent.activity_inference import ActivityInferenceService
from memory_agent.insights import utils as insights_utils
from memory_agent.insights.api import InsightService
from memory_agent.store import Store


def _rt(rooms=None):
    return SimpleNamespace(
        config=SimpleNamespace(rooms=rooms or {}, tz_offset_hours=8.0),
        store=None, insights=None, semantic_dedup=None)


def test_prepare_events_caches_tags_per_entity(monkeypatch):
    """3000 事件 / 10 实体 ⇒ tags_of 只该算 10 次（⛔ 3000 次）。"""
    calls = []
    real_tags_of = insights_utils.tags_of

    def spy(eid, name):
        calls.append((eid, name))
        return real_tags_of(eid, name)

    monkeypatch.setattr(insights_utils, "tags_of", spy)
    svc = ActivityInferenceService(_rt())
    events = [{"entity_id": f"light.e{i % 10}", "ts": f"2026-11-29T{8 + i // 600:02d}:00:00",
               "new_state": "on", "room": "书房"} for i in range(3000)]

    out = svc._prepare_events([dict(e) for e in events], deb=0)
    assert len(calls) == 10, f"首次应每实体一次，实测 {len(calls)}"
    assert len(out) == 3000
    assert out[0]["tags"] == real_tags_of("light.e0", ""), out[0]["tags"]
    assert out[0]["state"] == "on"

    calls.clear()
    svc._prepare_events([dict(e) for e in events], deb=0)
    assert calls == [], "第二次必须全命中缓存（否则规则回溯每轮都会重算）"


def test_prepare_events_cache_keeps_behaviour_identical(monkeypatch):
    """缓存前后 tags/state 逐事件相同（防「缓存住的是别的东西」）。"""
    svc = ActivityInferenceService(_rt(rooms={
        "书房": {"entities": {"binary_sensor.study_door_contact": {"friendly_name": "书房门磁"}}},
    }))
    events = [
        {"entity_id": "binary_sensor.study_door_contact", "ts": "2026-11-29T08:00:00",
         "new_state": "on", "room": "书房"},
        {"entity_id": "sensor.indoor_pipe_temp", "ts": "2026-11-29T08:00:30",
         "new_state": "21", "room": "书房"},
    ]
    out = svc._prepare_events([dict(e) for e in events], deb=0)
    assert out[0]["tags"] == insights_utils.tags_of("binary_sensor.study_door_contact", "书房门磁")
    assert "door" in out[0]["tags"]
    assert "door" not in out[1]["tags"], "indoor 不得再误标成 door"


def test_agent_memory_health_uses_injected_rt_and_never_builds_a_second_runtime(monkeypatch):
    st = Store(":memory:", tz_offset_hours=8.0)
    st.init_schema()

    class _Health:
        def health(self):
            return {"ok": True, "states": {"live": 3}, "mirror_dirty": 0}

    monkeypatch.setattr(insights_utils, "get_runtime",
                        lambda: (_ for _ in ()).throw(AssertionError("不应回退全局 runtime")))
    svc = InsightService(st, None, rt=SimpleNamespace(agent_memory=_Health()))
    assert svc._agent_memory_health() == {"ok": True, "states": {"live": 3}, "mirror_dirty": 0}

    svc2 = InsightService(st, None, rt=SimpleNamespace())
    assert svc2._agent_memory_health()["ok"] is False
    st.close()
