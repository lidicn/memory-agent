#!/usr/bin/env python3
"""三枚「重查询」的分段计时量具（**只读**：不改数据、不改配置、不写库）。

背景（2026-11-30 链主实测，f7cb141 现网容器、n=2）：`audit_rule_recall(14d)`≈24s（稳定）、
`get_data_quality(30d)` 8.6–14.7s（擦边波动）、`data_coverage(7d)`≈0.8s。本量具用来回答
「24s 花在哪」，以及跑 audit 时日志里 `[Store] _db 持锁 4.7s…已释放` 是不是取数造成的。

它在**本进程内**直接构造 Store＋InsightService＋ActivityInferenceService（不依赖主进程
单例），所以 `docker exec` 也能跑；但请只在**只读**前提下用：默认不 persist、不写任何表。

用法（容器内，执行方跑；Bot ⛔ 碰容器）：
    # ✅ 推荐：先在只读连接上做一份一致快照，量快照（现网主库零影响、任意时段可跑）
    docker exec memory-agent python /app/tools/measure_slow_queries.py --n 2 --copy-db
    # 低峰窗口直接量主库（必须先显式确认；白天跑会被工具拒绝）
    docker exec memory-agent python /app/tools/measure_slow_queries.py --n 2 --allow-prod
    docker exec memory-agent python /app/tools/measure_slow_queries.py --n 2 --json
    # get_device_usage 单测（2026-11-30 prior 单行化后的复测口）
    docker exec memory-agent python /app/tools/measure_slow_queries.py --n 2 \
        --only device_usage --usage-room 书房 --usage-days 1 --json

2026-11-30 受挫记录（链主现场）：直接量主库时 audit 分段把 `_db` 持锁 **175.2s**，
被按 PID 清理——量具本身也会拖生产。所以默认拒绝量活库主库。

分段口径（每段都是**同一批数据**上真实调用，⛔ 估算）：
    fetch   → `_iter_events`：`iter_all_events` 分页调用 `store.query_events`
    prepare → `_prepare_events`：逐事件 `tags_of` + PIR 去抖
    match   → `_match_rule`：逐（规则×天）序列匹配
    rest    → 按天聚合/召回统计/去重（总量减去前三段）
    db_ms   → `store.query_events` 累计耗时；db_max_ms = 单次最长（2026-11-30 起读路径
              走只读连接，这一列**不再等于持业务锁时间**，只作页耗时上限）
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
from typing import Any


def _pkg(*parts):
    from pathlib import Path
    return str(Path(*parts))


def _live_db_path(default: str = "/data/memory_agent.db") -> str:
    """现网配置里的库路径（不构造 Store，只读配置）。"""
    try:
        from memory_agent.config import Config
        return getattr(Config.load(), "db_path", "") or default
    except Exception:  # noqa: BLE001 —— 配置坏了也不能让量具直接炸
        return default


def _copy_db(src: str, dst: str) -> float:
    """用 SQLite 在线备份 API 从**只读连接**拷一份一致快照，返回耗时秒数。

    备份读的是已提交快照（WAL 下不影响写者），拷完在对端建索引/统计全都不碰主库。
    """
    from pathlib import Path
    uri = Path(src).resolve().as_uri() + "?mode=ro"
    t0 = time.perf_counter()
    src_conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        dst_conn = sqlite3.connect(dst)
        try:
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode=WAL")
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    return time.perf_counter() - t0


def _build(db_path: str = ""):
    """构造 cfg / store / insights / activity（不启动 runtime、不建后台任务）。

    注意用的是 **runtime 同款** `memory_agent.insights.InsightService`（门面）——
    `insights_legacy.InsightService` 是旧类，构造函数参数顺序与内部实现都不同，
    量错类等于量了另一条路径。
    """
    from memory_agent.activity_inference import ActivityInferenceService
    from memory_agent.config import Config
    from memory_agent.insights import InsightService
    from memory_agent.store import Store

    cfg = Config.load()
    path = db_path or getattr(cfg, "db_path", "") or "/data/memory_agent.db"
    # 量具要量的是同一个库：门面内部（repo）也从 cfg.db_path 取路径，
    # 不同步会出现「audit 量的是 A 库、data_quality 量的是 B 库」的假读数。
    try:
        object.__setattr__(cfg, "db_path", path)
    except Exception:  # noqa: BLE001 - 不可变配置就按原路径，命令行需自行对齐
        pass
    store = Store(path, tz_offset_hours=float(getattr(cfg, "tz_offset_hours", 8) or 8))
    # 2026-11-30：先造 rt 再构造门面，并把它注进去。否则 `get_data_quality` 的
    # agent_memory 那格会走 `get_runtime()` 把整个 runtime 冷启（chroma）——
    # 量出来 106s 全是「建第二个 runtime」，不是产品耗时（真实主进程 158ms）。
    rt = types.SimpleNamespace(config=cfg, store=store, insights=None,
                               semantic_dedup=None)
    ins = InsightService(store, cfg, rt=rt)
    rt.insights = ins
    act = ActivityInferenceService(rt)
    return cfg, store, ins, act, rt


def _wrap(obj, name: str, stats: dict, key: str):
    """包住 obj.name 计时并把调用次数/累计毫秒记进 stats[key]。

    ⚠️ 必须 `functools.wraps`：量具包装后 `query_events` 变成 `*a, **kw` 的普通函数，
    `inspect.signature` 看不见 `cursor` 形参，`iter_all_events` 会判定「不支持游标」
    退回 OFFSET——**量的就不是线上那条路了**（2026-11-30 实测：包装后 68.3s，
    未包装 2.7s，差的正是 A 方案）。`wraps` 写入 `__wrapped__`，签名还原。
    """
    original = getattr(obj, name)

    @functools.wraps(original)
    def timed(*a, **kw):
        t0 = time.perf_counter()
        try:
            return original(*a, **kw)
        finally:
            ms = (time.perf_counter() - t0) * 1000.0
            ent = stats.setdefault(key, {"calls": 0, "ms": 0.0, "max_ms": 0.0})
            ent["calls"] += 1
            ent["ms"] += ms
            ent["max_ms"] = max(ent["max_ms"], ms)

    setattr(obj, name, timed)
    return original


def _run_audit(act, store, days: int, stats: dict, n: int) -> list[dict]:
    rows = []
    for _ in range(n):
        for k in ("fetch", "prepare", "match", "db"):
            stats.pop(k, None)
        t0 = time.perf_counter()
        res = act.audit_rule_recall(days=days, persist=False)
        total = (time.perf_counter() - t0) * 1000.0
        rest = total - sum(stats.get(k, {}).get("ms", 0.0)
                           for k in ("fetch", "prepare", "match"))
        rows.append({
            "ok": res.get("ok"),
            "total_ms": round(total, 1),
            "fetch_ms": round(stats.get("fetch", {}).get("ms", 0.0), 1),
            "prepare_ms": round(stats.get("prepare", {}).get("ms", 0.0), 1),
            "match_ms": round(stats.get("match", {}).get("ms", 0.0), 1),
            "match_calls": stats.get("match", {}).get("calls", 0),
            "rest_ms": round(max(0.0, rest), 1),
            "db_ms": round(stats.get("db", {}).get("ms", 0.0), 1),
            "db_calls": stats.get("db", {}).get("calls", 0),
            "db_max_ms": round(stats.get("db", {}).get("max_ms", 0.0), 1),
            "gaps": len(res.get("gaps") or []),
        })
    return rows


def _run_quality(ins, days: int, n: int) -> list[dict]:
    """拆件：核心质量统计 vs agent 记忆镜像（chroma）。

    门面 `get_data_quality` = `core.data_quality(tr)` + `_agent_memory_health()`；
    后者摸 chroma，是「8.6s↔14.7s 波动」的重点嫌疑，所以分开计时。
    """
    rows = []
    for _ in range(n):
        core_ms = [0.0]
        mem_ms = [0.0]

        orig_core = ins.core.data_quality

        def timed_core(tr, _o=orig_core):
            t0 = time.perf_counter()
            try:
                return _o(tr)
            finally:
                core_ms[0] = (time.perf_counter() - t0) * 1000.0

        ins.core.data_quality = timed_core
        orig_mem = getattr(ins, "_agent_memory_health", None)
        if orig_mem is not None:
            def timed_mem(_o=orig_mem):
                t0 = time.perf_counter()
                try:
                    return _o()
                finally:
                    mem_ms[0] = (time.perf_counter() - t0) * 1000.0

            ins._agent_memory_health = timed_mem
        t0 = time.perf_counter()
        res = ins.get_data_quality(days=days)
        total = (time.perf_counter() - t0) * 1000.0
        ins.core.data_quality = orig_core
        if orig_mem is not None:
            ins._agent_memory_health = orig_mem
        rows.append({
            "ok": res.get("ok"),
            "total_ms": round(total, 1),
            "core_ms": round(core_ms[0], 1),
            "agent_memory_ms": round(mem_ms[0], 1),
            "agent_memory_ok": (res.get("agent_memory") or {}).get("ok"),
            "rest_ms": round(max(0.0, total - core_ms[0] - mem_ms[0]), 1),
        })
    return rows


def _run_coverage(ins, days: int, n: int) -> list[dict]:
    rows = []
    for _ in range(n):
        t0 = time.perf_counter()
        res = ins.data_coverage(days=days)
        rows.append({"ok": res.get("ok"), "total_ms": round((time.perf_counter() - t0) * 1000.0, 1)})
    return rows


def _run_device_usage(ins, days: int, n: int, room: str) -> list[dict]:
    """`get_device_usage` 的端到端耗时（2026-11-30：prior 单行化后的复测口）。

    口径与 AF 直连一致：`device_usage(room=…, days=…)`——不传 entity_id，走房间解析。
    `data_truncated` 一并带出：它证明「未读全」已经显式，而不是只看耗时。
    """
    rows = []
    for _ in range(n):
        t0 = time.perf_counter()
        res = ins.device_usage(room=room, days=days)
        total = (time.perf_counter() - t0) * 1000.0
        rows.append({
            "ok": res.get("ok"),
            "total_ms": round(total, 1),
            "device_count": res.get("device_count"),
            "total_on_seconds": res.get("total_on_seconds"),
            "data_truncated": res.get("data_truncated"),
            "room": room,
            "days": days,
        })
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="audit/data_quality/coverage 分段计时（只读）")
    ap.add_argument("--n", type=int, default=2)
    ap.add_argument("--audit-days", type=int, default=14)
    ap.add_argument("--quality-days", type=int, default=30)
    ap.add_argument("--coverage-days", type=int, default=7)
    ap.add_argument("--db", default="", help="库路径（默认取配置里的现网库）")
    ap.add_argument("--copy-db", nargs="?", const="", default=None, metavar="DEST",
                    help="先做一致快照再量快照（DEST 省略则落到系统临时目录）")
    ap.add_argument("--allow-prod", action="store_true",
                    help="允许直接量现网主库（只应在低峰窗口用）")
    ap.add_argument("--only", default="",
                    help="只量其中几枚（逗号分隔：audit,data_quality,coverage,device_usage；默认前三）")
    ap.add_argument("--usage-room", default="书房",
                    help="device_usage 的房间（默认书房＝AF 报 8.5s 的那一档）")
    ap.add_argument("--usage-days", type=int, default=1)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    live = _live_db_path()
    src = args.db or live
    if not args.allow_prod and args.copy_db is None and os.path.abspath(src) == os.path.abspath(live):
        print("拒绝：默认不在现网主库上跑长量具（2026-11-30 实测把 `_db` 持锁 175.2s）。\n"
              "  候选：① --copy-db （只读连接做快照后量快照，任意时段可跑，推荐）\n"
              "        ② --allow-prod （低峰窗口，显式确认直接量主库）",
              file=sys.stderr)
        return 2

    provenance: dict[str, Any] = {"live_db": live, "measured_db": src, "copied": False}
    if args.copy_db is not None:
        dest = args.copy_db or os.path.join(
            tempfile.gettempdir(), f"ma_measure_{int(time.time())}.db")
        copy_s = _copy_db(src, dest)
        provenance.update({"copied": True, "copy_dest": dest,
                           "copy_seconds": round(copy_s, 1)})
        src = dest
        provenance["measured_db"] = src

    cfg, store, ins, act, rt = _build(src)
    stats: dict[str, Any] = {}
    _wrap(act, "_iter_events", stats, "fetch")
    _wrap(act, "_prepare_events", stats, "prepare")
    _wrap(act, "_match_rule", stats, "match")
    _wrap(store, "query_events", stats, "db")

    try:
        provenance["db_bytes"] = os.path.getsize(src) if os.path.isfile(src) else None
    except OSError:
        provenance["db_bytes"] = None

    only = {s.strip() for s in args.only.split(",") if s.strip()} or {
        "audit", "data_quality", "coverage"}
    out: dict[str, Any] = {
        "provenance": provenance,
        "db_ms_note": ("db_ms = store.query_events 累计耗时；db_max_ms = 单次最长。"
                       "2026-11-30 起读路径走只读连接，这一列不再等于持业务锁时间"),
    }
    if provenance.get("copied"):
        # 2026-11-30 现场：副本落在 NAS 数据盘（474MB 写 35s ≈ 13MB/s），
        # data_quality 的整窗扫描（quality_counts/day_counts/entity_stats 各扫一遍）
        # 会被冷读放大到分钟级——那是在量磁盘，不是在量代码。
        out["copy_note"] = ("副本在数据盘上冷读很慢：data_quality 的整窗扫描会被放大，"
                            "建议 audit 用副本、data_quality 在低峰直量主库"
                            "（--allow-prod；读路径已是只读连接，不持业务锁）")
    if "audit" in only:
        out["audit"] = _run_audit(act, store, args.audit_days, stats, max(1, args.n))
    if "data_quality" in only:
        out["data_quality"] = _run_quality(ins, args.quality_days, max(1, args.n))
    if "coverage" in only:
        out["coverage"] = _run_coverage(ins, args.coverage_days, max(1, args.n))
    if "device_usage" in only:
        out["device_usage"] = _run_device_usage(
            ins, args.usage_days, max(1, args.n), args.usage_room)
    store.close()

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print(f"== provenance == {json.dumps(provenance, ensure_ascii=False)}")
    if out.get("copy_note"):
        print(f"== note == {out['copy_note']}")
    for name in ("audit", "data_quality", "coverage", "device_usage"):
        if name not in out:
            continue
        print(f"== {name} ==")
        for row in out[name]:
            print("  " + "  ".join(f"{k}={v}" for k, v in row.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())