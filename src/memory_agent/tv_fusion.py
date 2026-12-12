"""电视端融合识别订阅（T2）——订阅 ``tv/livingroom/face[/fused]``，归一化写入 perception_events。

背景：电视端（TV_CAM）已把「TV 相机 + 米家客厅」融合识别结果按 5 秒周期发布到
``tv/livingroom/face/fused``（另 ``tv/livingroom/face`` 为单帧实时结果）。MA 侧按
《交接单-MA-融合识别与多房间调度-20261212》T2 订阅这两路、统一口径入库，并按
``person + room`` 去重，避免同一人两路被算成两个人。

默认关闭（``tv_fusion_enabled=False``）：未确认 broker 订阅权限前不接，保持现网不变。
开启后为旁路：任何异常吞掉、绝不影响主链路（同 mqtt_bridge 的旁路约束）。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from typing import Any, Optional

from . import perception_ingest as pi

try:  # paho 可选：缺了只是不订阅
    import paho.mqtt.client as mqtt

    _PAHO_AVAILABLE = True
except Exception:  # pragma: no cover - 取决于运行环境
    mqtt = None  # type: ignore[assignment]
    _PAHO_AVAILABLE = False

FACE_TOPIC = "tv/livingroom/face"
FUSED_TOPIC = "tv/livingroom/face/fused"


class TvFusionSubscriber:
    """订阅电视融合识别话题 → 归一化 PerceptionEvent → 入库（person+room 去重）。"""

    def __init__(self, config: Any, store: Any, client_factory=None) -> None:
        self.config = config
        self.store = store
        self._client = None
        self._factory = client_factory or self._default_factory
        self._dedup: dict[tuple, float] = {}
        self._lock = threading.Lock()
        self._closed = False

    def enabled(self) -> bool:
        return bool(getattr(self.config, "tv_fusion_enabled", False))

    def start(self) -> bool:
        if not self.enabled():
            return False
        client = self._factory()
        self._client = client
        return client is not None

    def stop(self) -> None:
        self._closed = True
        c = self._client
        self._client = None
        if c is not None:
            try:
                c.loop_stop()
                c.disconnect()
            except Exception:  # noqa: BLE001 - 关停失败不影响进程退出
                pass

    # ── 连接 / 订阅 ────────────────────────────────────────────────────────
    def _default_factory(self):
        if not _PAHO_AVAILABLE:
            print("[TvFusion] paho-mqtt 不可用，跳过订阅")
            return None
        host = getattr(self.config, "tv_mqtt_host", "") or ""
        if not host:
            return None
        port = int(getattr(self.config, "tv_mqtt_port", 1883) or 1883)
        cid = f"memory-agent-fusion-{int(time.time())}"
        try:
            try:
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=cid)
            except AttributeError:
                client = mqtt.Client(client_id=cid)
        except Exception as exc:  # noqa: BLE001
            print(f"[TvFusion] 创建客户端失败: {exc}")
            return None
        user = getattr(self.config, "tv_mqtt_user", "") or ""
        if user:
            client.username_pw_set(user, getattr(self.config, "tv_mqtt_pass", "") or "")
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        try:
            client.connect(host, port, keepalive=60)
            client.loop_start()
        except Exception as exc:  # noqa: BLE001
            print(f"[TvFusion] 连接 broker 失败: {exc}")
            return None
        return client

    def _on_connect(self, client, userdata, flags, rc, *args):  # noqa: ANN001
        if rc == 0:
            try:
                client.subscribe([(FACE_TOPIC, 0), (FUSED_TOPIC, 0)])
                print(f"[TvFusion] 已订阅融合话题 {FACE_TOPIC} / {FUSED_TOPIC}")
            except Exception as exc:  # noqa: BLE001
                print(f"[TvFusion] 订阅失败: {exc}")
        else:
            print(f"[TvFusion] 连接被拒 rc={rc}")

    # ── 解析 / 入库 ────────────────────────────────────────────────────────
    @staticmethod
    def _parse(topic: str, payload: Any) -> Optional[dict]:
        try:
            text = payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else str(payload)
            data = json.loads(text)
        except Exception:  # noqa: BLE001 - 非 JSON 丢
            return None
        if not isinstance(data, dict):
            return None
        name = str(data.get("name") or "").strip()
        if not name:
            return None
        sim = data.get("similarity")
        try:
            score = float(sim) if sim is not None else None
        except (TypeError, ValueError):
            score = None
        if score is not None and score > 1.0:  # 兼容 0~100 口径
            score = score / 100.0
        if topic == FUSED_TOPIC:
            from_tv = bool(data.get("fromTv"))
            from_pano = bool(data.get("fromPano"))
        else:  # 单帧实时结果来自电视本机
            from_tv = True
            from_pano = False
        return {
            "name": name,
            "score": score,
            "from_tv": from_tv,
            "from_pano": from_pano,
            "ts_ms": data.get("ts"),
        }

    def _ingest(self, parsed: dict) -> int:
        room = str(getattr(self.config, "tv_fusion_room", "客厅") or "客厅")
        if parsed["from_tv"]:
            source = "tv"
        elif parsed["from_pano"]:
            source = f"mijia:{room}"
        else:
            source = "tv"
        ts_iso = None
        if parsed.get("ts_ms") is not None:
            try:
                ts_iso = datetime.fromtimestamp(float(parsed["ts_ms"]) / 1000.0).isoformat(sep="T")
            except (TypeError, ValueError, OSError):
                ts_iso = None
        if not ts_iso:
            ts_iso = datetime.now().isoformat(sep="T")
        ev = pi.PerceptionEvent(
            source=source,
            kind="face_known",
            room=room,
            entity_id="",
            confidence=parsed.get("score"),
            payload={
                "person": parsed["name"],
                "matched": True,
                "fromTv": parsed["from_tv"],
                "fromPano": parsed["from_pano"],
                "score": parsed.get("score"),
            },
            raw_event=None,
            server_ts=ts_iso,
        )
        return pi.ingest_event(self.store, ev)

    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        if self._closed:
            return
        try:
            topic = getattr(msg, "topic", "")
            if topic not in (FACE_TOPIC, FUSED_TOPIC):
                return
            parsed = self._parse(topic, getattr(msg, "payload", b""))
            if not parsed:
                return
            room = str(getattr(self.config, "tv_fusion_room", "客厅") or "客厅")
            key = (parsed["name"], room)
            now = time.monotonic()
            cool = float(getattr(self.config, "tv_fusion_dedup_s", 10.0) or 0.0)
            with self._lock:
                if cool > 0 and (now - self._dedup.get(key, -1e18)) < cool:
                    return
                self._dedup[key] = now
            self._ingest(parsed)
        except Exception as exc:  # noqa: BLE001 - 旁路：绝不影响主链路
            print(f"[TvFusion] 处理消息异常: {exc}")
