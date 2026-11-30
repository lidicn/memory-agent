"""AF 联动读门面的**预算 / 降级 / 共享快照**判据（2026-11-29 测2 判读）。

判据来自 ADM-链主 派卡（测2：把 12.47s 尾部压回 AF 的 10s 窗内）：

- P1 压测 n≥50：end_to_end p95 < 8s、max < 9s（留 1s 余量给 AF 10s 窗）
- P2 等锁上限：桩锁持住 ⇒ 该源在预算内降级 ``ok:false``＋点名原因、工具仍返回（⛔ 卡死）
- P3 共享快照：``list_behavior_events`` 调用计数 **2 → 1**（prediction 与 intent 共用一份）
- P4 逐源预算：任一源桩慢 ⇒ 该源降级、其余源数据仍在、整体不超窗
- P5 既有测试全绿（不在本文件）

实现体是模块级 ``memory_agent.mcp_server.build_automation_context``（不埋在
``_build_server`` 闭包里），因此本文件不需要 MCP SDK 也能跑——这本身就是可测性判据。

**量具陷阱（本轮实测踩到，写死避免复用）**：`asyncio.run()` 退出时会
`shutdown_default_executor()` 等所有 `to_thread` 线程跑完。所以「包在 `asyncio.run`
外面的计时」会把**已被放弃的慢线程**也算进去（实测 3s 预算的门面被记成 8.01s）。
本文件因此：① 计时放在事件环**内部**（`await` 前后取 perf_counter）；② 桩阻塞用
`threading.Event`，被测函数一返回就放行，避免把线程清理时间记到读数里。
"""

import asyncio
import os
import sys
import threading
import time

import pytest

_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
if _SRC not in sys.path:
    sys.path.insert(0, os.path.abspath(_SRC))

from memory_agent import mcp_server as S  # noqa: E402


def _ev(i: int) -> dict:
    return {"server_ts": f"2026-11-28T2{i}:00:00", "room": "客厅", "trigger": "ha",
            "persons": ["lidicn"], "activity": "在看电视"}


class _Cfg:
    tz_offset_hours = 8


class _Insights:
    def __init__(self, gate: threading.Event | None = None, block: bool = False):
        self.gate = gate or threading.Event()
        self.block = block

    def data_coverage(self, days: int = 7):
        if self.block:
            self.gate.wait(timeout=20)
        return {"ok": True, "day_coverage": 1.0, "missing_days": []}


class _Store:
    """桩 store：单源可阻塞（复刻「等锁/慢查询拖住调用方」），并记事件快照调用次数。"""

    def __init__(self, block_key: str | None = None, gate: threading.Event | None = None,
                 block_at_call: int | None = None, events: list | None = None):
        self.block_key = block_key
        self.gate = gate or threading.Event()
        self.block_at_call = block_at_call
        self.events = [_ev(i) for i in range(3)] if events is None else events
        self.events_calls = 0
        self.last_returned = None

    def _maybe_block(self, key: str):
        if self.block_key != key:
            return
        if self.block_at_call is not None and self.events_calls != self.block_at_call:
            return
        self.gate.wait(timeout=20)

    def get_member(self, member_id):
        return {"name": "lidicn", "member_id": member_id}

    def list_behavior_states(self, since=None, limit=100, lock_timeout=None):
        self._maybe_block("states")
        return [{"activity": "在看电视", "confidence": 0.9,
                 "ts": "2026-11-28T21:00:00", "room": "客厅"}]

    def recent_presence(self, since_iso, room=None, limit=500, lock_timeout=None):
        self._maybe_block("presence")
        return [{"name": "lidicn", "via": "camera", "confidence": 0.8,
                 "room": "客厅", "last_seen": "2026-11-28T21:00:00"}]

    def list_behavior_events(self, limit=100, lock_timeout=None):
        self.events_calls += 1
        self._maybe_block("events")
        self.last_returned = list(self.events)
        return self.last_returned


class _RT:
    def __init__(self, store, insights=None):
        self.store = store
        self.insights = insights if insights is not None else _Insights()
        self.config = _Cfg()


def _run_measured(rt, **kw):
    """在事件环**内部**计时，返回 (秒, 结果)；跑完立刻放行桩线程。"""
    store = rt.store
    if hasattr(store, "gate"):
        # 每次调用一把新闸：闸是一次性的，否则上一次放行会让下一次的桩阻塞失效
        store.gate = threading.Event()

    async def _main():
        t0 = time.perf_counter()
        out = await S.build_automation_context(rt, **kw)
        elapsed = time.perf_counter() - t0
        store.gate.set()          # 放行挂住的桩线程，别让线程清理算进读数
        return elapsed, out

    return asyncio.run(_main())


def _p95(values):
    s = sorted(values)
    k = (len(s) - 1) * 0.95
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


# ── P2：真锁的等待上限（store 层）─────────────────────────────────────────────

