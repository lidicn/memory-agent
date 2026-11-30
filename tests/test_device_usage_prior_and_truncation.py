"""链主 2026-11-30 派单：`get_device_usage` 两处修复的判据。

一、**prior 单行化**：`_device_usage_one` 原来用「365 天大窗口 + 分层扫描」找窗口前
    最后一条事件——每设备 366 天 × 24 格，21 个设备现网 8.1–10.2s；而且那个窗口的
    配额（日 81／小时 3）必然截断、日志刷「未读全」。语义上只要一行 ⇒ 单行索引查询。
    判据钉两件事：①21 个设备只发 21 次窗口读（⛔ 42 次）；②prior 仍决定「进入窗口已开」。
二、**未读全必须显式**：`load_events` 的截断位要落到 `data_truncated` ＋ `notice`，
    ⛔ `ok:true` 静默低估；同时沿用 §九十八 的陈旧 prior 口径（>24h 不外推整窗）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List

from memory_agent.insights.models import TimeRange, house_ts
from memory_agent.insights.repository import StoreRepository
from memory_agent.insights.service import BehaviorService
from memory_agent.store import Store

BASE = datetime(2026, 10, 6, 12, 0, 0)


def _tr(start_hours_ago: float = 24, duration_hours: float = 24) -> TimeRange:
    start = BASE - timedelta(hours=start_hours_ago)
    return TimeRange(start, start + timedelta(hours=duration_hours), "test")


def _ev(ts: float, state: str) -> Dict[str, Any]:
    return {"ts": ts, "state": state}


class _Repo:
    """最小 fake：记录每类调用次数，用来钉「prior 不走分层扫描」。"""

    def __init__(self, events_by_entity: Dict[str, List[Dict[str, Any]]],
                 truncated: bool = False):
        self._events = events_by_entity
        self.last_scan_truncated = truncated
        self.load_calls: List[tuple] = []
        self.prior_calls: List[str] = []

    @staticmethod
    def _ns(eid: str, ev: Dict[str, Any]) -> Any:
        return SimpleNamespace(ts=ev["ts"], entity_id=eid, state=ev.get("state", ""),
                               friendly_name=eid, room="书房", domain="light",
                               unit="", attributes={})

    def load_events(self, tr: Any, entity_ids: Any = None, **kwargs) -> List[Any]:
        self.load_calls.append((tuple(entity_ids or ()), tr.start_ts, tr.end_ts))
        out = []
        for eid in entity_ids or ():
            for ev in self._events.get(eid, []):
                if tr.start_ts <= ev["ts"] <= tr.end_ts:
                    out.append(self._ns(eid, ev))
        out.sort(key=lambda e: e.ts)
        return out

    def last_event_before(self, tr: Any, entity_id: str) -> Any:
        self.prior_calls.append(entity_id)
        rows = [ev for ev in self._events.get(entity_id, []) if ev["ts"] < tr.start_ts]
        return self._ns(entity_id, max(rows, key=lambda e: e["ts"])) if rows else None


class _Resolver:
    def resolve(self, **kwargs):
        return []

    def rooms(self, only_enabled=True):
        return []


class _Adapter:
    def meta(self, eid: str) -> Dict[str, str]:
        return {"friendly_name": eid, "room": "书房", "category": "light", "domain": "light"}


def _svc(repo: _Repo) -> BehaviorService:
    config = SimpleNamespace(default_days=7, default_limit=100,
                             noise_ratio_cap=0.6, cache_ttl=300,
                             usage_stale_prior_hours=24)
    svc = BehaviorService(repo, _Resolver(), config)
    svc._adapter = _Adapter()
    return svc


# ── 一、prior 单行化 ──────────────────────────────────────────────────────

def test_prior_query_is_one_row_per_device_not_a_365_day_scan():
    """21 个设备：窗口读 21 次 + prior 21 次（⛔ 旧形状的 21 次 365 天分层扫描）。"""
    tr = _tr(24, 1)          # 1 天窗口，对应 get_device_usage(days=1)
    events = {}
    for i in range(21):
        eid = f"light.dev{i}"
        events[eid] = [
            _ev(house_ts(BASE - timedelta(hours=3, minutes=i)), "on"),
            _ev(house_ts(BASE - timedelta(hours=2)), "off"),
        ]
    repo = _Repo(events)
    out = _svc(repo).device_usage(tr, entity_ids=list(events), debounce_seconds=0)

    assert out["device_count"] == 21
    assert len(repo.prior_calls) == 21, "每个设备都要一次 prior 查询"
    assert len(repo.load_calls) == 21, (
        f"窗口读只该每设备一次；实测 {len(repo.load_calls)} 次 "
        "（若 42 次说明 prior 又走回 load_events 的 365 天分层扫描）")
    for call in repo.load_calls:
        span_days = (call[2] - call[1]) / 86400.0
        assert span_days <= 2, f"窗口读的跨度不该是 365 天：{span_days:.0f} 天"


def test_prior_on_still_starts_session_at_window_start():
    """prior 新鲜（2h 前）＋窗口内 off：会话从窗口起点算，prior 溯源三键可读。"""
    tr = _tr(24, 24)
    prior_ts = tr.start_ts - 2 * 3600
    events = {"light.a": [_ev(prior_ts, "on"), _ev(tr.start_ts + 3600, "off")]}
    out = _svc(_Repo(events)).device_usage(tr, entity_ids=["light.a"], debounce_seconds=0)

    dev = out["devices"][0]
    assert dev["sessions"] == 1, dev
    assert dev["total_on_seconds"] == 3600, dev
    assert dev["prior_age_seconds"] == 7200, dev
    assert dev["stale_prior"] is False, dev
    assert dev["data_truncated"] is False, dev


def test_last_event_before_is_strictly_before_window_and_latest(tmp_path):
    """真库：窗口前最后一条（严格早于起点），⛔ 把起点同一秒的事件算进 prior。"""
    st = Store(str(tmp_path / "prior.db"), tz_offset_hours=8.0)
    st.init_schema()
    t = datetime(2026, 10, 4, 12, 0, 0)

    def iso(dt):
        return dt.isoformat(sep="T")

    rows = [
        {"entity_id": "light.a", "ts": iso(t - timedelta(hours=5)), "room": "书房",
         "domain": "light", "old_state": "", "new_state": "on"},
        {"entity_id": "light.a", "ts": iso(t - timedelta(hours=1)), "room": "书房",
         "domain": "light", "old_state": "on", "new_state": "off"},
        {"entity_id": "light.a", "ts": iso(t), "room": "书房",
         "domain": "light", "old_state": "off", "new_state": "on"},
        {"entity_id": "light.a", "ts": iso(t + timedelta(hours=1)), "room": "书房",
         "domain": "light", "old_state": "on", "new_state": "off"},
    ]
    st.insert_events(rows)
    repo = StoreRepository(st, SimpleNamespace(max_scan=30000))
    tr = TimeRange(t, t + timedelta(days=1), "t")
    got = repo.last_event_before(tr, "light.a")
    assert got is not None
    assert got.ts == house_ts(t - timedelta(hours=1)), "必须取窗口前最后一条，且不含起点那秒"
    assert got.state == "off"
    assert repo.last_event_before(tr, "light.ghost") is None
    st.close()


# ── 二、未读全必须显式 ＋ 陈旧 prior 同口径 ───────────────────────────────

def test_data_truncated_is_surfaced_per_device_and_top_level():
    tr = _tr(24, 24)
    events = {"light.a": [_ev(tr.start_ts + 3600, "on"), _ev(tr.start_ts + 7200, "off")]}
    out = _svc(_Repo(events, truncated=True)).device_usage(
        tr, entity_ids=["light.a"], debounce_seconds=0)

    assert out["data_truncated"] is True
    assert "未读全" in out["notice"]
    assert out["devices"][0]["data_truncated"] is True


def test_stale_prior_does_not_extrapolate_the_whole_window():
    """prior 11 天前 on、窗口内零事件 ⇒ 0 秒 + stale_prior + notice（⛔ 48h 假读数）。"""
    tr = _tr(48, 48)
    events = {"climate.ac": [_ev(tr.start_ts - 11 * 86400, "on")]}
    out = _svc(_Repo(events)).device_usage(tr, entity_ids=["climate.ac"], debounce_seconds=0)

    dev = out["devices"][0]
    assert dev["total_on_seconds"] == 0, dev
    assert dev["sessions"] == 0, dev
    assert dev["stale_prior"] is True, dev
    assert dev["prior_age_seconds"] and dev["prior_age_seconds"] > 24 * 3600
    assert "不外推整窗" in dev["notice"], dev
    assert dev["no_data"] is True


def test_stale_prior_with_in_window_events_counts_from_first_event():
    """陈旧 prior 不丢弃窗口内真实事件：从窗口内首个 on 起算 1 小时。"""
    tr = _tr(48, 48)
    events = {"light.a": [
        _ev(tr.start_ts - 5 * 86400, "on"),
        _ev(tr.start_ts + 7200, "on"),
        _ev(tr.start_ts + 7200 + 3600, "off"),
    ]}
    out = _svc(_Repo(events)).device_usage(tr, entity_ids=["light.a"], debounce_seconds=0)
    dev = out["devices"][0]
    assert dev["stale_prior"] is True
    assert dev["total_on_seconds"] == 3600, dev
    assert dev["sessions"] == 1, dev


def test_not_truncated_has_no_truncation_notice():
    tr = _tr(24, 24)
    events = {"light.a": [_ev(tr.start_ts + 3600, "on"), _ev(tr.start_ts + 7200, "off")]}
    out = _svc(_Repo(events, truncated=False)).device_usage(
        tr, entity_ids=["light.a"], debounce_seconds=0)
    assert out["data_truncated"] is False
    assert "未读全" not in str(out.get("notice") or "")