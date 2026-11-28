#!/usr/bin/env python3
"""量 `get_automation_context` 的端到端与逐源耗时（只读量具，⛔ 改任何数据/配置）。

背景（2026-11-29 测2 判读）：现网单次最坏 **12470ms**（MCP-SLOW），常态 1.2–1.4s，
被打穿的是 AF 的 10s 传输窗。门面已改成两阶段预算（各 3s）＋共享一次事件快照＋
store 读路径等锁上限；本量具就是验「改完之后端到端还在不在窗内」的那把尺。

它直接调 `memory_agent.mcp_server.build_automation_context`（MCP 工具的实现体），
所以不需要令牌、不需要走 HTTP，也不碰任何写路径。

用法（容器内由执行方跑；Bot ⛔ 碰容器，只出命令与解读）：
    docker exec memory-agent python /app/tools/measure_automation_context.py --n 50
    docker exec memory-agent python /app/tools/measure_automation_context.py --n 50 --json

判读：
- **P1 判据**：end_to_end p95 < 8s 且 max < 9s（AF 窗 10s，留 1s）。
- `degraded` 非 0 说明有源在降级——按 source 看是哪一路（超时/失败），⛔ 只盯总耗时。
- `timings_ms` 是门面自己记的逐源耗时；某源 p95 明显高于其它源 ⇒ 下一次优化的候选。

量具纪律：计时必须在事件环**内部**取。包在 `asyncio.run()` 外面的计时会把
「已被预算放弃、但在默认线程池里还在跑的慢线程」算进来（实测能把 3s 的调用记成 8s）。
本脚本用一次 `asyncio.run` 跑完 N 次、内部逐次计时，并在末尾放行桩线程（这里没有桩）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time


def _pct(values: list[float], q: float):
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


async def _measure(n: int, room: str, member_id: str):
    from memory_agent.mcp_server import build_automation_context
    from memory_agent.runtime import get_runtime

    rt = get_runtime()
    rows = []
    for _ in range(max(1, n)):
        t0 = time.perf_counter()
        out = await build_automation_context(rt, room, member_id, 30)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        rows.append({
            "ms": elapsed_ms,
            "timings": out.get("timings_ms") or {},
            "degraded": [d.get("source") for d in (out.get("degraded") or [])],
            "partial": bool(out.get("partial")),
            "ok": bool(out.get("ok")),
        })
    return rows


def _summary(rows):
    total = [r["ms"] for r in rows]
    per = {}
    for key in ("behavior_state", "presence", "coverage",
                "events_snapshot", "prediction", "intent"):
        vals = [float((r["timings"] or {}).get(key) or 0.0) for r in rows]
        per[key] = {"p50": _pct(vals, 0.5), "p95": _pct(vals, 0.95), "max": max(vals) if vals else None}
    degraded_counts: dict[str, int] = {}
    for r in rows:
        for src in r["degraded"]:
            degraded_counts[src] = degraded_counts.get(src, 0) + 1
    return {
        "n": len(rows),
        "end_to_end_ms": {
            "p50": _pct(total, 0.5),
            "p95": _pct(total, 0.95),
            "max": max(total) if total else None,
            "mean": statistics.fmean(total) if total else None,
        },
        "per_source_ms": per,
        "degraded_counts": degraded_counts,
        "partial_count": sum(1 for r in rows if r["partial"]),
        "fail_count": sum(1 for r in rows if not r["ok"]),
    }


def _print(summary):
    e2e = summary["end_to_end_ms"]
    print(f"n={summary['n']}  end_to_end: p50={e2e['p50']:.0f}ms "
          f"p95={e2e['p95']:.0f}ms max={e2e['max']:.0f}ms")
    print("P1 判据 p95<8000ms ∧ max<9000ms →",
          "PASS" if (e2e["p95"] < 8000 and e2e["max"] < 9000) else "FAIL")
    print(f"partial={summary['partial_count']} fail={summary['fail_count']} "
          f"degraded={summary['degraded_counts'] or '{}'}")
    print(f"{'source':<16}{'p50':>9}{'p95':>9}{'max':>9}")
    for key, v in summary["per_source_ms"].items():
        print(f"{key:<16}{v['p50']:>9.1f}{v['p95']:>9.1f}{v['max']:>9.1f}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="get_automation_context 端到端与逐源耗时（只读）")
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--room", default="")
    ap.add_argument("--member", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    rows = asyncio.run(_measure(args.n, args.room, args.member))
    summary = _summary(rows)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        _print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())