def test_read_lock_wait_is_bounded_and_raises_store_busy(tmp_path):
    """桩锁被别的线程持住 ⇒ ``lock_timeout`` 到点抛 StoreBusy，⛔ 无限等。"""
    from memory_agent.store import Store, StoreBusy

    st = Store(str(tmp_path / "lock.db"))
    st.init_schema()
    held = threading.Event()

    def _hold():
        st._lock.acquire()
        held.set()
        time.sleep(2.0)
        st._lock.release()

    holder = threading.Thread(target=_hold, daemon=True)
    holder.start()
    assert held.wait(5.0)

    t0 = time.perf_counter()
    try:
        with pytest.raises(StoreBusy):
            st.list_behavior_states(since="2000-01-01T00:00:00", lock_timeout=0.2)
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.5, f"等锁上限没生效：{elapsed:.2f}s"
    finally:
        holder.join(timeout=6)
        st.close()


# ── P2/P4：单源慢 ⇒ 该源降级、其余源照旧 ─────────────────────────────────────

def test_degraded_request_is_logged_with_source_and_timings(capsys):
    """P2 排查件（2026-11-30）：AF 报超时但 MA 没有 MCP-SLOW 行 ⇒ 降级必须落日志，
    且带 source/code 与 timings_ms，才能和 Store 锁告警对时。"""
    store = _Store(block_key="states")
    try:
        elapsed, out = _run_measured(_RT(store), member_id="m1")
    finally:
        store.gate.set()

    assert out["partial"] is True
    text = capsys.readouterr().out
    assert "[MCP] get_automation_context 部分降级" in text, text
    assert "behavior_state=UPSTREAM_TIMEOUT" in text, text
    assert "timings_ms=" in text, text

def test_slow_behavior_state_degrades_that_source_only():
    store = _Store(block_key="states")   # 一直拿不到 ⇒ 只能靠预算收口
    try:
        elapsed, out = _run_measured(_RT(store), room="客厅", member_id="m1")
    finally:
        store.gate.set()

    assert elapsed < 4.5, f"整体被单源拖住：{elapsed:.2f}s（预算 3s）"
    assert out["ok"] is True, "单源降级不应把整体变成失败"
    assert out["partial"] is True
    deg = out["behavior_state"]["degraded"]
    assert deg["source"] == "behavior_state" and deg["code"] == "UPSTREAM_TIMEOUT"
    assert "超时" in deg["message"] and "预算" in deg["message"], "降级原因必须点名，⛔ 静默"
    assert out["presence"]["in_home"], "presence 不该被 behavior_state 的降级带倒"
    assert out["data_quality"]["coverage"]["ok"] is True
    assert set(out["timings_ms"]) == {"behavior_state", "presence", "coverage",
                                      "events_snapshot", "prediction", "intent"}


# ── P3：共享事件快照 ────────────────────────────────────────────────────────

def test_events_snapshot_is_fetched_once_for_prediction_and_intent(monkeypatch):
    store = _Store()
    seen = {}

    def _pred(events, person, tz_offset_hours, weekday=-1):
        seen["pred"] = id(events)
        return {"ok": True, "arrival_prediction": {"predicted_hour": 12.0},
                "daily_routine": {"data_days": 3}}

    def _intent(events, person="", limit=3, window_min=None):
        seen["intent"] = id(events)
        return {"ok": True, "intents": [], "count": 0, "reason": "window_empty"}

    monkeypatch.setattr(S, "predict_from_events", _pred)
    monkeypatch.setattr(S, "intent_from_events", _intent)

    _elapsed, out = _run_measured(_RT(store), member_id="m1")

    assert store.events_calls == 1, f"事件快照被取了 {store.events_calls} 次（应 1 次）"
    assert seen.get("pred") == seen.get("intent") == id(store.last_returned), \
        "prediction 与 intent 必须拿到同一个快照对象"
    assert out["prediction"]["available"] is True
    assert out["timings_ms"]["prediction"] > 0 and out["timings_ms"]["intent"] > 0


def test_snapshot_timeout_degrades_prediction_and_intent_but_keeps_other_sources():
    store = _Store(block_key="events")
    try:
        elapsed, out = _run_measured(_RT(store), member_id="m1")
    finally:
        store.gate.set()

    assert elapsed < 6.5, f"快照慢把整体拖超窗：{elapsed:.2f}s"
    assert out["partial"] is True
    codes = {d["source"]: d["code"] for d in out["degraded"]}
    assert codes.get("events_snapshot") == "UPSTREAM_TIMEOUT"
    assert codes.get("prediction") == "SKIPPED" and codes.get("intent") == "SKIPPED"
    assert out["prediction"]["available"] is False and "快照" in out["prediction"]["note"]
    assert out["behavior_state"]["source_ok"] is True
    assert out["presence"]["in_home"]


# ── P1：压测（n=50，含一次尾部阻塞）───────────────────────────────────────────

def test_p1_stress_tail_stays_inside_window():
    """n=50，第 7 次调用让快照卡住（> 3s 预算）——复刻现网 12470ms 尾部。

    现网尾部 12470ms；桩只阻塞到测试放行为止，走的降级路径与真尾部一致。
    判据照派卡：p95 < 8s、max < 9s。
    """
    store = _Store(block_key="events", block_at_call=7)
    rt = _RT(store)
    elapsed = []
    for _ in range(50):
        secs, out = _run_measured(rt, member_id="m1")
        elapsed.append(secs)
        assert out["ok"] is True
        assert out["partial"] is (store.events_calls == 7)

    assert len(elapsed) == 50
    assert _p95(elapsed) < 8.0, f"p95={_p95(elapsed):.2f}s 超窗"
    assert max(elapsed) < 9.0, f"max={max(elapsed):.2f}s 超窗"
