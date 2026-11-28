"""J1/J3 真因的判据锁（2026-11-29 派卡：活动推断三态开口 ＋ observed_days 取数源）。

背景（现网只读事实）：
- `events` 1,011,997 行（活的）、`behavior_events` 15,380 行、`behavior_states` **0 行**；
- 容器 168h 日志 **零行 `[Activity]`**。

两句根因都在这里被锁死：
1. **无产出三态全静默**：`ok=false`（查询抛错）／`scanned=0`（窗口内无事件）／
   `scanned>0 但 0 状态 0 候选`（规则面够不着）——过去只有「有产出」才打印。
   现在走 `runtime.activity_notice()`：三态各自开口、按「日＋形状」节流。
2. **`ok=false` 不写 `_last`**：`activity.status()` 因此报 `ran=false`，
   「任务没在跑」与「每轮查询都抛」长得一模一样 → 现修为记 `ok/error`。
3. **`observed_days` 只数推断产物**：`behavior_states` 空 ⇒ 恒 0，把「推断没产出」
   报成「该成员样本不足」→ 现改为 `behavior_events` 为主源、两源并集并回分项。
"""

import os
import sys

_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
if _SRC not in sys.path:
    sys.path.insert(0, os.path.abspath(_SRC))

from memory_agent import runtime as rt_mod  # noqa: E402
from memory_agent.activity_inference import ActivityInferenceService  # noqa: E402


# ── 1. 三态各自开口 ＋ 节流 ──────────────────────────────────────────────────

def test_activity_notice_opens_up_all_three_silent_shapes():
    # ① 查询失败
    line, note = rt_mod.activity_notice(
        {"ok": False, "error": "事件查询失败: database is locked"}, "2026-11-29", "")
    assert line and "推断失败" in line and "database is locked" in line
    assert note == "2026-11-29|error"

    # ② 窗口内 0 事件（同一天同形状 ⇒ 不重复刷）
    same_day, _ = rt_mod.activity_notice(
        {"ok": True, "scanned": 0, "persisted": 0, "candidates": 0,
         "window_minutes_used": 15}, "2026-11-29", note)
    assert same_day and "窗口空转" in same_day
    again, _ = rt_mod.activity_notice(
        {"ok": True, "scanned": 0, "persisted": 0, "candidates": 0,
         "window_minutes_used": 15}, "2026-11-29", "2026-11-29|empty_window")
    assert again is None, "同一形状同一天⛔ 每 5 分钟刷一条"

    # ③ 有事件但规则 0 命中（要把 tagged/horizon 带出来，才判得出是规则面）
    idle, note3 = rt_mod.activity_notice(
        {"ok": True, "scanned": 120, "tagged": 3, "persisted": 0, "candidates": 0,
         "window_minutes_used": 15, "rule_horizon_minutes": 25,
         "window_below_horizon": False, "truncated": False}, "2026-11-29", "")
    assert idle and "空转告警" in idle and "带规则标签 3 个" in idle
    assert "规则最长跨度 25 分钟" in idle
    assert note3 == "2026-11-29|idle_rules"


def test_activity_notice_prints_every_time_when_it_produced_something():
    res = {"ok": True, "scanned": 80, "persisted": 2, "candidates": 1}
    first, note = rt_mod.activity_notice(res, "2026-11-29", "")
    second, _ = rt_mod.activity_notice(res, "2026-11-29", note)
    assert "行为推断" in first and "2 状态 / 1 候选" in first
    assert second is not None, "有产出时照旧每次都打印"


# ── 2. 查询失败也要留 status 读数（⛔ ran=false 掩盖）────────────────────────

class _Cfg:
    tz_offset_hours = 8
    activity_window_minutes = 15
    pir_debounce_sec = 0
    activity_conf_threshold = 0.6
    rooms = {}


class _BrokenStore:
    def query_events(self, **kw):
        raise RuntimeError("database is locked")


class _FakeRT:
    def __init__(self, store):
        self.config = _Cfg()
        self.store = store


def test_query_failure_is_visible_in_status():
    svc = ActivityInferenceService(_FakeRT(_BrokenStore()))
    res = svc.run()
    assert res["ok"] is False and "查询失败" in res["error"]

    st = svc.status()
    assert st["ran"] is True, "跑了就必须 ran=true，否则与「任务没在跑」不可区分"
    assert st["ok"] is False
    assert "查询失败" in st["error"]
    assert st["scanned"] == 0 and st["persisted"] == 0


# ── 3. observed_days 取数源 ─────────────────────────────────────────────────

class _HabitStore:
    def __init__(self, events, states):
        self._events = events
        self._states = states
        self.event_calls = []
        self.state_calls = []

    def list_behavior_events(self, member=None, day_from=None, limit=5000, lock_timeout=None):
        self.event_calls.append({"member": member, "day_from": day_from})
        return [e for e in self._events if (member is None or e.get("member") == member)]

    def list_behavior_states(self, since=None, limit=100, lock_timeout=None):
        self.state_calls.append({"since": since})
        return list(self._states)


def test_observed_days_prefers_raw_behavior_events():
    """`behavior_states` 空（现网实况）但 `behavior_events` 有 4 天 ⇒ 必须算 4 天。"""
    import asyncio

    from memory_agent.mcp_server import count_observed_days

    events = [{"member": "lidicn", "server_ts": f"2026-11-{d}T10:00:00"} for d in (20, 21, 22, 23)]
    events.append({"member": "lidicn", "server_ts": "2026-11-23T18:00:00"})  # 同日第二条：不重复计
    store = _HabitStore(events, states=[])

    days, by = asyncio.run(count_observed_days(store, "lidicn", "2026-11-01T00:00:00"))
    assert days == 4, f"散布在 4 个自然日却报了 {days} 天"
    assert by == {"behavior_events": 4, "behavior_states": 0}
    assert store.event_calls[0]["member"] == "lidicn", "成员过滤必须下推（⛔ 取完再筛）"


