"""陈旧 prior 外推（2026-11-30 AF-PM 补测）与持锁者溯源（P2 排查件）的判据锁。

**缺陷**：48h 窗口内零事件的设备（电脑/墙壁开关/空调），因为窗口起点前最后一次事件
在 4 天、11 天前，被旧逻辑把陈旧 on/cool 外推成 `整窗 48h0m / 1 次会话`。
定性：**不是切分 bug**，是「陈旧 prior 外推」——所以本批只收窄入口条件（⛔ 改切分）。

阈值 24h 的依据：家庭设备事件稀疏（空调全表 35 条/月 ≈ 20h 一条）；正常「昨晚开到今早」
8–12h、白天常开 8–10h 都在 24h 内；现网异常样本 prior 是 4 天与 11 天前 ⇒ 24h 分得开
「整夜开」与「设备离线/事件缺失」。
"""

import json
import os
import sys
import types
from datetime import datetime

import pytest

_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
if _SRC not in sys.path:
    sys.path.insert(0, os.path.abspath(_SRC))

from memory_agent.insights_legacy import InsightService  # noqa: E402

WINDOW_START = "2026-11-28T00:00:00"
WINDOW_END = "2026-11-30T00:00:00"
WINDOW_SECONDS = 48 * 3600


def _cfg(**kw):
    base = {"tz_offset_hours": 8.0, "usage_stale_prior_hours": 24}
    base.update(kw)
    return types.SimpleNamespace(**base)


class _StubStore:
    """按「prior（start=None）／seed（start<窗口起点）／window」三条路返回固定行。"""

    def __init__(self, prior=None, window=None, seed=None):
        self.prior = list(prior or [])
        self.window = list(window or [])
        self.seed = list(seed or [])

    def query_events(self, start=None, end=None, entities=None, limit=100, order="asc"):
        if start is None:
            return list(self.prior)
        if start < WINDOW_START:
            return list(self.seed)
        return list(self.window)


def _svc(store):
    return InsightService(_cfg(), store)


def _row(ts, state):
    return {"ts": ts, "new_state": state}


# ── ① 新鲜 prior 仍外推（不回退「昨晚开到今早」）──────────────────────────────

def test_fresh_prior_still_extrapolates_whole_window():
    store = _StubStore(prior=[_row("2026-11-27T21:00:00", "on")])  # 3h 前
    out = _svc(store)._usage_one("switch.pc", WINDOW_START, WINDOW_END,
                                 {"on"}, 0, include_timeline=True)
    assert out["stale_prior"] is False
    assert out["sessions"] == 1
    assert out["total_on_seconds"] == WINDOW_SECONDS
    assert out["prior_age_seconds"] == pytest.approx(3 * 3600, abs=1)
    assert out["prior_ts"] == "2026-11-27T21:00:00"


# ── ② 陈旧 prior 不再外推 ⇒ 0 秒 + 点名 ─────────────────────────────────────

def test_stale_prior_does_not_extrapolate_and_names_the_reason():
    store = _StubStore(prior=[_row("2026-11-20T10:00:00", "on")])  # 8 天前
    out = _svc(store)._usage_one("switch.pc", WINDOW_START, WINDOW_END,
                                 {"on"}, 0, include_timeline=True)
    assert out["stale_prior"] is True
    assert out["sessions"] == 0
    assert out["total_on_seconds"] == 0
    assert out["prior_age_seconds"] > 7 * 86400
    assert "不外推" in out["notice"] and "小时前" in out["notice"]


def test_stale_prior_does_not_swallow_window_events():
    """陈旧 prior 只收窄入口：窗口内真有 on/off 时照常切分（⛔ 改切分本身）。"""
    store = _StubStore(
        prior=[_row("2026-11-18T10:00:00", "on")],
        window=[_row("2026-11-28T01:00:00", "on"), _row("2026-11-28T03:00:00", "off")],
    )
    out = _svc(store)._usage_one("switch.pc", WINDOW_START, WINDOW_END,
                                 {"on"}, 0, include_timeline=True)
    assert out["total_on_seconds"] == 2 * 3600
    assert out["sessions"] == 1
    assert out["stale_prior"] is True


# ── ③ 窗口零事件、且无 prior ────────────────────────────────────────────────

