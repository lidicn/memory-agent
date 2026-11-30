"""A 方案（keyset 游标分页）与 C 方案（读路径只读连接）的回归判据。

链主 2026-11-30 派单口径：
* A：行数不变 / 页数不变或更少 / `db_max_ms` 降 ⇒ 这里钉「行集逐行相同、游标排他、
  `(ts,id,domain)` 索引真的被规划器用上」；
* C：audit 期间 `_db` 持锁 ≤ 单页上限（目标 <1s）⇒ 这里钉「读不抢业务锁、写事务区
  里读仍看得见自己的未提交写」——后者是只读连接唯一的正确性风险。
"""

from __future__ import annotations

import threading
import time

import pytest

from memory_agent.insights.utils import iter_all_events
from memory_agent.store import Store


# ── A：keyset 分页 ─────────────────────────────────────────────────────────

def _seed(store: Store, n: int, *, exclude_domain: str = "sensor") -> tuple[str, str]:
    base = 1_700_000_000  # 固定基准，避免依赖 now()
    rows = []
    for i in range(n):
        # 每 2 行同一秒（制造 ts 相同、只能靠 id 决定先后）
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(base + i // 2))
        dom = exclude_domain if i % 11 == 0 else "light"
        rows.append({
            "entity_id": f"{'sensor' if dom == exclude_domain else 'light'}.e{i % 7}",
            "ts": ts,
            "room": "书房",
            "domain": dom,
            "old_state": "off",
            "new_state": "on",
        })
    store.insert_events(rows)
    start = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(base - 10))
    end = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(base + n))
    return start, end


def test_keyset_pagination_returns_every_row_exactly_once(tmp_path):
    """>5000 行（跨页）＋ 同秒并列：keyset 必须逐行齐全、按 (ts,id) 严格有序。"""
    st = Store(str(tmp_path / "ks.db"), tz_offset_hours=0.0)
    st.init_schema()
    start, end = _seed(st, 10_123)

    got = iter_all_events(
        st.query_events, start, end, 20_000,
        order="asc", exclude_domains=["sensor"],
    )
    expected_n = 10_123 - (10_123 + 10) // 11      # i % 11 == 0 的行归 sensor 域被排除
    assert len(got) == expected_n, f"跨页取数截断/超量：{len(got)} != {expected_n}"

    keys = [(r["ts"], r["id"]) for r in got]
    assert keys == sorted(keys), "keyset 结果必须按 (ts,id) 升序（同秒靠 id 稳定）"
    assert len({r["id"] for r in got}) == len(got), "游标分页出现重复行＝cursor 没生效"

    # 与 OFFSET 分页逐行对照（行集相同，页数相同或更少）
    expected, page, offset = [], 5000, 0
    while True:
        rows = st.query_events(start, end, limit=page, offset=offset,
                               order="asc", exclude_domains=["sensor"])
        expected.extend(rows)
        if len(rows) < page:
            break
        offset += page
    assert {r["id"] for r in got} == {r["id"] for r in expected}
    assert len(got) == len(expected)
    assert (len(got) + 4999) // 5000 <= (len(expected) + 4999) // 5000


def test_keyset_desc_takes_newest_and_is_strictly_ordered(tmp_path):
    """`order="desc"`（旧 `_iter_all_events(max_rows=5000, order="desc")` 的用法）。"""
    st = Store(str(tmp_path / "ks_desc.db"), tz_offset_hours=0.0)
    st.init_schema()
    start, end = _seed(st, 5_200)

    got = iter_all_events(st.query_events, start, end, 5_000, order="desc")
    assert len(got) == 5_000
    keys = [(r["ts"], r["id"]) for r in got]
    assert keys == sorted(keys, reverse=True)
    # 最新 5000 条：全量集合去掉最早 200 条
    all_ids = [r["id"] for r in st.query_events(start, end, limit=5000, order="asc")]
    assert {r["id"] for r in got}.isdisjoint({i for i in all_ids[:200]})


