#!/usr/bin/env python3
"""量「get_automation_context 四源耗时」的只读量具（⛔ 写任何数据、⛔ 改配置）。

为什么需要它：AF 侧报该工具「间歇上游超时」。MA 侧这个工具**没有逐源超时**，只有
`mcp_server` 在每次工具调用外层套的统一 `asyncio.wait_for(…, 120.0)`；所以「谁慢、
慢多少、哪一源在抖」只能靠同一批读数，⛔ 靠猜。本量具复刻该工具内部对五个源的**真实
调用形状**（同函数、同参数、同线程模型）：

    behavior_state → store.list_behavior_states(since=…, limit=200)
    presence       → store.recent_presence(since_iso=…, room=…, limit=200)
    coverage       → insights.data_coverage(days=7)      ← 7 天逐日覆盖，常态最重
    prediction     → store.list_behavior_events(limit=5000) + 预测统计
    intent         → store.list_behavior_events(limit=5000) + 意图规则匹配

**两点结构事实（读数的解释前提，不是异常）**：
1. `prediction` 与 `intent` 各自完整取一次 5000 条行为事件——同一个工具里取两遍，
   当前实现⛔ 共享快照，所以「两源各自≈一次 5000 行扫描」是设计现状。
2. `behavior_state/presence/coverage` 三源在工具里是 `asyncio.gather` 并发，所以
   **整工具耗时≈max(这三源)+prediction+intent**，不是五源求和。

用法（容器内由执行方跑；Bot ⛔ 碰容器，只出命令与解读）：
    docker exec memory-agent python /app/tools/measure_automation_context.py --n 12
    docker exec memory-agent python /app/tools/measure_automation_context.py --n 12 --json

本机（PYTHONPATH=src 且 runtime 已装配时）同理：`python tools/measure_automation_context.py --n 3`

判读：
- 逐源 p95 决定「哪一源该动」；某源 `err>0` 说明该源在抛（工具会把该源降级成
  `ok:false` 写进结果，而整体仍 `ok:true`——静默降级）。
- 若 `end_to_end` 的 p95 接近 120s 上限 ⇒ MA 侧执行窗自己就快撞墙，⛔ 只怪 AF 传输窗；
  若 `end_to_end` 的 p95 远小于 AF 报的超时窗却被 AF 判超时 ⇒ 该动的是 AF 传输窗。
"""

from __future__ import annotations

import argparse
import asyncio
import json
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