def test_no_prior_no_events_stays_zero_with_old_notice():
    out = _svc(_StubStore())._usage_one("switch.pc", WINDOW_START, WINDOW_END,
                                        {"on"}, 0, include_timeline=True)
    assert out["total_on_seconds"] == 0 and out["sessions"] == 0
    assert out["stale_prior"] is False and out["prior_ts"] is None
    assert "没有任何事件" in out["notice"]


# ── ④ 台灯：prior 是 off ⇒ 0 秒不回退 ──────────────────────────────────────

def test_stale_prior_off_still_zero():
    store = _StubStore(prior=[_row("2026-11-25T21:25:57", "off")])
    out = _svc(store)._usage_one("light.desk", WINDOW_START, WINDOW_END,
                                 {"on", "playing"}, 0, include_timeline=True)
    assert out["total_on_seconds"] == 0 and out["sessions"] == 0
    assert out["stale_prior"] is True     # 标注陈旧，但不外推
    assert "notice" not in out or "不外推" not in out.get("notice", "")


# ── ⑤ 属性类（xbox 的 HDMI 3 走这条）：同口径 ─────────────────────────────

def _attr_row(ts, source):
    return {"ts": ts, "attrs_json": json.dumps({"source": source})}


def test_usage_by_attr_stale_prior_does_not_extrapolate():
    store = _StubStore(prior=[_attr_row("2026-11-20T10:00:00", "HDMI 3")])
    out = _svc(store)._usage_by_attr("media_player.tv", "source", "HDMI 3", "equals",
                                     WINDOW_START, WINDOW_END, debounce=0,
                                     include_timeline=True)
    assert out["stale_prior"] is True
    assert out["total_on_seconds"] == 0 and out["sessions"] == 0
    assert "不外推" in out["notice"]


def test_usage_by_attr_fresh_prior_still_extrapolates():
    store = _StubStore(prior=[_attr_row("2026-11-27T22:00:00", "HDMI 3")])
    out = _svc(store)._usage_by_attr("media_player.tv", "source", "HDMI 3", "equals",
                                     WINDOW_START, WINDOW_END, debounce=0,
                                     include_timeline=True)
    assert out["stale_prior"] is False
    assert out["total_on_seconds"] == WINDOW_SECONDS


# ── ⑥ summary 必须点名（⛔ 静默报整窗）──────────────────────────────────────

def test_template_summary_names_stale_prior():
    from memory_agent.templates import _build_summary

    tpl = types.SimpleNamespace(name="电脑时长", interpretation="")
    res = {"total_on_human": "0秒", "sessions": 0, "daily_average_human": "0秒",
           "stale_prior": True, "prior_age_seconds": 8 * 86400}
    summary = _build_summary(tpl, [{"friendly_name": "书房电脑", "metric": "duration",
                                    "result": res}], "11-28~11-30")
    assert "0秒" in summary
    assert "未外推整窗" in summary and "192.0 小时前" in summary


# ── ⑦ 持锁者溯源（P2 排查件）───────────────────────────────────────────────

def test_lock_contention_logs_holder_and_long_hold(tmp_path, caplog, monkeypatch):
    """等锁告警要带「持锁方＋已持秒数」；长持有要单独落一条（P2 溯源）。"""
    import threading
    import time

    from memory_agent import store as store_mod

    monkeypatch.setattr(store_mod, "DB_LOCK_WARN_AFTER_SECONDS", 0.05)
    st = store_mod.Store(str(tmp_path / "lock.db"))
    st.init_schema()
    held = threading.Event()

    def _hold():
        st._lock.acquire()
        st._lock_holder = {"where": "transaction", "since": time.monotonic()}
        held.set()
        time.sleep(0.3)
        st._lock_holder = None
        st._lock.release()

    th = threading.Thread(target=_hold, daemon=True)
    th.start()
    assert held.wait(3)

    with caplog.at_level("WARNING", logger="memory_agent.store"):
        with st._lock_with_contention_warning("_db"):
            pass
        # 长持有：本线程持锁 0.12s > 阈值 0.05s ⇒ 释放时落一条
        with st._lock_with_contention_warning("transaction"):
            time.sleep(0.12)

    th.join(5)
    st.close()
    text = "\n".join(str(r.getMessage()) for r in caplog.records)
    assert "持锁方=transaction" in text, text
    assert "已持" in text, text
    assert "持锁" in text and "超阈值" in text, text
