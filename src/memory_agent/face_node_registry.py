"""人脸识别节点池（ArcFace 可插拔节点）

设计要点
--------
* 节点（TV / 手机）启动后 ``register``，定时 ``heartbeat`` 续活；
* memory-agent 按节点类型给稳定性权重（``phone=100`` / ``tv=20``），
  选路时取权重最高的**在线**节点；
* 心跳超时（>120s）自动剔除，避免打到已死节点拖垮识别链路；
* 选路失败 / 节点调用失败 → 返回 ``None``，由上层降级到 VLM（不报错）。

节点契约（memory-agent → 节点）
---------------------------------
* 注册：``POST /api/face/node/register``  ``{node_id, node_type, url, room?}``
* 心跳：``POST /api/face/node/heartbeat`` ``{node_id}``
* 识别：``POST {node.url}/recognize``      ``{image, min_conf}``
         → ``{name, confidence}`` 或 ``{faces:[{name, confidence, box?}]}``
* 人脸库下行：节点 ``GET /face/lib`` 拿全部成员特征；
  上行回写：节点 ``POST /face/lib`` ``{member_id, face_feature}``。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

_HEARTBEAT_TTL_S = 120.0         # 心跳超时阈值：超过即视为离线并剔除（TV端默认60s心跳，留2倍余量）
# 节点权重：docker 版 ArcFace 为**主节点**（常开、算力稳），电视端为**副节点**（开机才在），
# 手机端为**兜底**（IMAGE 模式、`capture_enabled=false` 不产数据、且不宜长期插电常开）。
# 拓扑（2026-12-04 出资人定主/副；2026-12-10 按端侧反馈把 phone 从 100 降为兜底：
# 「权重最高却不产生数据，与设计意图相反」）：
# 主 docker 200 > 副 tv 20 > 兜底 phone 10 = default 10。
_NODE_WEIGHTS = {"docker": 200, "tv": 20, "phone": 10, "default": 10}


@dataclass
class FaceNode:
    node_id: str
    node_type: str
    url: str
    room: str = ""
    weight: int = 0
    last_heartbeat: float = 0.0
    registered_at: float = 0.0
    last_error: str = ""
    # P0-5：节点上报的引擎/特征格式（选路时跳过 engine_ready=False 的节点）
    engine_ready: bool = True
    feature_sdk_version: str = ""
    feature_len: int = 0


class FaceNodeRegistry:
    """进程内 ArcFace 节点注册表（不落盘，重启后由节点重新注册）。"""

    def __init__(self, heartbeat_ttl_s: float = _HEARTBEAT_TTL_S) -> None:
        self._ttl = heartbeat_ttl_s
        self._lock = threading.RLock()
        self._nodes: dict[str, FaceNode] = {}

    # ── 写 ────────────────────────────────────────────────────────────────

    def register(
        self, node_id: str, node_type: str, url: str, room: str = "",
        engine_ready: bool = True, feature_sdk_version: str = "", feature_len: int = 0,
    ) -> dict:
        node_id = (node_id or "").strip()
        if not node_id or not url:
            return {"ok": False, "error": "node_id 与 url 必填"}
        node_type = (node_type or "default").strip().lower()
        weight = _NODE_WEIGHTS.get(node_type, _NODE_WEIGHTS["default"])
        now = time.monotonic()
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None:
                node = FaceNode(
                    node_id=node_id, node_type=node_type, url=url, room=room,
                    weight=weight, last_heartbeat=now, registered_at=now,
                    engine_ready=bool(engine_ready),
                    feature_sdk_version=str(feature_sdk_version or ""),
                    feature_len=int(feature_len or 0),
                )
                self._nodes[node_id] = node
            else:
                # 已存在：更新元数据并刷新心跳（幂等重注册）
                node.node_type = node_type
                node.url = url
                node.room = room
                node.weight = weight
                node.last_heartbeat = now
                node.last_error = ""
                node.engine_ready = bool(engine_ready)
                node.feature_sdk_version = str(feature_sdk_version or "")
                node.feature_len = int(feature_len or 0)
        return {"ok": True, "node_id": node_id, "node_type": node_type, "weight": weight,
                "engine_ready": bool(engine_ready)}

    def heartbeat(self, node_id: str) -> dict:
        node_id = (node_id or "").strip()
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None:
                return {"ok": False, "error": "节点未注册", "registered": False}
            node.last_heartbeat = time.monotonic()
            node.last_error = ""
            return {"ok": True, "node_id": node_id}

    def unregister(self, node_id: str) -> dict:
        node_id = (node_id or "").strip()
        with self._lock:
            self._nodes.pop(node_id, None)
        return {"ok": True, "node_id": node_id}

    def mark_error(self, node_id: str, err: str) -> None:
        """记录节点最近一次调用错误（仅诊断用；剔除仍靠心跳 TTL）。"""
        with self._lock:
            node = self._nodes.get(node_id)
            if node is not None:
                node.last_error = str(err)[:200]

    # ── 读 / 选路 ──────────────────────────────────────────────────────────

    def _online(self, node: FaceNode) -> bool:
        return (time.monotonic() - node.last_heartbeat) <= self._ttl

    def has_online_url(self, url: str, exclude_id: str = "") -> bool:
        """是否已有其它在线节点占用了同一 url。

        静态兜底（keepalive）用：app 已自注册同一物理设备（如手机自报
        ``phone-mix-3-xxxx``）时，不再重复登记静态 id（``phone-mix-3``），
        避免同一设备在池里出现两个节点、口径混乱。app 掉线后该条 TTL 掉，
        再由此处放行静态兜底补回。
        """
        u = (url or "").rstrip("/")
        if not u:
            return False
        with self._lock:
            for n in self._nodes.values():
                if n.node_id == exclude_id:
                    continue
                if (n.url or "").rstrip("/") == u and self._online(n):
                    return True
        return False

    def list_nodes(self) -> list[dict]:
        with self._lock:
            out = []
            for n in self._nodes.values():
                out.append({
                    "node_id": n.node_id,
                    "node_type": n.node_type,
                    "url": n.url,
                    "room": n.room,
                    "weight": n.weight,
                    "online": self._online(n),
                    "last_heartbeat_s_ago": round(time.monotonic() - n.last_heartbeat, 1),
                    "last_error": n.last_error,
                    "engine_ready": n.engine_ready,
                    "feature_sdk_version": n.feature_sdk_version,
                    "feature_len": n.feature_len,
                })
            # 在线优先，其次权重降序
            out.sort(key=lambda d: (not d["online"], -d["weight"]))
            return out

    def select_node(self, room: str | None = None, require_engine_ready: bool = True) -> FaceNode | None:
        """选权重最高的在线节点；可选按 room 优先同房间节点。

        ``require_engine_ready=True``（默认）：**跳过 engine_ready=False 的节点**——手机/电视上报
        引擎未就绪（如未配虹软 keys）时若照常选中，请求打过去必失败、MA 只会稳定降级 VLM。
        无可用节点返回 None（上层降级 VLM）。"""
        with self._lock:
            candidates = [
                n for n in self._nodes.values()
                if self._online(n) and (n.engine_ready or not require_engine_ready)
            ]
            if not candidates:
                return None

            def _key(n: FaceNode):
                # 主节点优先：先比权重（docker 主 200 > 电视副 20），同权重再按「同房间」优先。
                # （2026-12-04 出资人定拓扑：docker 主 / 电视副 ⇒ 权重必须压过同房偏好）
                same_room = 1 if (room and n.room and n.room == room) else 0
                return (n.weight, same_room)

            return max(candidates, key=_key)