def test_iter_all_events_falls_back_to_offset_for_legacy_query_func():
    """桩 query_func 没有 cursor 形参 ⇒ 退回 OFFSET，行为与旧实现一致（⛔ 死循环）。"""
    rows = [{"id": f"r{i}", "ts": f"2026-01-01T00:00:{i % 60:02d}"} for i in range(12)]
    calls = []

    def fake(start, end, limit=5000, offset=0, **kw):
        calls.append((limit, offset))
        return rows[offset:offset + limit]

    out = iter_all_events(fake, "a", "b", 100)
    assert [r["id"] for r in out] == [r["id"] for r in rows]
    assert calls == [(5000, 0)]


def test_keyset_query_plan_uses_ts_id_domain_index(tmp_path):
    """索引没被用上时 keyset 会退化成「每页全量排序」——比 OFFSET 还慢，必须钉住。"""
    st = Store(str(tmp_path / "plan.db"), tz_offset_hours=0.0)
    st.init_schema()
    conn = st.connect()
    plan = conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM events WHERE ts >= ? AND ts <= ? "
        "AND (ts > ? OR (ts = ? AND id > ?)) ORDER BY ts ASC, id ASC LIMIT ?",
        ("2026-01-01T00:00:00", "2026-01-02T00:00:00",
         "2026-01-01T00:00:00", "2026-01-01T00:00:00", "x", 5000),
    ).fetchall()
    text = " ".join(str(r[3]) for r in plan)
    assert "idx_events_ts_id_domain" in text, text
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='events'"
    ).fetchall()}
    assert "idx_events_ts_id_domain" in names
    assert "idx_events_ts" not in names, "旧前缀索引应被迁移删掉（纯写放大）"


# ── C：读路径只读连接 ──────────────────────────────────────────────────────

def test_read_does_not_wait_for_business_lock(tmp_path):
    """别的线程持业务锁 1s 期间，读（query_events）必须照常返回，⛔ 排队。"""
    st = Store(str(tmp_path / "ro.db"), tz_offset_hours=0.0)
    st.init_schema()
    st.insert_events([{"entity_id": "light.a", "ts": "2026-01-01T00:00:00",
                       "room": "书房", "domain": "light",
                       "old_state": "off", "new_state": "on"}])
    held = threading.Event()
    release = threading.Event()

    def _hold():
        st._lock.acquire()
        try:
            held.set()
            release.wait(5.0)
        finally:
            st._lock.release()

    th = threading.Thread(target=_hold, daemon=True)
    th.start()
    try:
        assert held.wait(5.0)
        t0 = time.perf_counter()
        rows = st.query_events(limit=10)
        elapsed = time.perf_counter() - t0
        assert len(rows) == 1
        assert elapsed < 0.3, f"读路径仍在抢业务锁：{elapsed:.2f}s"
    finally:
        release.set()
        th.join(5.0)
        st.close()


def test_read_inside_write_transaction_sees_uncommitted_rows(tmp_path):
    """只读连接唯一的正确性风险：写事务区里读必须看见自己未提交的写。"""
    st = Store(str(tmp_path / "txn.db"), tz_offset_hours=0.0)
    st.init_schema()
    with st.transaction() as conn:
        conn.execute(
            "INSERT INTO events(id, ts, day, room, entity_id, domain, action, person,"
            " old_state, new_state, attrs_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("txn1", "2026-01-01T00:00:00", "2026-01-01", "书房", "light.a",
             "light", "state_changed", "", "off", "on", "{}"),
        )
        assert st.count_events() == 1, "事务区里读不到自己的未提交写＝读连接选错了"
        assert len(st.query_events(limit=10)) == 1
    assert st.count_events() == 1


def test_read_conn_is_per_thread_query_only_and_disabled_under_lock(tmp_path):
    st = Store(str(tmp_path / "ro2.db"), tz_offset_hours=0.0)
    st.init_schema()
    ro1 = st._read_conn()
    assert ro1 is not None and st._read_conn() is ro1, "同线程应复用只读连接"
    with pytest.raises(Exception):
        ro1.execute(
            "INSERT INTO events(id, ts, day, entity_id) VALUES('x','t','d','e')")
    with st._lock:
        assert st._read_conn() is None, "持锁线程必须退回共享连接"


def test_memory_store_falls_back_and_still_reads():
    """`:memory:` 没有可共享的只读句柄 ⇒ 退回共享连接（旧行为），读照常。"""
    st = Store(":memory:", tz_offset_hours=8.0)
    st.init_schema()
    assert st.db_query("SELECT 1 AS a") == [{"a": 1}]
    st.close()
