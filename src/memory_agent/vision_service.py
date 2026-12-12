"""视觉识别服务：go2rtc 取帧 + doubao 多模态识别 + 光线门槛与节流

对应 docs/vision-behavior-spec.md。职责边界：
- 本服务是「何时调 VLM」节流策略的唯一持有者（spec §2）；
- 光线门槛（房间开灯才轮询）位于节流链**最前**，先于冷却/去重/上限，
  在拉帧之前拦截，省 go2rtc 4~13s 等待与 VLM 调用费用；
- TV 上报的身份直接采信（端侧 ArcFace），无 TV 房间由 VLM 输出外观描述。

失败语义（spec §10）：豆包挂了只影响「在干嘛」，不得影响事件入库与既有功能；
任何失败都降级为缺数据（status=vlm_failed 落库留痕），不抛出到请求链路。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import time
import uuid
import urllib.parse
from typing import Any

import httpx

from .day_bounds import LONG_WINDOW_MAX, clamp_days
from .face_node_registry import FaceNodeRegistry
from .store import now_local
from .task_registry import task_registry
from datetime import timedelta

_logger = logging.getLogger(__name__)

# 豆包失败退避：60s 起指数翻倍，上限 30 分钟
_BACKOFF_BASE_S = 60
_BACKOFF_MAX_S = 1800
# 房间灯态查询缓存 TTL（秒），避免高频触发打爆 HA REST
_LIGHT_CACHE_TTL_S = 10
_ON_STATES = frozenset({"on", "open", "playing"})


def _insight_id(session_id: str, alert_type: str, day: str) -> str:
    """`ma/insights` 的稳定身份（契约表 §二，DCD 20261004「MA 应发」）。

    键取 MA **自己已经在用**的去重身份 `(session_id, alert_type)` 再加一个日键：
    同房间的同类洞察当天重复投递 ⇒ 同一个 id（AF 的去重与回灌才有落点），
    换天 ⇒ 新洞察。故意不含 `trace_id`、不含快照 URL、不含随机数——这几样每次巡检
    都不一样，把它们卷进哈希就等于没有稳定身份。
    `trace_id` 仍是事件级、每次现场生成的追踪号，两者不许互相顶替。
    """
    raw = f"{session_id}|{alert_type}|{day}".encode("utf-8")
    return "ma-ins-" + hashlib.sha1(raw).hexdigest()[:16]


def _body_sha8(payload: dict) -> str:
    """投递体的 sha8——序列方式与 `MqttBridge.publish_raw` 逐字相同，所以对得上抓包字节。

    `ma/insights` 按 DCD 20260929 裁定 **retain=False**，broker 侧不留快照；日志里又
    ⛔ 落房间名与 person（出境纪律）。这一枚就是两头唯一的公共锚点：出资人在窗口里
    拿订阅件的 `sha8=` 与本行现算比对，才能说「MA 确实发过、且发的就是这一条」。
    """
    body = json.dumps(payload, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:8]


# ── 视觉识别提示词预设（供 MCP / 内置 LLM 共用）─────────────────────────────
# 调优集中在此，避免散落到多处。custom 由调用方自由输入。
_PROMPT_PRESETS: dict[str, str] = {
    "people": (
        "这是家庭监控画面。请观察并回答：\n"
        "1) 画面中有几个人；\n"
        "2) 每个人在做什么（动作/姿态/互动对象）；\n"
        "3) 画面光线如何（明亮/昏暗）；\n"
        "4) 一句话概括当前场景。\n"
        "只输出简洁中文结论，不要输出 JSON 或多余解释。"
    ),
    "security": (
        "这是家庭监控画面，请做安全巡检。判断是否存在需要关注的情况：\n"
        "陌生人、非法入侵、人员摔倒、危险行为、烟雾/火情、门窗异常、遗留可疑物品等。\n"
        "若一切正常，请说明『未发现异常』并简述画面；若有异常，请明确描述异常类型、位置与严重程度。\n"
        "只输出简洁中文结论。"
    ),
    "object": (
        "这是家庭监控画面。请识别画面中是否有：宠物（猫/狗等）、快递包裹、或特定物品（如钥匙、包、鞋）。\n"
        "若有，请描述其种类、位置与状态；若没有，请说明『未发现上述物品』。\n"
        "只输出简洁中文结论。"
    ),
}


class VisionService:
    """多模态行为识别中枢。同步实现 + to_thread 包装，巡检为 asyncio 常驻任务。"""

    def __init__(self, config, store, ha, agent_memory=None, alert_dispatcher=None) -> None:
        self.config = config
        self.store = store
        self.ha = ha
        # Phase 2.2 家庭画像注入：把 habit:/vision/<room> 记忆注入 VLM prompt
        self.agent_memory = agent_memory
        # 巡检异常 MQTT 推送（Phase 2 可选）：由 runtime 注入桥接；None 时静默跳过。
        self.mqtt = None
        # Phase 4.1 统一告警分发单飞：由 runtime 注入；None 时不冷却（向后兼容）
        self.alert_dispatcher = alert_dispatcher
        # 人脸识别节点池（ArcFace 可插拔）。runtime 会注入共享实例；
        # 兜底：此处自建一个独立实例，保证不直接依赖 runtime。
        self.face: FaceNodeRegistry | None = FaceNodeRegistry()
        # 运行态（进程内，不落盘）
        self._last_call: dict[str, float] = {}        # room -> monotonic
        self._hour_calls: dict[tuple, int] = {}       # (room, 'MMDDHH') -> count
        self._backoff_until: dict[str, float] = {}    # room -> monotonic
        self._fail_streak: dict[str, int] = {}        # room -> 连续失败次数
        self._light_cache: dict[str, tuple] = {}      # entity_id -> (monotonic, on|None)
        self._skip_counts: dict[str, dict] = {}       # room -> {reason: n}
        self._last_result: dict[str, dict] = {}       # room -> 最近一次结果摘要
        self._vlm_inflight: set[str] = set()          # 已有识别在跑的房间（TV 事件节流）
        self._last_vlm_usage: dict | None = None      # 最近一次 VLM 响应的 usage（可能无）
        self._last_cleanup_day: str = ""
        self._patrol_task: asyncio.Task | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._face_presence_task: asyncio.Task | None = None
        self._face_presence_last: dict[tuple, float] = {}  # (room, name) -> monotonic

    # ── 配置便捷访问 ──────────────────────────────────────────────────────

    @property
    def cameras(self) -> list[dict]:
        return [c for c in (self.config.vision_cameras or []) if isinstance(c, dict)]

    def camera_for_room(self, room: str) -> dict | None:
        for c in self.cameras:
            if c.get("room") == room:
                return c
        return None

    def reconfigure(self, config) -> None:
        self.config = config

    # ── 光线门槛 ──────────────────────────────────────────────────────────

    def _light_entities_for(self, room: str, camera: dict | None) -> list[str]:
        """房间参与光线门槛判定的实体列表。

        优先级：UI 显式勾选的 light_entities > 房间注册表下全部 light.* 实体。
        注意自动回退**只认 light.* 域**：switch.* 里混有大量非照明开关
        （摄像头自身开关、指示灯开关、水泵等，见起居室注册表），
        盲目纳入会让门槛失效。墙壁开关类照明（如起居室
        switch.lumi_..._on_p_2_1）由用户在 UI 显式勾选，显式勾选优先级最高。"""
        camera = camera or self.camera_for_room(room)
        configured = [e for e in ((camera or {}).get("light_entities") or []) if e]
        if configured:
            return configured
        room_cfg = (self.config.rooms or {}).get(room) or {}
        entities = room_cfg.get("entities", {}) if isinstance(room_cfg, dict) else {}
        return sorted(e for e in entities if str(e).startswith("light."))

    def _light_candidates(self, room: str) -> list[str]:
        """UI 勾选候选：light.* + switch.*（用户自行甄别哪些是照明）。"""
        room_cfg = (self.config.rooms or {}).get(room) or {}
        entities = room_cfg.get("entities", {}) if isinstance(room_cfg, dict) else {}
        return sorted(
            e for e in entities
            if str(e).startswith(("light.", "switch."))
        )

    def _light_on(self, entity_id: str) -> bool | None:
        """单灯状态（带缓存）。None = HA 不可达/实体不存在（无法判定）。"""
        now = time.monotonic()
        cached = self._light_cache.get(entity_id)
        if cached and now - cached[0] < _LIGHT_CACHE_TTL_S:
            return cached[1]
        on: bool | None = None
        try:
            state = self.ha.get_state(entity_id)
            if isinstance(state, dict):
                on = str(state.get("state", "")).strip().lower() in _ON_STATES
        except Exception:
            on = None
        self._light_cache[entity_id] = (now, on)
        return on

    def room_light_state(self, room: str, camera: dict | None = None) -> dict:
        """房间光线门槛判定。

        返回 {gate_on: bool|None, lights: [...], degraded: bool, reason: str}：
        - gate_on=True  有灯亮 → 放行
        - gate_on=False 灯全关 → 拦截（环境暗，画面无价值）
        - gate_on=None  无法判定（未配置灯实体 / HA 不可达）→ 放行（fail-open）
        """
        entities = self._light_entities_for(room, camera)
        if not entities:
            return {
                "gate_on": None, "lights": [], "degraded": False,
                "reason": "no_lights_configured",
            }
        lights, any_on, degraded = [], False, False
        for eid in entities:
            on = self._light_on(eid)
            if on is None:
                degraded = True
            elif on:
                any_on = True
            lights.append({"entity_id": eid, "on": on})
        if degraded and not any_on:
            # 有查询失败且没有确认亮着的灯：无法确信「全暗」，按 fail-open 放行
            return {"gate_on": None, "lights": lights, "degraded": True,
                    "reason": "ha_unreachable"}
        return {
            "gate_on": bool(any_on), "lights": lights, "degraded": False,
            "reason": "ok" if any_on else "all_off",
        }

    # ── 节流闸门（spec §6，光线门槛置首）──────────────────────────────────

    @staticmethod
    def _hour_bucket() -> str:
        return now_local().strftime("%m%d%H")

    def _hour_count(self, room: str) -> int:
        return self._hour_calls.get((room, self._hour_bucket()), 0)

    def _bump_hour(self, room: str) -> None:
        key = (room, self._hour_bucket())
        self._hour_calls[key] = self._hour_calls.get(key, 0) + 1

    def _bump_skip(self, room: str, reason: str) -> None:
        self._skip_counts.setdefault(room, {})
        self._skip_counts[room][reason] = self._skip_counts[room].get(reason, 0) + 1

    def _backoff_remaining(self, room: str) -> float:
        return max(0.0, self._backoff_until.get(room, 0) - time.monotonic())

    # ── go2rtc 取帧 ──────────────────────────────────────────────────────

    def fetch_frame(
        self, stream: str, timeout: float = 30.0, auth: tuple | None = None, retries: int = 2
    ) -> tuple[bytes, int]:
        """从 go2rtc 拉单帧 JPEG，返回 (bytes, 耗时ms)。米家关键帧间隔长，实测 4~13s。

        auth 可由测试接口传入表单当前值（未保存也能测）。
        retries 仅对「传输层瞬断」(超时 / 连接被重置 / 连接被拒) 重试，
        401/404 等 HTTP 状态错误不重试。"""
        stream = (stream or "").strip()
        base = (self.config.go2rtc_base_url or "").rstrip("/")
        url = f"{base}/api/frame.jpeg?src={urllib.parse.quote(stream)}"
        if auth is None:
            auth = (
                (self.config.go2rtc_user, self.config.go2rtc_pass)
                if self.config.go2rtc_user else None
            )
        _logger.info(
            "go2rtc fetch_frame stream=%s url=%s auth_user=%s has_pass=%s",
            stream, url, (auth or (None, None))[0], bool((auth or (None, None))[1]),
        )
        for attempt in range(retries + 1):
            try:
                t0 = time.monotonic()
                resp = httpx.get(url, auth=auth, timeout=timeout)
                _logger.info("go2rtc response stream=%s status=%s", stream, resp.status_code)
                resp.raise_for_status()
                if not resp.content:
                    raise RuntimeError("go2rtc 返回空帧（0 字节）")
                return resp.content, int((time.monotonic() - t0) * 1000)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # 传输层瞬断：容器↔go2rtc 经宿主网络偶有抖动，退避后重试
                if attempt < retries:
                    # 第六轮审计 M-3：退避加 ±50% 抖动。多路摄像头会同时对同一台
                    # go2rtc 失败，固定间隔让它们的重试齐步撞在同一个瞬间。
                    delay = 0.5 * (attempt + 1) * random.uniform(0.5, 1.5)
                    _logger.warning(
                        "go2rtc 取帧第 %d 次失败（%s），%.2fs 后重试",
                        attempt + 1, type(exc).__name__, delay,
                    )
                    time.sleep(delay)
                    continue
                raise

    def frame_url(self, stream: str) -> str | None:
        """go2rtc 单帧外链（供管家把截图随分析一起推送到豆包对话）。

        取帧失败 / 无流名 / 未配置 go2rtc 基址时返回 None（交接单要求 null）。
        注意：go2rtc 实测无需 Basic Auth 即可取帧，故返回裸 URL 可直接被管家拉取。"""
        stream = (stream or "").strip()
        base = (self.config.go2rtc_base_url or "").rstrip("/")
        if not stream or not base:
            return None
        return f"{base}/api/frame.jpeg?src={urllib.parse.quote(stream)}"

    # ── 多模态 LLM（doubao2api）──────────────────────────────────────────

    def _vlm_prompt(self, room: str, persons: list[dict] | None) -> str:
        time_str = now_local(self.config.tz_offset_hours).strftime("%Y-%m-%d %H:%M")
        # Phase 2.2 家庭画像注入：把 habit:/vision/<room> 记忆注入 prompt
        habit_block = ""
        if self.agent_memory is not None:
            try:
                mems = self.store.list_agent_memories(state="live", limit=500)
                topic = f"habit:/vision/{room}"
                habits = [m for m in mems if (m.get("topic_key") or "") == topic]
                if habits:
                    lines = "；".join(
                        (m.get("text") or "").strip() for m in habits[:3] if m.get("text")
                    )
                    if lines:
                        habit_block = f"已知该房间习惯：{lines}。\n"
            except Exception:
                pass
        if persons:
            named = "、".join(
                f"{p.get('name')}（{p.get('score', '')}）" for p in persons if p.get("name")
            ) or "无"
            return (
                f"你是家庭监控画面分析助手。这是{room}的摄像头画面，时间{time_str}。\n"
                f"{habit_block}"
                f"画面中已识别到：{named}。人数应为{len(persons)}人。\n"
                '请只输出如下 JSON，不要输出其他内容：\n'
                '{"persons":[{"identity":"<上列名字或\'未识别\'>","action":"<10-20字动作描述>",'
                '"posture":"坐/站/躺/走","interaction":"<与谁互动或\'无\'>","confidence":0.0-1.0}],'
                '"scene":"<一句话场景概括>","emotion":"<整体情绪：happy|calm|tired|frustrated|anxious|neutral>","snapshot_quality":"good|dim|occluded",'
                '"scene_graph":{"objects":[{"name":"<主要物体>","position":"<画面位置：左/中/右+前景/背景"}],'
                '"relations":[{"subject":"<物体A>","predicate":"<空间关系：在…上/旁/前/后>","object":"<物体B>"}]}}\n'
                "注意：不要猜测未列出的人的身份；画面模糊时 confidence 调低。情绪仅作观察，不做判断。"
            )
        members = self.store.list_members()
        named = [m for m in members if m.get("name")]
        ref = "、".join(m["name"] for m in named) if named else "家庭成员若干"
        # 已知成员外观档案摘要，供 VLM 直接给出候选身份（P1：第二路信号）
        profiles = []
        for m in named:
            ap = m.get("appearance_json")
            try:
                ap = json.loads(ap) if isinstance(ap, str) else ap
            except Exception:
                ap = None
            if isinstance(ap, dict) and any(
                ap.get(k) for k in ("approx_age", "gender", "clothing", "hair")
            ):
                bits = []
                if ap.get("approx_age"):
                    bits.append(f"约{ap['approx_age']}岁")
                if ap.get("gender"):
                    bits.append(ap["gender"])
                if ap.get("clothing"):
                    bits.append(f"穿{ap['clothing']}")
                if ap.get("hair"):
                    bits.append(f"{ap['hair']}")
                profiles.append(f"{m['name']}（{'，'.join(bits)}）")
        profile_text = "；".join(profiles) if profiles else "（暂无成员外观档案，先只描述外观）"
        return (
            f"你是家庭监控画面分析助手。这是{room}的摄像头画面，时间{time_str}。\n"
            f"家庭成员候选：{ref}。\n"
            f"已知成员外观档案：{profile_text}。\n"
            "对画面中每个人：先描述外观与动作，再在候选成员中尝试匹配身份。"
            "只输出 JSON，不要输出其他内容：\n"
            '{"persons":[{"approx_age":<数字>,"gender":"male|female",'
            '"clothing":"<上衣/下装/配饰>","hair":"<发型>",'
            '"action":"<动作>","posture":"坐/站/躺/走","confidence":0.0-1.0,'
            '"identity":"<匹配到的成员名或\'未识别\'>","match_confidence":0.0-1.0}],'
            '"scene":"<一句话>","emotion":"<整体情绪：happy|calm|tired|frustrated|anxious|neutral>",'
            '"scene_graph":{"objects":[{"name":"<主要物体>","position":"<画面位置：左/中/右+前景/背景"}],'
            '"relations":[{"subject":"<物体A>","predicate":"<空间关系：在…上/旁/前/后>","object":"<物体B>"}]}}\n'
            "identity 仅在外观与某成员档案高度吻合时填写其名字，否则填'未识别'。情绪仅作观察，不做判断。"
        )

    @staticmethod
    def _extract_json(text: str) -> dict | None:
        """从 VLM 输出中容错提取 JSON（剥 markdown 围栏 / 前后杂文）。"""
        if not text:
            return None
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def _normalize_scene_graph(raw: Any) -> dict:
        """vMA-1.2.0：把 VLM 的 scene_graph 归一为 objects/relations 结构化列表。

        容错优先：任何非法输入都降级为空结构，绝不因场景图解析失败阻断事件入库。
        - objects: ``[{"name","position"}]``；也兼容 VLM 偷懒输出的字符串项。
        - relations: ``[{"subject","predicate","object"}]``；兼容 "A 在 B 旁" 字符串，
          按空格拆成三段，拆不出就整串落 subject（不丢信息）。
        """
        if not isinstance(raw, dict):
            return {"objects": [], "relations": []}
        objects: list[dict] = []
        raw_objects = raw.get("objects")
        for item in raw_objects if isinstance(raw_objects, (list, tuple)) else []:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                objects.append({"name": name, "position": str(item.get("position") or "").strip()})
            elif isinstance(item, str) and item.strip():
                objects.append({"name": item.strip(), "position": ""})
        relations: list[dict] = []
        raw_relations = raw.get("relations")
        for item in raw_relations if isinstance(raw_relations, (list, tuple)) else []:
            if isinstance(item, dict):
                rel = {
                    "subject": str(item.get("subject") or "").strip(),
                    "predicate": str(item.get("predicate") or "").strip(),
                    "object": str(item.get("object") or "").strip(),
                }
                if any(rel.values()):
                    relations.append(rel)
            elif isinstance(item, str) and item.strip():
                parts = item.split()
                if len(parts) >= 3:
                    relations.append({
                        "subject": parts[0],
                        "predicate": " ".join(parts[1:-1]),
                        "object": parts[-1],
                    })
                else:
                    relations.append({"subject": item.strip(), "predicate": "", "object": ""})
        return {"objects": objects, "relations": relations}

    def vlm_analyze(
        self, frame: bytes, prompt: str, *,
        base_url: str | None = None, api_key: str | None = None,
        model: str | None = None, endpoint_path: str | None = None,
        conversation_id: str | None = None, keep_conversation: bool | None = None,
    ) -> tuple[str, int]:
        """调多模态 VLM（OpenAI 兼容）。端点路径由 endpoint_path / vlm_endpoint_path
        配置决定，默认 /v1/chat/completions；doubao2api 可填 /v1/images/analyses 回退。
        返回 (文本, 耗时ms)。

        base_url/api_key/model/endpoint_path 可由测试接口传入表单当前值（未保存也能测）。
        会话归集：设 vlm_conversation_id 后，payload 带 conversation_id + keep_conversation，
        使所有巡检分析落入同一豆包对话，不再每次新建对话（交接单_顾安恒 2026-09-16）。"""
        base = (base_url or self.config.vlm_base_url or "").rstrip("/")
        path = (endpoint_path or self.config.vlm_endpoint_path or "/v1/chat/completions").strip()
        if not path.startswith("/"):
            path = "/" + path
        b64 = base64.b64encode(frame).decode()
        payload = {
            "model": model or self.config.vlm_model or "doubao",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": "data:image/jpeg;base64," + b64}},
                ],
            }],
        }
        # 会话归集（顾安恒专属对话）：汇聚到同一 conversation_id 并保留，避免刷屏。
        conv = conversation_id if conversation_id is not None else (self.config.vlm_conversation_id or "")
        if conv and str(conv).strip():
            payload["conversation_id"] = str(conv).strip()
            keep = (
                keep_conversation if keep_conversation is not None
                else bool(getattr(self.config, "vlm_keep_conversation", True))
            )
            payload["keep_conversation"] = bool(keep)
            # 规避 doubao2api 会话续写 500 bug：当 conversation_id 命中已缓存的 system
            # prompt 且本次无 system 消息时，服务端会向 messages 注入一个裸 dict
            # （应为 _Message），_extract_prompt 取 msg.role 即崩。silent 模式走独立分支，
            # 不触发该注入（MA 无 system 消息，语义上无影响）。
            payload["silent"] = True
        headers = {"Content-Type": "application/json"}
        key = api_key if api_key is not None else self.config.vlm_api_key
        if key:
            headers["Authorization"] = f"Bearer {key}"
        t0 = time.monotonic()
        last_err: Exception | None = None
        for _ in range(max(1, int(self.config.vlm_max_retries or 1))):
            try:
                resp = httpx.post(
                    f"{base}{path}",
                    json=payload, headers=headers,
                    timeout=float(self.config.vlm_timeout_s or 25),
                )
                resp.raise_for_status()
                data = resp.json()
                text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                if not text.strip():
                    raise RuntimeError("VLM 返回空内容（会话可能失效）")
                # vMA-1.2.0：留最后一次响应的 usage，供场景图 token 用量日志（无则 None）
                usage = data.get("usage")
                self._last_vlm_usage = usage if isinstance(usage, dict) else None
                return text, int((time.monotonic() - t0) * 1000)
            except Exception as exc:  # noqa: BLE001
                last_err = exc
        raise RuntimeError(f"VLM 调用失败: {last_err}")

    # ── 快照 ─────────────────────────────────────────────────────────────

    def _save_snapshot(self, room: str, frame: bytes) -> str:
        now = now_local(self.config.tz_offset_hours)
        day = now.strftime("%Y-%m-%d")
        rel_dir = os.path.join("snapshots", day)
        abs_dir = os.path.join(self.config.data_dir, rel_dir)
        os.makedirs(abs_dir, exist_ok=True)
        filename = f"{room}_{now.strftime('%Y%m%d_%H%M%S')}.jpg"
        abs_path = os.path.join(abs_dir, filename)
        with open(abs_path, "wb") as f:
            f.write(frame)
        return f"/data/{rel_dir}/{filename}"

    def _cleanup_snapshots(self) -> int:
        """按保留天数清理过期快照文件并置空对应行。返回清理文件数。"""
        days = int(self.config.vision_snapshot_retention_days or 0)
        if days <= 0:
            return 0
        from datetime import timedelta

        # 保留期口径（hi=LONG_WINDOW_MAX），不是查询窗口：`vision_snapshot_retention_days`
        # 在 config_routes.WRITABLE_FIELDS 里——设置页一个 number 输入框就能写，
        # 所以"来自 config"不等于"运维侧受控"。越界按"什么都不删"处理，而不是删成 10 年前。
        cutoff = (now_local(self.config.tz_offset_hours) - timedelta(
            days=clamp_days(days, hi=LONG_WINDOW_MAX))).strftime("%Y-%m-%d")
        removed = 0
        for path in self.store.clear_behavior_snapshots(cutoff):
            try:
                base = self.config.data_dir.rstrip("/")
                # 存的是 /data/... 形式，映射回实际挂载目录
                rel = path[len("/data/"):] if path.startswith("/data/") else path
                os.remove(os.path.join(base, rel))
                removed += 1
            except OSError:
                pass
        return removed

    # ── 外观→成员 匹配（spec §3 P0：从外观下结论是谁）──────────────────────

    @staticmethod
    def _norm_age(v) -> int | None:
        """把年龄规整为整数；支持区间字符串如 "30-35" → 取中点 32。"""
        if v is None:
            return None
        nums = re.findall(r"\d+", str(v))
        if not nums:
            return None
        if len(nums) >= 2:
            return (int(nums[0]) + int(nums[1])) // 2
        return int(nums[0])

    # 性别归一：中/英写法都映射到 male/female/other，便于档案与 VLM 输出对齐
    _GENDER_MAP = {
        "男": "male", "女": "female", "其他": "other", "中性": "other",
        "man": "male", "woman": "female", "male": "male", "female": "female",
        "other": "other",
    }

    @classmethod
    def _norm_gender(cls, v) -> str:
        if not v:
            return ""
        return cls._GENDER_MAP.get(str(v).strip().lower(), str(v).strip().lower())

    @staticmethod
    def _appearance_tokens(s) -> set[str]:
        """把穿搭/发型描述切成可比较的词元集合。

        兼容两种来源：
        - VLM 直接输出的字符串（如 "深色上衣, 牛仔裤"）；
        - 前端结构化档案的 dict（如 {top_color, top_style, ...}），此处拼成字符串再分词。
        """
        if isinstance(s, dict):
            s = ", ".join(str(v) for v in s.values() if v not in (None, ""))
        if not isinstance(s, str):
            return set()
        s = s.replace("，", ",").replace("、", ",").replace("；", ",").replace(";", ",")
        return {tok.strip() for tok in s.split(",") if tok.strip()}

    @classmethod
    def resolve_appearance_to_member(
        cls, appearance: dict, members: list[dict]
    ) -> dict | None:
        """把 VLM 外观描述匹配到已知成员外观档案。

        评分维度（0~1）：性别(±0.4，错配强负分) + 年龄段(≤0.3) + 穿搭关键词重叠(≤0.2)
        + 发型关键词重叠(≤0.1)。返回分最高的 {member_id, name, score}；无候选或全低分返回 None。
        阈值判定在调用方做（建议 ≥0.6），此处只返回最优，便于多路信号（VLM identity）择优。
        """
        if not isinstance(appearance, dict) or not members:
            return None
        best: dict | None = None
        for m in members:
            try:
                ap = m.get("appearance_json")
                ap = json.loads(ap) if isinstance(ap, str) else ap
            except Exception:
                ap = None
            if not isinstance(ap, dict):
                continue
            score = 0.0
            g1 = cls._norm_gender(appearance.get("gender"))
            g2 = cls._norm_gender(ap.get("gender"))
            if g1 and g2:
                score += 0.4 if g1 == g2 else -0.5
            a1, a2 = cls._norm_age(appearance.get("approx_age")), cls._norm_age(ap.get("approx_age"))
            if a1 is not None and a2 is not None:
                diff = abs(a1 - a2)
                score += max(0.0, 0.3 - diff / 50.0)  # 同龄 +0.3，约每差 15 岁 -0.1
            c1, c2 = cls._appearance_tokens(appearance.get("clothing")), cls._appearance_tokens(ap.get("clothing"))
            if c1 and c2:
                union = c1 | c2
                score += 0.2 * (len(c1 & c2) / max(1, len(union)))
            h1, h2 = cls._appearance_tokens(appearance.get("hair")), cls._appearance_tokens(ap.get("hair"))
            if h1 and h2:
                union = h1 | h2
                score += 0.1 * (len(h1 & h2) / max(1, len(union)))
            bc1, bc2 = cls._appearance_tokens(appearance.get("body_type_custom")), cls._appearance_tokens(ap.get("body_type_custom"))
            if bc1 and bc2:
                union = bc1 | bc2
                score += 0.1 * (len(bc1 & bc2) / max(1, len(union)))
            bt1, bt2 = appearance.get("body_type"), ap.get("body_type")
            if bt1 and bt2 and str(bt1).strip() == str(bt2).strip():
                score += 0.1
            w1, w2 = cls._appearance_tokens(appearance.get("weight")), cls._appearance_tokens(ap.get("weight"))
            if w1 and w2:
                union = w1 | w2
                score += 0.05 * (len(w1 & w2) / max(1, len(union)))
            score = max(0.0, min(1.0, score))
            if best is None or score > best["score"]:
                best = {"member_id": m.get("id"), "name": m.get("name"), "score": score}
        # P1-15: 外观匹配加 margin —— 第一名和第二名分差 < 0.1 时返回 None（避免近似误配）
        if best is not None:
            # 排除 best 后重新打分取第二名（得分相同时 > 不触发更新，需独立算一遍）
            second_best = None
            for m in members:
                if m.get("id") == best["member_id"]:
                    continue
                try:
                    ap = m.get("appearance_json")
                    ap = json.loads(ap) if isinstance(ap, str) else ap
                except Exception:
                    ap = None
                if not isinstance(ap, dict):
                    continue
                s2 = 0.0
                g1 = cls._norm_gender(appearance.get("gender"))
                g2 = cls._norm_gender(ap.get("gender"))
                if g1 and g2:
                    s2 += 0.4 if g1 == g2 else -0.5
                a1, a2 = cls._norm_age(appearance.get("approx_age")), cls._norm_age(ap.get("approx_age"))
                if a1 is not None and a2 is not None:
                    s2 += max(0.0, 0.3 - abs(a1 - a2) / 50.0)
                c1, c2 = cls._appearance_tokens(appearance.get("clothing")), cls._appearance_tokens(ap.get("clothing"))
                if c1 and c2:
                    s2 += 0.2 * (len(c1 & c2) / max(1, len(c1 | c2)))
                h1, h2 = cls._appearance_tokens(appearance.get("hair")), cls._appearance_tokens(ap.get("hair"))
                if h1 and h2:
                    s2 += 0.1 * (len(h1 & h2) / max(1, len(h1 | h2)))
                s2 = max(0.0, min(1.0, s2))
                if second_best is None or s2 > second_best:
                    second_best = s2
            if second_best is not None:
                margin = best["score"] - second_best
                if margin < 0.1:
                    return None
        return best

    # ── 人脸识别节点池（ArcFace 可插拔，统一识别路由 + VLM 降级）──────────────

    def recognize_face(
        self, image: bytes | str, room: str | None = None, min_conf: float | None = None
    ) -> dict | None:
        """统一识别路由：选权重最高的在线 Arcface 节点转发识别。

        入参 ``image`` 为帧字节（自动转 base64 data URL）或已是字符串（b64/data URL）。
        返回 ``{name, confidence, node, via:"arcface"}``；
        无在线节点 / 调用失败 / 置信度不足 → 返回 ``None``，由调用方降级 VLM（不报错）。
        """
        reg = self.face
        if reg is None:
            return None
        min_conf = min_conf if min_conf is not None else float(self.config.face_min_conf or 0.6)
        timeout = float(self.config.face_node_timeout_s or 3.0)
        node = reg.select_node(room, require_engine_ready=True)
        if node is None:
            # 无在线且引擎就绪的节点：如实降级（上层走 VLM）。engine_ready=False 的节点不再被误选。
            _logger.info("recognize_face: 无可用(engine_ready)Arcface 节点，降级 VLM（room=%s）", room)
            return None
        url = (node.url or "").rstrip("/") + "/api/recognize"
        try:
            if str(getattr(node, "node_type", "")) == "docker":
                # docker 版（redroid）的 /api/recognize 收 **raw JPEG**（Content-Type: image/jpeg）；
                # 不认 JSON/data URL。见 ArcFace 2026-12-06 变更通知。
                if isinstance(image, (bytes, bytearray)):
                    raw = bytes(image)
                else:
                    s = str(image)
                    if s.startswith("data:") and "," in s:
                        s = s.split(",", 1)[1]
                    try:
                        raw = base64.b64decode(s)
                    except Exception:  # noqa: BLE001 - 兜底当原始字符串
                        raw = str(image).encode("utf-8")
                resp = httpx.post(url, content=raw,
                                  headers={"Content-Type": "image/jpeg"}, timeout=timeout)
            else:
                if isinstance(image, (bytes, bytearray)):
                    payload_img = "data:image/jpeg;base64," + base64.b64encode(bytes(image)).decode()
                else:
                    payload_img = image  # 已是 b64 / data URL
                resp = httpx.post(
                    url, json={"image": payload_img, "min_conf": min_conf}, timeout=timeout
                )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            reg.mark_error(node.node_id, str(exc)[:200])
            return None
        # 兼容两种节点返回：{name, confidence} 或 {faces:[{name, confidence, box?}]}
        # MA62：confidence 可能是 "high" 等非数字字符串，安全转换防 ValueError
        def _safe_conf(v) -> float:
            try:
                return float(v or 0)
            except (ValueError, TypeError):
                return 0.0
        name, conf = None, 0.0
        raw_score, candidate = None, None
        if isinstance(data, dict):
            if data.get("faces"):
                faces = [f for f in data["faces"] if isinstance(f, dict)]
                if faces:
                    best_face = max(faces, key=lambda f: _safe_conf(f.get("confidence", 0)))
                    name, conf = best_face.get("name"), _safe_conf(best_face.get("confidence", 0))
                    raw_score = best_face.get("raw_score")
                    candidate = best_face.get("candidate")
            else:
                name, conf = data.get("name"), _safe_conf(data.get("confidence", 0))
                raw_score = data.get("raw_score")
                candidate = data.get("candidate")
        if not name or conf < min_conf:
            return None
        out = {"name": name, "confidence": conf, "node": node.node_id,
               "via": "arcface"}
        # 2026-12-10：保留端侧未过阈值的真实分与最像的人，便于「给谁补模板」的分层统计。
        if isinstance(raw_score, (int, float)):
            out["raw_score"] = float(raw_score)
        if candidate:
            out["candidate"] = str(candidate)
        return out

    def supplement_with_face(
        self, persons_out: list[dict], frame: bytes, room: str,
        min_conf: float | None = None,
    ) -> list[dict]:
        """VLM 之后补认：生物识别优先于 VLM 外观匹配。

        - 端侧已给身份（via=="face"，TV ArcFace）→ 直接采信，跳过；
        - 未识别 或 appearance_matched 置信 < 阈值 → 触发一次整帧 Arcface 识别；
        - 命中则覆盖该 person 的 name / via="arcface" / match_confidence，并关联 member_id。
        无在线节点 / 失败 → 保持 VLM 原结果（降级，不报错）。
        多待确认 person 时，Arcface 单帧返回最优人脸覆盖第一个（家庭单主体场景足够）。
        """
        need = [p for p in persons_out if p.get("via") != "face"]
        if not need:
            return persons_out  # 全部是端侧人脸，已为生物识别，无需补认
        if min_conf is None:
            min_conf = float(self.config.face_min_conf or 0.6)
        to_confirm = [
            p for p in need
            if (not p.get("name")) or str(p.get("name")) in ("未识别", "未识别成员", "")
            or (p.get("via") == "appearance_matched"
                and float(p.get("match_confidence") or 0) < min_conf)
        ]
        if not to_confirm:
            return persons_out
        res = self.recognize_face(frame, room, min_conf)
        if not res:
            return persons_out  # 降级到 VLM
        members = self.store.list_members() if self.store else []
        name_to_id = {m.get("name"): m.get("id") for m in members if m.get("name")}
        target = to_confirm[0]
        target["name"] = res["name"]
        target["via"] = "arcface"
        target["match_confidence"] = res["confidence"]
        target["node"] = res["node"]
        target["member_id"] = name_to_id.get(res["name"])
        # 2026-12-10：把端侧真实分/候选一并带到事件里（不因 matched 与否丢分）。
        if isinstance(res.get("raw_score"), (int, float)):
            target["raw_score"] = float(res["raw_score"])
        if res.get("candidate"):
            target["candidate"] = str(res["candidate"])
        return persons_out

    # ── 主流程：单房间识别 ────────────────────────────────────────────────

    def _scene_graph_should_sample(self, trigger: str) -> bool:
        """vMA-1.2.0 场景图采样：开关关闭不解析；开启时按 sample_rate 抽样。

        只有已通过光线/运动 gate、真实调用 VLM 的帧会走到这里；手动/强制帧
        （trigger 以 manual 开头）是运维调试用，不做场景图采样。
        """
        cfg = self.config
        if not getattr(cfg, "scene_graph_enabled", True):
            return False
        if str(trigger or "").startswith("manual"):
            return False
        rate = getattr(cfg, "scene_graph_sample_rate", 1.0)
        try:
            rate = float(rate)
        except (TypeError, ValueError):
            rate = 1.0
        if rate >= 1.0:
            return True
        if rate <= 0.0:
            return False
        return random.random() < rate

    def _vlm_gate_skip(self, room: str) -> tuple[bool, str]:
        """VLM 取帧 Gate（Phase 0.3）：决定能否跳过本次 VLM 识别。

        跳过条件（满足其一即跳过，省 go2rtc 等待 + VLM 费用）：
        - 房间近期有 edge_ai 感知事件（盒侧 AI 已给出答案，VLM 冗余）；
        - 房间配置了 motion 实体且当前为 off（无运动，无内容可分析）。
        """
        cfg = self.config
        if not getattr(cfg, "vlm_gate_enabled", True):
            return (False, "")
        # 1) 近期边缘信号
        since = (now_local(cfg.tz_offset_hours) - timedelta(
            seconds=getattr(cfg, "vlm_gate_window_sec", 120)
        )).isoformat(sep="T")
        try:
            if self.store.has_recent_edge_signal(room, since):
                return (True, "edge_ai_fresh")
        except Exception:  # noqa: BLE001
            pass
        # 2) motion 实体为 off（无运动）
        ent = getattr(cfg, "room_motion_entities", {}).get(room)
        if ent:
            try:
                st = self.ha.get_state(ent)
                if isinstance(st, dict) and st.get("state") == "off":
                    return (True, "no_motion")
            except Exception:  # noqa: BLE001
                pass
        return (False, "")

    def analyze_room(
        self,
        room: str,
        *,
        camera: dict | None = None,
        force: bool = False,
        trigger: str = "patrol",
        persons: list[dict] | None = None,
        device_ts: int | None = None,
        client: str | None = None,
    ) -> dict:
        """识别一个房间当前画面。同步实现，路由层用 asyncio.to_thread 包装。

        force=True 仅绕过光线门槛与冷却（调试用），仍受每小时硬上限与退避保护。
        """
        cfg = self.config
        if not cfg.vision_enabled:
            return {"ok": False, "skipped": True, "reason": "disabled"}
        camera = camera or self.camera_for_room(room)
        if not camera:
            return {"ok": False, "error": f"房间「{room}」未注册摄像头"}
        stream = camera.get("stream") or ""
        if not stream or not camera.get("enabled", True):
            return {"ok": False, "skipped": True, "reason": "camera_disabled"}

        gate_info: dict = {}
        # 1) 光线门槛：房间开灯才轮询（force 绕过，留审计）
        if cfg.vision_light_gate and camera.get("light_gate", True):
            gate_info = self.room_light_state(room, camera)
            if gate_info.get("gate_on") is False:
                self._bump_skip(room, "light_off")
                summary = {"ts": now_local(cfg.tz_offset_hours).isoformat(),
                           "skipped": True, "reason": "light_off",
                           "trigger": trigger}
                self._last_result[room] = summary
                return {"ok": False, "skipped": True, "reason": "light_off", "gate": gate_info}
        if force:
            trigger = "manual_bypass_gate" if trigger in ("manual", "patrol") else trigger

        # 2) 冷却
        now = time.monotonic()
        if not force:
            remain = cfg.vision_cooldown_s - (now - self._last_call.get(room, -1e9))
            if remain > 0:
                self._bump_skip(room, "cooldown")
                return {"ok": False, "skipped": True, "reason": "cooldown",
                        "retry_after_s": round(remain)}

        # 3) 每小时硬上限（force 也不豁免，防误用打爆豆包）
        if self._hour_count(room) >= int(cfg.vision_max_per_hour or 20):
            self._bump_skip(room, "max_per_hour")
            return {"ok": False, "skipped": True, "reason": "max_per_hour"}

        # 4) 失败退避（force 豁免：运维显式重试意图明确，流恢复后应能立即再试）
        #    不豁免会导致 outage 后房间被「假死」锁住最长 _BACKOFF_MAX_S(30min)，
        #    且连强制取帧也被 skip（handoff P1）。
        remain = self._backoff_remaining(room)
        if remain > 0 and not force:
            self._bump_skip(room, "backoff")
            return {"ok": False, "skipped": True, "reason": "backoff",
                    "retry_after_s": round(remain)}

        # 4.5) VLM 取帧 Gate（Phase 0.3）：边缘已有信号或静止时跳过，省 VLM 调用
        if not force and getattr(cfg, "vlm_gate_enabled", True):
            skip_gate, gate_reason = self._vlm_gate_skip(room)
            if skip_gate:
                self._bump_skip(room, gate_reason)
                return {"ok": False, "skipped": True, "reason": gate_reason, "trigger": trigger}

        # 5) 拉帧（门槛全过之后才等 go2rtc 的 4~13s）
        try:
            frame, fetch_ms = self.fetch_frame(stream)
        except Exception as exc:  # noqa: BLE001
            # P1-14 补漏：TV 端已上报 persons 时，即使 go2rtc 取帧失败，
            # 也保留 TV 端 ArcFace 识别结果直接入库（VLM 只是补充动作，不是必需）
            if persons:
                persons_out = []
                actions = []
                for fp in persons:
                    if not isinstance(fp, dict):
                        continue
                    name = (fp.get("name") or "").strip()
                    if not name:
                        continue
                    score = fp.get("score") or fp.get("confidence")
                    score = float(score) if isinstance(score, (int, float)) else 0.0
                    persons_out.append({
                        "name": name, "via": "face", "detail": fp,
                        "match_confidence": score, "member_id": None,
                        "action": "",
                        **({"raw_score": float(fp["raw_score"])}
                           if isinstance(fp.get("raw_score"), (int, float)) else {}),
                        **({"candidate": str(fp["candidate"])}
                           if fp.get("candidate") else {}),
                    })
                    actions.append(f"{name} 在画面中")
                action = "；".join(actions) if actions else "未检测到人"
                self.store.insert_behavior_event({
                    "room": room,
                    "camera_src": stream,
                    "persons": persons_out,
                    "count": len(persons_out),
                    "action": action,
                    "scene": "",
                    "confidence": None,
                    "appearance": None,
                    "trigger": trigger,
                    "vlm_latency_ms": 0,
                    "snapshot_path": "",
                    "raw_response": f"go2rtc 取帧失败，保留 TV 端识别结果: {exc}",
                    "status": "ok",
                    "device_ts": device_ts,
                })
                self._last_call[room] = time.monotonic()
                return {"ok": True, "persons": persons_out, "action": action,
                        "vlm_failed": True, "reason": "go2rtc_failed_but_tv_face_retained"}
            self._register_failure(room, stream, trigger, f"go2rtc 取帧失败: {exc}")
            return {"ok": False, "error": f"go2rtc 取帧失败: {exc}"}

        # 6) 快照（含 go2rtc 帧外链，交接单要求；无截图时为 null）
        snapshot_path = ""
        try:
            snapshot_path = self._save_snapshot(room, frame)
        except Exception as exc:  # noqa: BLE001
            print(f"[Vision] 快照保存失败（不影响识别）: {exc}")
        snapshot_url = self.frame_url(stream) if snapshot_path else None

        # 7) VLM 识别（JSON 解析失败重试 1 次，spec §8.3）
        prompt = self._vlm_prompt(room, persons)
        text, latency_ms, parse_failed = "", 0, False
        try:
            text, latency_ms = self.vlm_analyze(frame, prompt)
            data = self._extract_json(text)
            if data is None and persons is None:
                # 8.3 外观模式：附「上次输出不是合法 JSON」重试一次
                text, latency_ms2 = self.vlm_analyze(
                    frame, prompt + "\n注意：上次输出不是合法 JSON，请严格只输出 JSON。"
                )
                latency_ms += latency_ms2
                data = self._extract_json(text)
                parse_failed = data is None
        except Exception as exc:  # noqa: BLE001
            self._register_failure(room, stream, trigger, str(exc),
                                   snapshot_path=snapshot_path, device_ts=device_ts)
            hint = "会话可能失效，请到 doubao2api 管理面板扫码重登"
            return {"ok": False, "error": f"{exc}（{hint}）", "snapshot_url": snapshot_url}

        # 8) 解析并落库
        vlm_persons = (data or {}).get("persons") or []
        scene = (data or {}).get("scene") or ""
        quality = (data or {}).get("snapshot_quality") or ""
        confidence = None
        actions: list[str] = []
        persons_out: list[dict] = []
        # P1-14: TV 端 ArcFace 人员先加入（人脸优先，spec §6）
        # persons 格式：{"name": "Kevin", "score": 0.95}
        face_names = set()
        if persons:
            for fp in persons:
                if not isinstance(fp, dict):
                    continue
                name = (fp.get("name") or "").strip()
                if not name:
                    continue
                face_names.add(name)
                score = fp.get("score")
                score = float(score) if isinstance(score, (int, float)) else 0.0
                persons_out.append({
                    "name": name, "via": "face", "detail": fp,
                    "match_confidence": score, "member_id": None,
                    "action": "",  # ArcFace 不提供动作，等 VLM 补充
                    **({"raw_score": float(fp["raw_score"])}
                       if isinstance(fp.get("raw_score"), (int, float)) else {}),
                    **({"candidate": str(fp["candidate"])}
                       if fp.get("candidate") else {}),
                })
        # 外观模式（无 TV 人脸）：预载成员档案，用于外观→成员匹配
        members = self.store.list_members() if persons is None else []
        known_names = {m.get("name") for m in members if m.get("name")}
        known_name_to_id = {m.get("name"): m.get("id") for m in members if m.get("name")}
        for p in vlm_persons:
            if not isinstance(p, dict):
                continue
            if persons:
                # P1-14: TV 端模式 —— VLM 结果补充动作 / 去重
                identity = (p.get("identity") or "").strip() or "未识别"
                via = "vlm"
                match_conf = 0.0
                member_id = None
                # 如果 ArcFace 已识别此人，用 VLM 的 action 补充动作文案
                if identity in face_names:
                    for po in persons_out:
                        if po["name"] == identity and po["via"] == "face":
                            if p.get("action"):
                                po["action"] = p["action"]
                                actions.append(f"{identity} {p['action']}")
                            break
                    continue  # 不重复加入
            else:
                # 外观模式：VLM identity 候选 + 代码侧外观匹配，取高置信者
                identity, via, match_conf, member_id = "未识别成员", "appearance", 0.0, None
                vlm_identity = (p.get("identity") or "").strip()
                vlm_match_conf = p.get("match_confidence")
                vlm_match_conf = float(vlm_match_conf) if isinstance(vlm_match_conf, (int, float)) else 0.0
                m = self.resolve_appearance_to_member(p, members)
                if m and m["score"] >= 0.6:
                    identity, member_id, match_conf, via = (
                        m["name"], m["member_id"], m["score"], "appearance_matched"
                    )
                elif vlm_identity and vlm_identity in known_names and vlm_match_conf >= 0.6:
                    identity, member_id, match_conf, via = (
                        vlm_identity, known_name_to_id.get(vlm_identity), vlm_match_conf, "appearance_matched"
                    )
            persons_out.append({
                "name": identity, "via": via, "detail": p,
                "match_confidence": match_conf, "member_id": member_id,
                "action": p.get("action", ""),
            })
            if isinstance(p.get("confidence"), (int, float)):
                confidence = max(confidence or 0, p["confidence"])
            if p.get("action") and identity not in face_names:
                actions.append(f"{identity} {p['action']}")
        # P1-14: ArcFace 人员如果 VLM 没补充动作，也加入动作文案（仅名字）
        for po in persons_out:
            if po["via"] == "face" and not po.get("action"):
                actions.append(f"{po['name']} 在画面中")
        action = "；".join(actions) if actions else "未检测到人"

        # 8.5) 生物识别补认（face_node_pool）：VLM 之后接 Arcface 节点池，
        # 命中则以生物识别结果覆盖 VLM 外观匹配（生物识别优先），无节点时降级 VLM。
        if self.face is not None and frame is not None:
            try:
                persons_out = self.supplement_with_face(persons_out, frame, room)
                # 覆写后重新聚合动作文案（名字可能已变化）
                actions = [
                    f"{p.get('name')} {p['action']}" for p in persons_out if p.get("action")
                ]
                action = "；".join(actions) if actions else "未检测到人"
            except Exception as exc:  # noqa: BLE001
                # 补认失败绝不影响主流程（VLM 结果照常落库）
                print(f"[Vision] 人脸补认异常（已忽略，保留 VLM 结果）: {exc}")

        status = "ok"
        if parse_failed:
            status = "vlm_failed"
        elif confidence is not None and confidence < 0.4:
            status = "low_confidence"

        # vMA-1.2.0 场景图：结构化场景描述（开关 + 运动 gate 帧采样）
        # 关闭开关则完全不解析；开启时只对通过光线/运动 gate 到达此处的真实帧，
        # 按 scene_graph_sample_rate 抽样解析（0=不抽样，1=每帧都抽），省 token 成本。
        scene_graph = None
        if self._scene_graph_should_sample(trigger):
            # 提取 VLM 返回的场景图（objects/relations），非法结构降级为空
            vlm_scene_graph = self._normalize_scene_graph((data or {}).get("scene_graph"))
            emotion = (data or {}).get("emotion") or "neutral"
            scene_graph = {
                "room": room,
                "scene_text": scene,
                "emotion": emotion,
                "persons": [
                    {"name": p.get("name", ""), "action": p.get("action", ""),
                     "via": p.get("via", ""), "member_id": p.get("member_id")}
                    for p in persons_out
                ],
                "action": action,
                "quality": quality,
                "trigger": trigger,
                # vMA-1.2.0：场景图结构化输出（objects=[{name,position}], relations=[{subject,predicate,object}]）
                **vlm_scene_graph,
            }
            # 每次解析记一条 token 用量日志：响应带 usage 用真实值，否则按字符数近似
            usage = getattr(self, "_last_vlm_usage", None) or {}
            total_tokens = usage.get("total_tokens")
            if not isinstance(total_tokens, (int, float)):
                total_tokens = f"~{max(1, len(text) // 4)}(char/4)"
            _logger.info(
                "[Vision] scene_graph parsed room=%s trigger=%s tokens=%s",
                room, trigger, total_tokens,
            )

        event_id = self.store.insert_behavior_event({
            "room": room,
            "camera_src": stream,
            "persons": persons_out,
            "count": len(persons_out),
            "action": action,
            "scene": scene,
            "confidence": confidence,
            "appearance": None if persons else vlm_persons,
            "trigger": trigger,
            "vlm_latency_ms": latency_ms,
            "snapshot_path": snapshot_path,
            "raw_response": text,
            "status": status,
            "device_ts": device_ts,
            "scene_graph_json": scene_graph,
        })

        # 9) 成功收尾：清退避、记调用
        self._last_call[room] = time.monotonic()
        self._fail_streak[room] = 0
        self._backoff_until.pop(room, None)
        self._bump_hour(room)
        self._last_result[room] = {
            "ts": now_local(cfg.tz_offset_hours).isoformat(),
            "event_id": event_id, "action": action, "scene": scene,
            "count": len(persons_out), "status": status,
            "latency_ms": latency_ms, "fetch_ms": fetch_ms,
            "snapshot_quality": quality, "trigger": trigger,
            "snapshot_url": snapshot_url,
        }
        # 巡检异常推送（Phase 2，默认关）：陌生人 → MQTT 通知管家推送到顾安恒对话。
        self._maybe_publish_alert(room, persons_out, snapshot_url, action)
        return {
            "ok": True, "event_id": event_id, "action": action, "scene": scene,
            "persons": persons_out, "status": status, "latency_ms": latency_ms,
            "snapshot_path": snapshot_path, "snapshot_url": snapshot_url,
            "gate": gate_info,
        }

    # 未识别身份（视为陌生人）——异常告警触发集
    _STRANGER_NAMES = frozenset({"陌生人", "未识别", "未识别成员", "unknown"})

    def _maybe_publish_alert(self, room, persons, snapshot_url, action) -> None:
        """巡检异常 → MQTT（Phase 2，默认关）。当前仅陌生人；失败静默不影响主流程。"""
        if not getattr(self.config, "vision_alert_mqtt_enabled", False):
            return
        mqtt = getattr(self, "mqtt", None)
        if mqtt is None:
            return
        strangers = [p for p in (persons or []) if (p.get("name") or "") in self._STRANGER_NAMES]
        if not strangers:
            return
        # Phase 4.1：统一分发单飞（同 session 同类型冷却期内只发一次）
        # 这把 (session, type) 就是 MA 自己的"同一个洞察"判据，稳定身份复用它，
        # 不另起一套键——两处口径分家的话，"被抑制的那条"和"重投去重的那条"就不是同一个洞察。
        dedup_session = f"vision:{room}"
        dedup_type = "stranger"
        dispatcher = getattr(self, "alert_dispatcher", None)
        if dispatcher is not None:
            cooldown = int(getattr(self.config, "vision_alert_cooldown_s", 300) or 300)
            result = dispatcher.should_send(
                session_id=dedup_session,
                alert_type=dedup_type,
                priority=5,  # 视觉陌生人告警优先级（中，低于离家模式）
                cooldown_seconds=cooldown,
            )
            if not result["send"]:
                print(f"[Vision] 告警单飞抑制: {room}陌生人（{result['reason']}，已合并 {result['merged_count']} 次）")
                return
        # DCD 裁定 2026-09-29：MA 不得直推 DB 内部主题；告警统一投 ma/insights，
        # 不 retained，QoS1（publish_raw 内部已统一 QoS=1）
        topic = getattr(self.config, "vision_alert_mqtt_topic", "") or "ma/insights"
        # 同一条告警的两个通道共用一个 trace_id：契约把 trace_id 定为跨仓排障锚点，
        # 各生成一个就串不起来"MA 发了、DB 为什么没说话"。
        trace_id = uuid.uuid4().hex
        ts_iso = now_local(self.config.tz_offset_hours).isoformat()  # 契约表 §二：ts 必填
        # DCD 裁定 20261004（AF ma-insights 三问 Q2）：`insight_id` 是稳定身份、MA 应发，
        # AF 的去重与回灌键用它而不是 trace_id。键序按 DCD 追认的 `insight_id → trace_id`。
        insight_id = _insight_id(dedup_session, dedup_type, ts_iso[:10])
        message = action or f"{room} 出现未识别人员"
        # DCD 裁定 20261002 Q3：ma/insights 用 `kind` 词表 + `summary` + `evidence[]`，
        # 身份一律走复数 `persons[]`（多人同框是现实，单数 person 装不下）。
        # 旧键（type/alert_type/message）保留到 DB/AF 迁完再摘——只加不减，避免
        # 把「键名对齐」做成又一次静默归零（同裁定 §四 判例 1）。
        persons_list = [p for p in (persons or []) if isinstance(p, dict)]
        body = {
            "type": "alert",
            "source": "ma",
            "kind": "security.stranger",
            "insight_id": insight_id,
            "trace_id": trace_id,
            "ts": ts_iso,
            "room": room,
            "alert_type": "stranger",
            "message": message,
            "summary": f"{room} 出现未识别人员（{len(strangers)} 人）",
            "persons": persons_list,
            "evidence": [
                {
                    "name": p.get("name") or "",
                    "via": p.get("via") or "",
                    "confidence": float(p.get("confidence") or p.get("match_confidence") or 0.0),
                }
                for p in persons_list
            ],
            "snapshot_url": snapshot_url,
        }
        ok = False
        try:
            ok = mqtt.publish_raw(topic, body, retain=False)
        except Exception as exc:  # noqa: BLE001
            print(f"[Vision] 异常 MQTT 推送失败（已忽略）: {exc}")
        # 这一跳的返回值此前被丢掉、异常又被吞：非 retained 的投递在盘上零痕迹，
        # 于是 `ma_publishes_insights` 的现网半边永远⛔ 能事后自证（判例 1 的形状：
        # 「改过配置」⛔ 等于「真的发过一次」）。出声行只落锚点，⛔ 落房间名/person。
        print(f"[Vision] ma/insights 投递: ok={ok} topic={topic} "
              f"insight_id={insight_id} retained=False body_sha8={_body_sha8(body)}")
        # 双通道的另一半（ADM 联动计划 第 1 步 ①）：投 DB 的公共收件箱，让 DB 决定
        # 要不要说话。收件箱载荷只带文字，不带 snapshot_url——快照路径进音箱链路上等于
        # 把内部存储位置广播出去，而播报本身用不到它。
        # 与 `ma/insights` 那一跳同一族缺陷：`publish_notify` 每条出口都返回 bool（禁用／
        # 未连接／缺 trace_id 一律 False），调用点把它丢掉⇒「MA 投了、DB 没说话」与
        # 「MA 压根没投出去」在盘上同形。这一行只落锚点，⛔ 落 title/body（两者都含房间名）。
        notify_ok = False
        try:
            notify_ok = mqtt.publish_notify(
                f"{room} 出现未识别人员", message,
                trace_id=trace_id, channel="vision", priority=5,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[Vision] 收件箱通知投递失败（已忽略）: {exc}")
        print(f"[Vision] butler/inbox/notify 投递: ok={notify_ok} trace_id={trace_id}")

    def _register_failure(
        self, room: str, stream: str, trigger: str, error: str,
        snapshot_path: str = "", device_ts: int | None = None,
    ) -> None:
        """失败退避 + vlm_failed 留痕（spec §6.4：恢复后不回填）。"""
        streak = self._fail_streak.get(room, 0) + 1
        self._fail_streak[room] = streak
        wait = min(_BACKOFF_BASE_S * (2 ** (streak - 1)), _BACKOFF_MAX_S)
        self._backoff_until[room] = time.monotonic() + wait
        self._bump_hour(room)  # 失败也计入上限，避免死循环打爆上游
        self._last_call[room] = time.monotonic()
        try:
            self.store.insert_behavior_event({
                "room": room, "camera_src": stream, "persons": [], "count": 0,
                "action": "vlm_failed", "trigger": trigger,
                "snapshot_path": snapshot_path, "raw_response": error[:2000],
                "status": "vlm_failed", "device_ts": device_ts,
            })
        except Exception as exc:  # noqa: BLE001
            print(f"[Vision] 失败事件落库异常: {exc}")
        self._last_result[room] = {
            "ts": now_local(self.config.tz_offset_hours).isoformat(),
            "error": error[:300], "backoff_s": wait, "trigger": trigger,
        }

    # ── TV 人脸事件入口 ───────────────────────────────────────────────────

    def record_face_event(
        self, room: str, persons: list[dict], trigger: str, device_ts: int | None,
        camera: str | None = None, client: str | None = None,
    ) -> dict:
        """TV 端人脸事件（spec §5.1）。空 persons = 「房间没人了」，直接入库不调 VLM。

        返回 dict 中 vlm_dispatched=False 且 needs_vlm=True 时，
        调用方（异步路由层）应自行 task_registry.create 派发 analyze_room。
        """
        if persons:
            if room in self._vlm_inflight:
                counts = self._skip_counts.setdefault(room, {})
                counts["vlm_inflight"] = counts.get("vlm_inflight", 0) + 1
                return {"accepted": True, "deduped": True, "vlm_dispatched": False,
                        "needs_vlm": False,
                        "reason": f"房间 {room} 上一次识别仍在执行"}
            self._vlm_inflight.add(room)
            # B-01: 不在工作线程里调 asyncio.create_task，由路由层在事件循环侧派发
            return {"accepted": True, "deduped": False, "vlm_dispatched": False,
                    "needs_vlm": True}
        self.store.insert_behavior_event({
            "room": room, "camera_src": camera or (self.camera_for_room(room) or {}).get("stream", ""),
            "persons": [], "count": 0, "action": "房间无人",
            "trigger": trigger or "count_change", "device_ts": device_ts,
            "status": "ok", "client": client or "",
        })
        return {"accepted": True, "deduped": False, "vlm_dispatched": False, "needs_vlm": False}

    def _dispatch_face_vlm(self, room: str, persons: list[dict], trigger: str,
                            device_ts: int | None, client: str | None = None) -> None:
        """在事件循环侧派发 VLM 分析任务（由异步路由调用）。"""
        task = task_registry.create(
            asyncio.to_thread(
                self.analyze_room, room,
                trigger=trigger or "identity_change",
                persons=persons, device_ts=device_ts, client=client,
            ),
            name=f"vision.analyze_room.{room}",
        )

        def _clear_inflight(_task, _room=room):
            self._vlm_inflight.discard(_room)

        task.add_done_callback(_clear_inflight)

    # ── 无 TV 房间巡检 ───────────────────────────────────────────────────

    async def face_node_keepalive_loop(self) -> None:
        """静态 Arcface 节点探活：每 20s 探一次 face_static_nodes 的 /api/health，可达就注册回池。
        解决「MA 重启清空节点池、电视/手机 app 只心跳不重注册 ⇒ 节点随 MA 重启丢失」的自愈。"""
        nodes = getattr(self.config, "face_static_nodes", []) or []
        if not nodes or self.face is None:
            return
        print(f"[Vision] 人脸节点探活已启动（{len(nodes)} 个静态节点）")
        while True:
            for nd in nodes:
                if not isinstance(nd, dict):
                    continue
                nid = str(nd.get("node_id") or "").strip()
                url = str(nd.get("url") or "").strip()
                if not nid or not url:
                    continue
                # 去重：同一 url 已有 app 自注册的在线节点时跳过静态兜底登记，
                # 避免同一物理设备出现两个 id（如 phone-mix-3 + phone-mix-3-xxxx）。
                # app 掉线后该条 TTL 掉，下一轮自然放行静态兜底补回。
                try:
                    if self.face.has_online_url(url, nid):
                        continue
                except Exception:  # noqa: BLE001 - 去重查询失败不阻塞兜底
                    pass
                try:
                    h = await asyncio.to_thread(
                        lambda u=url: httpx.get(u.rstrip("/") + "/api/health", timeout=3.0).json())
                    self.face.register(
                        nid, str(nd.get("node_type") or "default"), url,
                        str(nd.get("room") or ""),
                        engine_ready=bool(h.get("engine_ready")),
                        feature_sdk_version=str(nd.get("feature_sdk_version") or ""),
                        feature_len=int(nd.get("feature_len") or 0))
                except Exception:  # noqa: BLE001 - 不可达不注册（TTL 会掉），下轮再探
                    pass
            await asyncio.sleep(20)

    def _face_presence_tick(self) -> int:
        """一轮人脸在场采集（同步，由 loop 丢线程池）：每路启用摄像头取帧→ArcFace 识别→
        命中写一条 behavior_events（via=arcface，含 room/member_id）。返回写入条数。"""
        cfg = self.config
        if not getattr(cfg, "vision_face_presence_enabled", True):
            return 0
        if self.face is None or self.store is None:
            return 0
        members = self.store.list_members() if self.store else []
        name_to_id = {m.get("name"): m.get("id") for m in members if m.get("name")}
        cooldown = float(getattr(cfg, "vision_face_presence_write_cooldown_s", 300) or 0)
        skip_rooms = set(getattr(cfg, "vision_face_presence_skip_rooms", []) or [])
        fetch_timeout = float(getattr(cfg, "vision_presence_fetch_timeout_s", 30.0) or 30.0)
        written = 0
        for cam in list(self.cameras):
            if not cam.get("enabled", True):
                continue
            stream = cam.get("stream") or ""
            room = cam.get("room") or ""
            if not stream or not room:
                continue
            if room in skip_rooms:
                continue  # T1：该房间改由订阅融合话题供数，MA 不再自拉 frame.jpeg
            if (getattr(cfg, "vision_face_presence_light_gate", True)
                    and cfg.vision_light_gate and cam.get("light_gate", True)):
                try:
                    gate = self.room_light_state(room, cam)
                    if gate.get("gate_on") is False:
                        continue
                except Exception as exc:  # noqa: BLE001 - 门槛异常不阻断该路
                    print(f"[Vision] 人脸在场光线门槛 {room} 异常: {exc}")
                    continue
            try:
                frame, _ms = self.fetch_frame(stream, timeout=fetch_timeout)
                res = self.recognize_face(frame, room)
            except Exception as exc:  # noqa: BLE001 - 取帧/识别失败跳过该路
                print(f"[Vision] 人脸在场取帧/识别 {room} 异常: {exc}")
                continue
            if not res:
                continue
            key = (room, res.get("name"))
            now_m = time.monotonic()
            if cooldown > 0 and (now_m - self._face_presence_last.get(key, -1e9)) < cooldown:
                continue
            try:
                self.store.insert_behavior_event({
                    "room": room,
                    "camera_src": stream,
                    "persons": [{
                        "name": res.get("name"),
                        "member_id": name_to_id.get(res.get("name")),
                        "via": "arcface",
                        "match_confidence": res.get("confidence"),
                        "confidence": res.get("confidence"),
                        **({"raw_score": float(res["raw_score"])}
                           if isinstance(res.get("raw_score"), (int, float)) else {}),
                        **({"candidate": str(res["candidate"])} if res.get("candidate") else {}),
                    }],
                    "count": 1,
                    "action": "face_presence",
                    "confidence": res.get("confidence"),
                    "trigger": "face_presence",
                    "status": "ok",
                    "client": "ma",
                })
            except Exception as exc:  # noqa: BLE001
                print(f"[Vision] 人脸在场写事件 {room} 异常: {exc}")
                continue
            self._face_presence_last[key] = now_m
            written += 1
            print(f"[Vision] 人脸在场 {room}: {res.get('name')} "
                  f"conf={res.get('confidence')} node={res.get('node')}")
        return written

    async def face_presence_loop(self) -> None:
        """人脸在场采集循环：按周期跑 ``_face_presence_tick``（MA 自己的 ArcFace，不花 VLM）。"""
        cfg = self.config
        if not getattr(cfg, "vision_face_presence_enabled", True):
            print("[Vision] 人脸在场采集未启用")
            return
        interval = max(30, int(getattr(cfg, "vision_face_presence_interval_s", 120) or 120))
        print(f"[Vision] 人脸在场采集已启动（每 {interval}s）")
        while True:
            try:
                await asyncio.sleep(interval)
                if not cfg.vision_enabled:
                    continue
                n = await asyncio.to_thread(self._face_presence_tick)
                if n:
                    print(f"[Vision] 人脸在场本轮写入 {n} 条")
            except asyncio.CancelledError:
                print("[Vision] 人脸在场采集已停止")
                break
            except Exception as exc:  # noqa: BLE001
                print(f"[Vision] 人脸在场循环异常: {exc}")

    async def patrol_loop(self) -> None:
        """常驻巡检：每 vision_no_tv_interval_s 对所有 no_tv 摄像头跑一次识别。

        总开关关闭时空转；每日首次 tick 顺带清理过期快照。
        """
        print("[Vision] 巡检任务已启动")
        while True:
            try:
                interval = max(30, int(self.config.vision_no_tv_interval_s or 300))
                await asyncio.sleep(interval)
                if not self.config.vision_enabled:
                    continue
                today = now_local(self.config.tz_offset_hours).strftime("%Y-%m-%d")
                if self._last_cleanup_day != today:
                    self._last_cleanup_day = today
                    try:
                        removed = await asyncio.to_thread(self._cleanup_snapshots)
                        if removed:
                            print(f"[Vision] 清理过期快照 {removed} 个")
                    except Exception as exc:  # noqa: BLE001
                        print(f"[Vision] 快照清理异常: {exc}")
                for camera in list(self.cameras):
                    if not camera.get("no_tv") or not camera.get("enabled", True):
                        continue
                    room = camera.get("room") or ""
                    try:
                        res = await asyncio.to_thread(
                            self.analyze_room, room, camera=camera, trigger="patrol"
                        )
                        if res.get("skipped"):
                            continue  # 冷却/门槛拦截属常态，静默
                    except Exception as exc:  # noqa: BLE001
                        print(f"[Vision] 巡检 {room} 异常: {exc}")
            except asyncio.CancelledError:
                print("[Vision] 巡检任务已停止")
                break
            except Exception as exc:  # noqa: BLE001
                print(f"[Vision] 巡检循环异常: {exc}")

    def start(self) -> None:
        if self._patrol_task is None or self._patrol_task.done():
            self._patrol_task = task_registry.create(
                self.patrol_loop(), name="vision.patrol"
            )
        if self._keepalive_task is None or self._keepalive_task.done():
            self._keepalive_task = task_registry.create(
                self.face_node_keepalive_loop(), name="vision.face_node_keepalive"
            )
        if self._face_presence_task is None or self._face_presence_task.done():
            self._face_presence_task = task_registry.create(
                self.face_presence_loop(), name="vision.face_presence"
            )

    async def stop(self) -> None:
        for _t in (self._patrol_task, self._keepalive_task, self._face_presence_task):
            if _t is not None:
                _t.cancel()
                try:
                    await _t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._patrol_task = None
        self._keepalive_task = None
        self._face_presence_task = None

    # ── 状态（设置页运行状态块）──────────────────────────────────────────

    async def status(self) -> dict:
        """P1-19: 改 async + 并发查询，避免 N 路摄像头串行同步 HTTP 阻塞事件循环。"""
        import asyncio
        cfg = self.config

        async def _room_status(camera):
            room = camera.get("room") or ""
            # room_light_state 里的 _light_on 是同步 HTTP（带缓存），放线程池
            gate = await asyncio.to_thread(self.room_light_state, room, camera)
            backoff = self._backoff_remaining(room)
            return {
                "room": room,
                "stream": camera.get("stream"),
                "enabled": bool(camera.get("enabled", True)),
                "no_tv": bool(camera.get("no_tv")),
                "light_gate": bool(camera.get("light_gate", True)) and bool(cfg.vision_light_gate),
                "gate_on": gate.get("gate_on"),
                "gate_reason": gate.get("reason"),
                "degraded": gate.get("degraded", False),
                "lights": gate.get("lights", []),
                "calls_this_hour": self._hour_count(room),
                "max_per_hour": int(cfg.vision_max_per_hour or 20),
                "cooldown_remaining_s": round(
                    max(0.0, cfg.vision_cooldown_s - (time.monotonic() - self._last_call.get(room, -1e9)))
                ),
                "backoff_remaining_s": round(backoff),
                "skips": dict(self._skip_counts.get(room, {})),
                "last_result": self._last_result.get(room),
            }

        rooms = await asyncio.wait_for(
            asyncio.gather(*[_room_status(cam) for cam in self.cameras]),
            timeout=15.0,
        )
        return {
            "enabled": bool(cfg.vision_enabled),
            "light_gate": bool(cfg.vision_light_gate),
            "patrol_interval_s": int(cfg.vision_no_tv_interval_s or 300),
            "rooms": rooms,
        }

    # ── 体检（设置页测试按钮）────────────────────────────────────────────

    def test_camera(
        self, stream: str, *, go2rtc_user: str | None = None, go2rtc_pass: str | None = None,
    ) -> dict:
        """取一帧返回 base64 预览 + 耗时，供摄像头设置联调。

        凭据用表单当前值（未保存也能测）；表单没填则回退已保存配置。"""
        # 只有当表单同时提供了用户名和密码（密码不是掩码占位）时才用表单值；
        # 否则回退到已保存配置，避免「用户名明文、密码被掩码」导致传空密码鉴权失败。
        auth = None
        if go2rtc_user and go2rtc_pass is not None:
            auth = (go2rtc_user, go2rtc_pass)
        elif self.config.go2rtc_user:
            auth = (self.config.go2rtc_user, self.config.go2rtc_pass)
        try:
            frame, ms = self.fetch_frame(stream, auth=auth)
        except httpx.HTTPStatusError as exc:
            creds_hint = "已携带凭据" if auth else "未携带凭据（请检查是否填写并保存了 go2rtc 用户名/密码）"
            if exc.response.status_code == 401:
                raise RuntimeError(
                    f"go2rtc 鉴权失败(401)：流 '{stream}' {creds_hint}。"
                    "请在下方「识别频率与门槛」卡片填写 go2rtc 用户名/密码，点击「保存配置」后再试"
                ) from exc
            if exc.response.status_code == 404:
                raise RuntimeError(
                    f"go2rtc 流不存在(404)：'{stream}'。请确认 go2rtc 中已配置该流名"
                ) from exc
            raise RuntimeError(f"go2rtc 取帧失败({exc.response.status_code})：{exc.response.text[:200]}") from exc
        return {
            "size": len(frame),
            "latency_ms": ms,
            "preview": "data:image/jpeg;base64," + base64.b64encode(frame).decode(),
        }

    def test_llm(
        self, stream: str | None = None, *,
        go2rtc_user: str | None = None, go2rtc_pass: str | None = None,
        vlm_base_url: str | None = None, vlm_api_key: str | None = None,
        vlm_model: str | None = None, vlm_endpoint_path: str | None = None,
    ) -> dict:
        """端到端体检：取帧 → VLM 简单提问 → 返回回答与耗时。

        go2rtc / VLM 凭据均可用表单当前值覆盖（未保存也能测）。"""
        if not stream:
            cam = next((c for c in self.cameras if c.get("enabled", True)), None)
            if not cam:
                return {"ok": False, "error": "尚未注册任何启用的摄像头"}
            stream = cam.get("stream") or ""
        # 同 test_camera：密码为 None（掩码占位或未提供）时回退已保存配置
        auth = None
        if go2rtc_user and go2rtc_pass is not None:
            auth = (go2rtc_user, go2rtc_pass)
        elif self.config.go2rtc_user:
            auth = (self.config.go2rtc_user, self.config.go2rtc_pass)
        frame, fetch_ms = self.fetch_frame(stream, auth=auth)
        prompt = "这是家庭监控画面。简短回答：1)几个人 2)每人在做什么 3)画面光线如何。"
        text, ms = self.vlm_analyze(
            frame, prompt,
            base_url=vlm_base_url, api_key=vlm_api_key, model=vlm_model,
            endpoint_path=vlm_endpoint_path,
        )
        return {"ok": True, "stream": stream, "fetch_ms": fetch_ms,
                "latency_ms": ms, "answer": text[:2000]}

    # ── MCP / 内置 LLM 共用高层接口 ────────────────────────────────────────

    def list_cameras(self, only_enabled: bool = True) -> list[dict]:
        """返回对 LLM 友好的摄像头精简结构。"""
        out = []
        for c in self.cameras:
            if only_enabled and not bool(c.get("enabled", True)):
                continue
            out.append({
                "room": c.get("room") or "",
                "stream": c.get("stream") or "",
                "enabled": bool(c.get("enabled", True)),
                "no_tv": bool(c.get("no_tv")),
                "light_gate": bool(c.get("light_gate", True)),
            })
        return out

    def analyze_scene(
        self, room: str | None = None, stream: str | None = None,
        prompt: str | None = None, preset: str = "people",
        prompt_preset: str | None = None,
        bypass_limits: bool = True, include_preview: bool = False,
    ) -> dict:
        """取一帧 → VLM 识别 → 返回文字描述（默认不含图片，隐私优先）。

        供 MCP / 内置 LLM 调用：用户问「看看谁在客厅」「客厅有没有异常」时，
        由 LLM 选择 preset 或提供自定义 prompt。显式调用默认绕过光线门槛与
        每小时调用上限（bypass_limits=True），立即取帧。

        ``prompt_preset`` 是工具 schema 暴露给 LLM 的参数名，与 ``preset``
        同义；传入时以 ``prompt_preset`` 为准，保证 MCP / 内置 LLM 调用一致。

        失败遵循 spec §10：降级为缺数据文字说明，不抛出到请求链路。
        """
        # 统一 preset 别名：工具侧叫 prompt_preset，服务侧内部叫 preset
        if prompt_preset is not None:
            preset = prompt_preset

        # 1) 解析摄像头
        cam: dict | None = None
        if stream:
            cam = next((c for c in self.cameras if c.get("stream") == stream), None)
        if cam is None and room:
            key = room.strip().lower()
            cam = next(
                (c for c in self.cameras if (c.get("room") or "").strip().lower() == key),
                None,
            )
        if cam is None:
            cam = next((c for c in self.cameras if c.get("enabled", True)), None)
        if cam is None:
            return {"ok": False, "error": "尚未配置任何摄像头，请先在视觉识别设置页添加"}
        resolved_room = cam.get("room") or ""
        resolved_stream = cam.get("stream") or ""
        if not resolved_stream:
            return {"ok": False, "error": f"摄像头『{resolved_room}』未配置 go2rtc 流名"}

        # 2) 组装提示词
        if preset == "custom":
            effective_prompt = (prompt or "").strip() or _PROMPT_PRESETS["people"]
        elif prompt and prompt.strip():
            effective_prompt = prompt.strip()
        else:
            effective_prompt = _PROMPT_PRESETS.get(preset, _PROMPT_PRESETS["people"])

        # 3) 取帧（直接调用 fetch_frame 已绕过巡逻调度内的光线门槛/冷却）
        try:
            frame, fetch_ms = self.fetch_frame(resolved_stream)
        except httpx.HTTPStatusError as exc:
            creds_hint = "（请检查 go2rtc 用户名/密码是否已保存）" if exc.response.status_code == 401 else ""
            return {"ok": False, "error": f"go2rtc 取帧失败({exc.response.status_code}){creds_hint}",
                    "room": resolved_room, "stream": resolved_stream}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"go2rtc 取帧失败：{exc}",
                    "room": resolved_room, "stream": resolved_stream}

        # 4) VLM 识别
        try:
            text, vlm_ms = self.vlm_analyze(frame, effective_prompt)
            text = (text or "").strip()
            if not text:
                return {"ok": False, "error": "VLM 返回空内容（会话可能失效，请检查 VLM 配置）",
                        "room": resolved_room, "stream": resolved_stream,
                        "fetch_ms": fetch_ms}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"VLM 识别失败：{exc}",
                    "room": resolved_room, "stream": resolved_stream,
                    "fetch_ms": fetch_ms}

        # 4.5) 生物识别补认（face_node_pool）：有在线 Arcface 节点时整帧识别，
        # 命中则随结果一并返回 face_recognition；无节点/失败不报错（降级 VLM）。
        face_rec: dict | None = None
        if self.face is not None:
            try:
                face_rec = self.recognize_face(frame, resolved_room)
            except Exception as exc:  # noqa: BLE001
                print(f"[Vision] analyze_scene 人脸补认异常（已忽略）: {exc}")

        result = {
            "ok": True,
            "room": resolved_room,
            "stream": resolved_stream,
            "preset": preset,
            "description": text,
            "fetch_ms": fetch_ms,
            "vlm_ms": vlm_ms,
            "captured_at": now_local(self.config.tz_offset_hours).isoformat(timespec="seconds"),
            "bypassed_limits": bool(bypass_limits),
            "face_recognition": face_rec,
        }
        if include_preview:
            result["preview"] = "data:image/jpeg;base64," + base64.b64encode(frame).decode()
        return result