async def _timeit_to_thread(fn, /, *args, **kwargs):
    """(毫秒, 异常文本或 None)。同 asyncio.to_thread，异常不外抛——超时/报错本身就是读数。"""
    t0 = time.perf_counter()
    err = None
    try:
        await asyncio.to_thread(fn, *args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 量具：失败也是读数
        err = f"{type(exc).__name__}: {exc}"
    return (time.perf_counter() - t0) * 1000.0, err


async def _collect(args):
    from memory_agent.runtime import get_runtime

    rt = get_runtime()
    store, ins = rt.store, rt.insights
    tz = float(getattr(rt.config, "tz_offset_hours", 8) or 8)

    import datetime as _dt

    _tz = _dt.timezone(_dt.timedelta(hours=tz))
    now = _dt.datetime.now(_tz)
    since_presence = (now - _dt.timedelta(hours=24)).isoformat(timespec="seconds")
    since_states = (now - _dt.timedelta(hours=2)).isoformat(timespec="seconds")

    from memory_agent.behavior_predictor import predict_arrival_time, predict_daily_routine
    from memory_agent.intent_inference import infer_intent_sequence

    def _prediction():
        events = store.list_behavior_events(limit=5000)
        if not events:
            return 0
        person = "lidicn"
        predict_arrival_time(events, person, tz_offset_hours=tz)
        predict_daily_routine(events, person, tz_offset_hours=tz)
        return len(events)

    def _intent():
        events = store.list_behavior_events(limit=5000)
        if not events:
            return 0
        infer_intent_sequence(events, person=None, max_intents=3)
        return len(events)

    perf = {k: [] for k in ("behavior_state", "presence", "coverage",
                            "prediction", "intent", "gather_max")}
    errs = {k: 0 for k in perf}
    event_rows = 0

    for _ in range(max(1, int(args.n))):
        got = await asyncio.gather(
            _timeit_to_thread(store.list_behavior_states, since=since_states, limit=200),
            _timeit_to_thread(store.recent_presence, since_iso=since_presence,
                              room=args.room or None, limit=200),
            _timeit_to_thread(ins.data_coverage, days=7),
        )
        for key, (ms, err) in zip(("behavior_state", "presence", "coverage"), got):
            perf[key].append(ms)
            if err:
                errs[key] += 1
        perf["gather_max"].append(max(ms for ms, _e in got))

        ms, err = await _timeit_to_thread(_prediction)
        perf["prediction"].append(ms)
        if err:
            errs["prediction"] += 1

        ms, err = await _timeit_to_thread(_intent)
        perf["intent"].append(ms)
        if err:
            errs["intent"] += 1

    return perf, errs, event_rows, rt


async def _end_to_end(args, n: int):
    """整工具端到端（可达时）。走的是 MA 真实入口：server.call_tool。"""
    try:
        from memory_agent import mcp_server as _m

        tool = {"room": args.room, "member_id": args.member, "window_minutes": 30}
        samples, reason = [], None
        for _ in range(n):
            t0 = time.perf_counter()
            await asyncio.wait_for(_m.mcp_server.call_tool(
                "get_automation_context", tool, None), timeout=180.0)
            samples.append((time.perf_counter() - t0) * 1000.0)
        return samples, reason
    except Exception as exc:  # noqa: BLE001 - 不可达就如实报，⛔ 编数
        return [], f"{type(exc).__name__}: {exc}"


def _fmt(perf, errs, e2e, e2e_reason, n):
    lines = [f"n={n}（单位 ms）"]
    rows = [("behavior_state", "gather 并发之一"),
            ("presence", "gather 并发之一"),
            ("coverage", "gather 并发之一（data_coverage days=7）"),
            ("gather_max", "三源并发实际耗时（=max）"),
            ("prediction", "5000 事件扫描+统计"),
            ("intent", "5000 事件扫描+规则匹配")]
    lines.append(f"{'source':<16}{'p50':>9}{'p95':>9}{'max':>9}{'err':>5}  说明")
    for key, note in rows:
        v = perf.get(key) or []
        p50, p95 = _pct(v, 0.5), _pct(v, 0.95)
        lines.append(
            f"{key:<16}{(p50 or 0):>9.1f}{(p95 or 0):>9.1f}"
            f"{(max(v) if v else 0):>9.1f}{errs.get(key, 0):>5}  {note}")
    est = [((perf["gather_max"][i] if perf["gather_max"] else 0)
            + (perf["prediction"][i] if i < len(perf.get("prediction", [])) else 0)
            + (perf["intent"][i] if i < len(perf.get("intent", [])) else 0))
           for i in range(min(len(perf.get("gather_max", [])), n))]
    if est:
        lines.append(f"合计(估) max(三源)+prediction+intent：p50={_pct(est, 0.5):.1f} "
                     f"p95={_pct(est, 0.95):.1f} max={max(est):.1f}")
    if e2e:
        lines.append(f"end_to_end（server.call_tool 实打）p50={_pct(e2e, 0.5):.1f} "
                     f"p95={_pct(e2e, 0.95):.1f} max={max(e2e):.1f}")
    else:
        lines.append(f"end_to_end 不可达（如实记）：{e2e_reason}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="get_automation_context 四源耗时量具（只读）")
    ap.add_argument("--n", type=int, default=12)
    ap.add_argument("--room", default="")
    ap.add_argument("--member", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-e2e", action="store_true", help="跳过整工具端到端")
    args = ap.parse_args(argv)

    perf, errs, _rows, _rt = asyncio.run(_collect(args))
    e2e, e2e_reason = ([], "已跳过") if args.no_e2e else asyncio.run(_end_to_end(args, args.n))

    if args.json:
        print(json.dumps({
            "n": args.n,
            "ms": {k: {"p50": _pct(v, 0.5), "p95": _pct(v, 0.95),
                       "max": max(v) if v else None, "err": errs.get(k, 0)}
                   for k, v in perf.items()},
            "end_to_end": {"p50": _pct(e2e, 0.5), "p95": _pct(e2e, 0.95),
                           "max": max(e2e) if e2e else None,
                           "unavailable": e2e_reason},
        }, ensure_ascii=False, indent=2))
    else:
        print(_fmt(perf, errs, e2e, e2e_reason, args.n))
    return 0


if __name__ == "__main__":
    sys.exit(main())