def test_observed_days_union_of_both_sources_and_member_filtered():
    import asyncio

    from memory_agent.mcp_server import count_observed_days

    events = [{"member": "lidicn", "server_ts": "2026-11-20T10:00:00"}]
    states = [
        {"member": "lidicn", "ts": "2026-11-20T11:00:00"},   # 与事件同日 ⇒ 去重
        {"member": "lidicn", "ts": "2026-11-21T11:00:00"},   # 仅状态源有的那一天
        {"member": "someone_else", "ts": "2026-11-22T11:00:00"},  # 别人的状态⛔ 计入
    ]
    store = _HabitStore(events, states)

    days, by = asyncio.run(count_observed_days(store, "lidicn", "2026-11-01T00:00:00"))
    # 并集＝11-20（两源同日，只算一次）＋11-21（仅状态源）＝2 天；
    # 分项照实报：事件源 1 天、状态源 2 天（11-20 与 11-21）
    assert days == 2
    assert by == {"behavior_events": 1, "behavior_states": 2}


# ── 4. xbox 模板口径（不是游戏时长）─────────────────────────────────────────

def test_xbox_template_text_does_not_claim_playtime():
    from memory_agent.templates import BUILTIN_INSIGHTS

    tpl = next(t for t in BUILTIN_INSIGHTS if t.id == "xbox_daily_usage")
    assert "在位" in tpl.name
    assert "在位" in tpl.interpretation
    assert "≠" in tpl.interpretation or "不等于" in tpl.interpretation
    # 名字与解读都⛔ 把「累计游戏 X」当作结论
    assert "游戏时长" not in tpl.name
    assert "累计游戏约" not in tpl.interpretation
    assert "待机" in tpl.description or "不等于" in tpl.description


# ── 5. 标签面：子串误标必须绝迹（2026-11-29 现网 90% door / 100% computer 误标）──

def test_tags_of_does_not_substring_match_inside_words():
    from memory_agent.insights.utils import tags_of

    # indoor 里含 door；MAC 段 1d0pcleggek01 里含 pc —— 都不许再被标成活动信号
    assert "door" not in tags_of("sensor.xiaomi_cn_123456_indoor_pipe_temp_1", "")
    assert "computer" not in tags_of("sensor.xiaomi_cn_1d0pcleggek01_th", "")
    # 真信号仍要命中
    assert "door" in tags_of("binary_sensor.lumi_contact_magnet_1", "")
    assert "door" in tags_of("binary_sensor.door_contact_1", "")
    assert "presence" in tags_of("binary_sensor.motion_1", "")
    assert "media" in tags_of("media_player.tv_main", "")
    # 2026-11-29 回归：`media_player` 不含点，被整段匹配漏掉 ⇒ media 标签全灭。
    # 现网电视实体就是这种形状（域 media_player + 下划线尾巴）。
    assert "media" in tags_of("media_player.xiaomi_rmh1_6103_play_control", "")
    assert "light" in tags_of("light.ceiling_1", "")
    assert "cover" in tags_of("cover.curtain_1", "")
    assert "climate" in tags_of("climate.ac_living", "")
    assert "appliance" in tags_of("switch.plug_1", "")
    # 普通传感器不该被贴上任何活动标签
    assert tags_of("sensor.humidity_1", "") == set()


# ── 6. 规则可达性：缺 tag 的规则必须点名（J1 三重原因之一）────────────────────

def test_run_reports_rules_that_structurally_cannot_fire(tmp_path):
    import json

    class _EvStore:
        db_path = str(tmp_path / "ma.db")

        def query_events(self, start=None, end=None, order=None, limit=5000):
            return [
                {"entity_id": "binary_sensor.door_contact_1", "new_state": "on",
                 "room": "书房", "ts": "2026-11-29T10:00:00"},
                {"entity_id": "light.ceiling_1", "new_state": "on",
                 "room": "书房", "ts": "2026-11-29T10:01:00"},
            ]

        def recent_presence(self, since_iso):
            return []

    svc = ActivityInferenceService(_FakeRT(_EvStore()))
    res = svc.run()
    assert res["ok"] is True
    # 两条依赖 climate 的规则 24h 内不可能命中；「房间移动」只依赖 door，不该被点名
    assert "书房工作" in res["unreachable_rules"]
    assert "就寝" in res["unreachable_rules"]
    assert res["rule_tag_gaps"]["书房工作"] == ["climate", "computer"]
    assert "房间移动" not in res["unreachable_rules"]
    assert res["tag_histogram"].get("door") == 1

    # 只读快照：⛔ 依赖进主进程，`docker exec cat` 就能取
    snap = json.loads(open(svc.status_snapshot_path(), encoding="utf-8").read())
    assert snap["ran"] is True and snap["ok"] is True
    assert snap["scanned"] == 2
    assert "书房工作" in snap["unreachable_rules"]


def test_status_snapshot_survives_query_failure(tmp_path):
    """查询失败也要落快照（⛔ 让只读取数只有「没有这个文件」一种失败形状）。"""
    import json

    class _BrokenStore:
        db_path = str(tmp_path / "ma.db")

        def query_events(self, **kw):
            raise RuntimeError("database is locked")

    svc = ActivityInferenceService(_FakeRT(_BrokenStore()))
    svc.run()
    snap = json.loads(open(svc.status_snapshot_path(), encoding="utf-8").read())
    assert snap["ran"] is True and snap["ok"] is False
    assert "查询失败" in snap["error"]