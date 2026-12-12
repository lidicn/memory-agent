"""人脸识别节点池路由（face_node_pool）

端点
----
* ``POST /api/face/node/register``   设备端点（vision_device_token）：节点注册
* ``POST /api/face/node/heartbeat``  设备端点：续活心跳
* ``GET  /api/face/node/lib``        设备端点：节点下行人脸库（取成员特征）
* ``POST /api/face/node/lib``        设备端点：节点上行回写成员特征
* ``GET  /api/face/lib``             WebUI（JWT）：人脸库
* ``POST /api/face/lib``             WebUI（JWT）：回写成员特征
* ``POST /api/face/recognize``       WebUI（JWT）：统一识别路由（选路 → Arcface 节点）

识别/降级语义见 face_node_registry 与 vision_service.recognize_face。
节点侧设备端点统一放 ``/api/face/node/*``，与 WebUI 的 ``/api/face/*`` 区分，
避免设备令牌与 JWT 在中间件层冲突。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import secrets
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..startup_health import get_state
from .deps import error, json_body, ok, require_user, runtime


# ── P1 人脸三件套（图+特征+quality）：裁剪图落盘 / 下行内联 ──────────────────────
# 图是敏感数据：仅落本机卷 /data/face_images、由设备令牌或登录用户经下行内联取用，
# ⛔ 不进文档/日志；DB 只存 image_sha256 引用，备份（DB 快照）不搬运原图。
_FACE_IMG_MAX_BYTES = 512 * 1024


def _face_images_dir(rt) -> str:
    base = getattr(getattr(rt, "config", None), "data_dir", "") or "/data"
    d = os.path.join(base, "face_images")
    os.makedirs(d, exist_ok=True)
    return d


def _save_face_image(rt, image_b64: str) -> str:
    """解码 base64 裁剪图 → /data/face_images/<sha256>.jpg，返回 sha256；无效返回 ''。"""
    s = (image_b64 or "").strip()
    if not s:
        return ""
    if s.startswith("data:") and "," in s:
        s = s.split(",", 1)[1]
    try:
        raw = base64.b64decode(s)
    except Exception:  # noqa: BLE001
        return ""
    if not raw or len(raw) > _FACE_IMG_MAX_BYTES:
        return ""
    sha = hashlib.sha256(raw).hexdigest()
    try:
        path = os.path.join(_face_images_dir(rt), sha + ".jpg")
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(raw)
    except Exception as exc:  # noqa: BLE001
        print(f"[face_lib] 存人脸裁剪图失败: {exc}")
        return ""
    return sha


def _attach_face_images(rt, res: dict) -> dict:
    """下行 payload 内联 image_b64：按每条模板的 image_sha256 读落盘图（API 层、锁外做）。"""
    try:
        base = None
        for m in res.get("members") or []:
            for it in m.get("features") or []:
                sha = (it.get("image_sha256") or "").strip()
                if not sha:
                    continue
                if base is None:
                    base = _face_images_dir(rt)
                path = os.path.join(base, sha + ".jpg")
                if os.path.exists(path):
                    with open(path, "rb") as f:
                        raw = f.read()
                    if raw and len(raw) <= _FACE_IMG_MAX_BYTES:
                        it["image_b64"] = base64.b64encode(raw).decode()
    except Exception as exc:  # noqa: BLE001 - 内联失败不影响特征下发
        print(f"[face_lib] 内联裁剪图失败: {exc}")
    return res


def _require_device_ready():
    """DB 未 ready（starting/db_check）时给设备端返回 503+Retry-After，
    避免启动期表还没建就抛 `no such table` 500（节点侧按 Retry-After 重试即可）。"""
    st = get_state()
    if st != "ready":
        return JSONResponse(
            {"ok": False, "error": "DB 初始化中，请稍后重试", "stage": st},
            status_code=503, headers={"Retry-After": "10"})
    return None


def _check_device_token(request: Request) -> bool:
    """复用视觉设备令牌（与 /api/events/face 同源）。空令牌视为未启用 → 拒绝。"""
    token = (runtime(request).config.vision_device_token or "").strip()
    if not token:
        return False
    auth = request.headers.get("authorization", "")
    return secrets.compare_digest(auth, f"Bearer {token}")


def _require_device(request: Request):
    if not _check_device_token(request):
        return error("无效的设备令牌", 401)
    wait = _require_device_ready()
    if wait:
        return wait
    return None


def _resolve_member_id(rt, member_id: str, name: str) -> str:
    member_id = (member_id or "").strip()
    if member_id:
        return member_id
    name = (name or "").strip()
    if name:
        member = next(
            (m for m in rt.store.list_members() if m.get("name") == name), None
        )
        if member:
            return member.get("id") or ""
    return ""


def _resolve_match_threshold(cfg, node_id: str) -> float:
    """节点匹配阈值：优先按节点覆盖（face_node_thresholds），否则全局 face_match_threshold；
    非法值一律回落 0.8（⛔ 让坏配置把阈值变成 0/负数）。"""
    threshold = 0.8
    try:
        threshold = float(getattr(cfg, "face_match_threshold", 0.8) or 0.8)
    except (TypeError, ValueError):
        threshold = 0.8
    for ov in (getattr(cfg, "face_node_thresholds", []) or []):
        if isinstance(ov, dict) and str(ov.get("node_id") or "") == node_id:
            try:
                threshold = float(ov.get("threshold"))
            except (TypeError, ValueError):
                pass
            break
    return threshold


async def face_node_register(request: Request):
    """Arcface 节点注册：{node_id, node_type(tv|phone), url, room?}。"""
    deny = _require_device(request)
    if deny:
        return deny
    body = await json_body(request)
    node_id = (body.get("node_id") or "").strip()
    node_type = (body.get("node_type") or "").strip() or "default"
    url = (body.get("url") or "").strip()
    room = (body.get("room") or "").strip()
    if not node_id or not url:
        return error("node_id 与 url 必填")
    # M19: SSRF 护栏——识别时会把摄像头帧 POST 到该 url
    from ..outbound_guard import validate_outbound_url
    _err = validate_outbound_url(url)
    if _err:
        return error(f"节点 url 不被允许: {_err}")
    reg = runtime(request).face
    res = reg.register(
        node_id, node_type, url, room,
        engine_ready=bool(body.get("engine_ready", True)),
        feature_sdk_version=(body.get("feature_sdk_version") or "").strip(),
        feature_len=int(body.get("feature_len") or 0),
    )
    if not res.get("ok"):
        return error(res.get("error", "注册失败"))
    return ok({"message": f"节点已注册: {node_id}（{node_type}）", **res})


async def face_node_heartbeat(request: Request):
    """节点心跳续活：{node_id}。"""
    deny = _require_device(request)
    if deny:
        return deny
    body = await json_body(request)
    node_id = (body.get("node_id") or "").strip()
    if not node_id:
        return error("node_id 必填")
    res = runtime(request).face.heartbeat(node_id)
    if not res.get("ok"):
        return error(res.get("error", "心跳失败"))
    rt = runtime(request)
    try:
        res["lib_version"] = await asyncio.to_thread(rt.store.get_face_lib_version)
    except Exception:  # noqa: BLE001 - 版本读不到不影响心跳
        res["lib_version"] = 0
    # 2026-12-10：随心跳下发匹配阈值（端侧可按节点覆盖），调阈值不用重新发版。
    res["match_threshold"] = _resolve_match_threshold(rt.config, node_id)
    return ok(res)


async def face_node_lib_get(request: Request):
    """节点下行人脸库：返回已注册特征的成员清单（含 face_feature）。设备端点。"""
    deny = _require_device(request)
    if deny:
        return deny
    since = 0
    try:
        since = int(request.query_params.get("since") or 0)
    except (TypeError, ValueError):
        since = 0
    rt = runtime(request)
    res = await asyncio.to_thread(rt.store.get_face_lib, since)
    res = await asyncio.to_thread(_attach_face_images, rt, res)
    return ok(res)


async def face_node_lib_post(request: Request):
    """节点上行回写成员特征：{member_id | name, face_feature}。设备端点。"""
    deny = _require_device(request)
    if deny:
        return deny
    body = await json_body(request)
    face_feature = body.get("face_feature")
    if face_feature is None:
        return error("face_feature 必填")
    rt = runtime(request)
    member_id = await asyncio.to_thread(
        _resolve_member_id, rt, body.get("member_id"), body.get("name")
    )
    if not member_id:
        # P1 修复：设备端自动注册——name 不存在则自动创建成员
        # 设备端（ArcFace TV 节点）是人脸注册入口，用户在电视上注册新人脸时
        # MA 数据库里还没有这个成员，不应要求先在 WebUI 手动创建。
        name = (body.get("name") or "").strip()
        if name:
            new_member = await asyncio.to_thread(rt.store.create_member, name)
            member_id = new_member.get("id", "")
            print(f"[face_node_lib] 设备端自动创建成员: {name} -> {member_id}")
    if not member_id:
        return error("需提供 member_id 或可识别的 name")
    sdk_version = (body.get("sdk_version") or "arcsoft_3.0_android").strip()
    node_id = (body.get("node_id") or "").strip()
    sdk_version = (body.get("sdk_version") or "arcsoft_3.0_android").strip()
    node_id = (body.get("node_id") or "").strip()
    image_id = (body.get("image_id") or "").strip()
    quality = body.get("quality")
    _img = body.get("image_b64") or body.get("image") or ""
    image_sha = (await asyncio.to_thread(_save_face_image, rt, _img)) if _img \
        else (body.get("image_sha256") or "").strip()
    res = await asyncio.to_thread(
        rt.store.add_member_face_feature, member_id, face_feature, sdk_version,
        node_id, image_id, quality, image_sha)
    if res.get("action") == "rejected":
        return error(res.get("reason") or "特征被拒", 400)
    return ok({"message": "人脸特征已回写", "member_id": member_id,
               "action": res.get("action"), "already_exists": res.get("already_exists"),
               "version": res.get("version")})


async def face_node_orphans(request: Request):
    """节点上报「本地有、MA 没有」的人脸（orphan）：落 pending，人工在 WebUI 定归属
    （建成员/并入某人/忽略）；⛔ 自动建、⛔ 自动丢。设备端点。"""
    deny = _require_device(request)
    if deny:
        return deny
    body = await json_body(request)
    items = body.get("items") if isinstance(body.get("items"), list) else []
    node_id = (body.get("node_id") or "").strip()
    n = await asyncio.to_thread(runtime(request).store.add_face_orphans, node_id, items)
    return ok({"ok": True, "pending": n, "count": len(items)})


async def face_node_list(request: Request):
    """列出全部节点及其在线状态（调试/状态用，需登录）。"""
    _, err = require_user(request)
    if err:
        return err
    return ok({"nodes": runtime(request).face.list_nodes()})


async def face_recognize(request: Request):
    """统一识别路由（WebUI/测试用）。

    入参 {image(base64/data URL 或 URL), room?, min_conf?} → 选权重最高在线节点转发。
    命中返回 {ok, via:"arcface", name, confidence, node}；
    无在线节点/失败 → {ok:False, via:"vlm", degraded:True}（由调用方走 VLM 降级，不报错）。
    """
    _, err = require_user(request)
    if err:
        return err
    body = await json_body(request)
    image = body.get("image") or ""
    if not image:
        return error("image 必填")
    room = (body.get("room") or "").strip() or None
    min_conf = body.get("min_conf")
    res = await asyncio.to_thread(
        runtime(request).vision.recognize_face, image, room, min_conf
    )
    if res is None:
        return ok({
            "ok": False, "via": "vlm", "degraded": True,
            "reason": "no_online_node_or_failed",
            "message": "无在线 Arcface 节点或识别失败，已降级（请走 VLM 流程）",
        })
    return ok({"ok": True, **res})


async def face_lib_get(request: Request):
    """下行人脸库：返回已注册特征的成员清单（含 face_feature）。需登录。"""
    _, err = require_user(request)
    if err:
        return err
    since = 0
    try:
        since = int(request.query_params.get("since") or 0)
    except (TypeError, ValueError):
        since = 0
    rt = runtime(request)
    res = await asyncio.to_thread(rt.store.get_face_lib, since)
    res = await asyncio.to_thread(_attach_face_images, rt, res)
    return ok(res)


async def face_lib_post(request: Request):
    """回写成员特征：{member_id | name, face_feature}。需登录。"""
    _, err = require_user(request)
    if err:
        return err
    body = await json_body(request)
    face_feature = body.get("face_feature")
    if face_feature is None:
        return error("face_feature 必填")
    rt = runtime(request)
    member_id = await asyncio.to_thread(
        _resolve_member_id, rt, body.get("member_id"), body.get("name")
    )
    if not member_id:
        return error("需提供 member_id 或可识别的 name")
    sdk_version = (body.get("sdk_version") or "arcsoft_3.0_android").strip()
    node_id = (body.get("node_id") or "").strip()
    quality = body.get("quality")
    _img = body.get("image_b64") or body.get("image") or ""
    image_sha = (await asyncio.to_thread(_save_face_image, rt, _img)) if _img \
        else (body.get("image_sha256") or "").strip()
    res = await asyncio.to_thread(
        rt.store.add_member_face_feature, member_id, face_feature, sdk_version, node_id,
        "", quality, image_sha)
    if res.get("action") == "rejected":
        return error(res.get("reason") or "特征被拒", 400)
    return ok({"message": "人脸特征已回写", "member_id": member_id,
               "action": res.get("action"), "version": res.get("version")})


ROUTES = [
    Route("/api/face/node/register", face_node_register, methods=["POST"]),
    Route("/api/face/node/heartbeat", face_node_heartbeat, methods=["POST"]),
    Route("/api/face/node/lib", face_node_lib_get, methods=["GET"]),
    Route("/api/face/node/lib", face_node_lib_post, methods=["POST"]),
    Route("/api/face/node/orphans", face_node_orphans, methods=["POST"]),
    Route("/api/face/node/list", face_node_list, methods=["GET"]),
    Route("/api/face/lib", face_lib_get, methods=["GET"]),
    Route("/api/face/lib", face_lib_post, methods=["POST"]),
    Route("/api/face/recognize", face_recognize, methods=["POST"]),
]

