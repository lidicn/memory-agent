#!/usr/bin/env python3
"""三枚「重查询」的分段计时量具（**只读**：不改数据、不改配置、不写库）。

背景（2026-11-30 链主实测，f7cb141 现网容器、n=2）：`audit_rule_recall(14d)`≈24s（稳定）、
`get_data_quality(30d)` 8.6–14.7s（擦边波动）、`data_coverage(7d)`≈0.8s。本量具用来回答
「24s 花在哪」，以及跑 audit 时日志里 `[Store] _db 持锁 4.7s…已释放` 是不是取数造成的。

它在**本进程内**直接构造 Store＋InsightService＋ActivityInferenceService（不依赖主进程
单例），所以 `docker exec` 也能跑；但请只在**只读**前提下用：默认不 persist、不写任何表。

用法（容器内，执行方跑；Bot ⛔ 碰容器）：
    docker exec memory-agent python /app/tools/measure_slow_queries.py --n 2
    docker exec memory-agent python /app/tools/measure_slow_queries.py --n 2 --json

分段口径（每段都是**同一批数据**上真实调用，⛔ 估算）：
    fetch   → `_iter_events`：`iter_all_events` 分页调用 `store.query_events`（每页 = 一次
              全表扫描 + ORDER BY + OFFSET；audit 侧还会 `exclude_domains`）
    prepare → `_prepare_events`：逐事件 `tags_of` + PIR 去抖
    match   → `_match_rule`：逐（规则×天）序列匹配
    rest    → 按天聚合/召回统计/去重（总量减去前三段）
    lock_db → `store.query_events` 的累计耗时（= 真实持业务锁的时间），并给出调用次数
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import types
from typing import Any


def _pkg(*parts):
    from pathlib import Path
    return str(Path(*parts))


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
    ins = InsightService(store, cfg)
    rt = types.SimpleNamespace(config=cfg, store=store, insights=ins, semantic_dedup=None)
    act = ActivityInferenceService(rt)
    return cfg, store, ins, act, rt


def _wrap(obj, name: str, stats: dict, key: str):
    """包住 obj.name 计时并把调用次数/累计毫秒记进 stats[key]。"""
    original = getattr(obj, name)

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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="audit/data_quality/coverage 分段计时（只读）")
    ap.add_argument("--n", type=int, default=2)
    ap.add_argument("--audit-days", type=int, default=14)
    ap.add_argument("--quality-days", type=int, default=30)
    ap.add_argument("--coverage-days", type=int, default=7)
    ap.add_argument("--db", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    cfg, store, ins, act, rt = _build(args.db)
    stats: dict[str, Any] = {}
    _wrap(act, "_iter_events", stats, "fetch")
    _wrap(act, "_prepare_events", stats, "prepare")
    _wrap(act, "_match_rule", stats, "match")
    _wrap(store, "query_events", stats, "db")

    out = {
        "db_ms_note": "db_ms = store.query_events 累计（≈真实持业务锁时间），db_max_ms = 单次最长",
        "audit": _run_audit(act, store, args.audit_days, stats, max(1, args.n)),
        "data_quality": _run_quality(ins, args.quality_days, max(1, args.n)),
        "coverage": _run_coverage(ins, args.coverage_days, max(1, args.n)),
    }
    store.close()

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    for name in ("audit", "data_quality", "coverage"):
        print(f"== {name} ==")
        for row in out[name]:
            print("  " + "  ".join(f"{k}={v}" for k, v in row.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())