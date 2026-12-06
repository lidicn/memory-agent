"""家庭成员（生活习惯档案）路由

成员 CRUD、关联房间/设备、生活习惯标签写回。
所有写操作需登录（``require_user``）；读操作对 WebUI 开放。
"""

from __future__ import annotations

import asyncio

from starlette.requests import Request
from starlette.routing import Route

from .deps import _num, current_user, error, json_body, ok, require_admin, require_user, runtime

# PATCH 允许局部更新的字段。
# profile_json 是豆包管家的成员档案（作息/兴趣/课程），schema 归管家所有，
# 本服务只做合法 JSON 校验与透明存取，不解释内容（见交接单「需求 1」）。
# 人脸特征 face_feature 走节点上行通道（/api/face/node/*），不在 PATCH 开放。
PATCHABLE_FIELDS = {
    "name", "note", "profile_json",
    "avatar_emoji", "avatar_bg", "avatar_url",
}


def _strip_biometrics(request: Request, members: list[dict]) -> list[dict]:
    """管家（外部服务）视角下剔除 ArcSoft 人脸特征。

    特征 blob 只该在节点同步通道（/api/face/node/lib）里流动，
    不给每 30s 轮询一次的管家，既省流量也少一份生物特征外泄面。
    对 WebUI 与既有调用方完全无感。
    """
    if not (current_user(request) or {}).get("butler"):
        return members
    for m in members:
        m.pop("face_feature", None)
    return members


async def member_list(request: Request):
    """成员列表（含 rooms / devices / tags 聚合，附件 profile / profile_json）。"""
    members = await asyncio.to_thread(runtime(request).store.list_members)
    return ok({"members": _strip_biometrics(request, members), "total": len(members)})


async def member_create(request: Request):
    _, err = require_user(request)
    if err:
        return err
    body = await json_body(request)
    name = (body.get("name") or "").strip()
    if not name:
        return error("缺少成员姓名 name")
    member = await asyncio.to_thread(
        runtime(request).store.create_member,
        name=name,
        avatar_emoji=body.get("avatar_emoji", "") or "",
        avatar_bg=body.get("avatar_bg", "") or "#0EA5E9",
        avatar_url=body.get("avatar_url", "") or "",
        note=body.get("note", "") or "",
        appearance_json=body.get("appearance_json"),
    )
    return ok({"message": f"成员已创建: {member['name']}", "member": member})


async def member_detail(request: Request):
    member_id = request.path_params.get("member_id", "")
    member = await asyncio.to_thread(runtime(request).store.get_member, member_id)
    if not member:
        return error("成员不存在", 404)
    return ok({"member": _strip_biometrics(request, [member])[0]})


async def member_update(request: Request):
    _, err = require_admin(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    body = await json_body(request)
    try:
        member = await asyncio.to_thread(
            runtime(request).store.update_member, member_id, **body
        )
    except ValueError as exc:
        return error(str(exc))
    if not member:
        return error("成员不存在", 404)
    return ok({"message": "成员已更新",
               "member": _strip_biometrics(request, [member])[0]})


async def member_patch(request: Request):
    """局部更新成员（豆包管家写回 profile_json 用）。

    与 PUT 的区别：只更新 body 里出现的字段，未出现的保持原值，
    避免管家只带着 profile_json 来就把 note / 头像覆盖掉。
    返回完整成员对象（含解析后的 ``profile`` 视图与原始 ``profile_json``）。
    """
    _, err = require_user(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    body = await json_body(request)
    fields = {k: v for k, v in body.items() if k in PATCHABLE_FIELDS}
    if not fields:
        return error(
            "没有可更新的字段",
            extra={"patchable": sorted(PATCHABLE_FIELDS)},
        )
    store = runtime(request).store
    try:
        member = await asyncio.to_thread(store.update_member, member_id, **fields)
    except ValueError as exc:
        return error(str(exc))
    if not member:
        return error("成员不存在", 404)
    return ok({"message": "成员已更新",
               "member": _strip_biometrics(request, [member])[0]})


async def member_delete(request: Request):
    _, err = require_admin(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    await asyncio.to_thread(runtime(request).store.delete_member, member_id)
    return ok({"message": "成员已删除"})


async def member_merge(request: Request):
    """把当前 URL 指定的成员合并到 body.target_id 成员，然后删除当前成员。"""
    _, err = require_user(request)
    if err:
        return err
    source_id = request.path_params.get("member_id", "")
    body = await json_body(request)
    target_id = (body.get("target_id") or "").strip()
    if not target_id:
        return error("缺少目标成员 target_id")
    try:
        member = await asyncio.to_thread(
            runtime(request).store.merge_members, source_id, target_id
        )
    except ValueError as exc:
        return error(str(exc))
    if not member:
        return error("合并失败", 500)
    return ok({"message": "成员已合并", "member": _strip_biometrics(request, [member])[0]})


async def member_rooms(request: Request):
    _, err = require_user(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    body = await json_body(request)
    rooms = body.get("rooms")
    if not isinstance(rooms, list):
        return error("rooms 必须是数组")
    await asyncio.to_thread(runtime(request).store.set_member_rooms, member_id, rooms)
    return ok({"message": "关联房间已更新"})


async def member_devices(request: Request):
    _, err = require_user(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    body = await json_body(request)
    entity_ids = body.get("entity_ids")
    if not isinstance(entity_ids, list):
        return error("entity_ids 必须是数组")
    await asyncio.to_thread(runtime(request).store.set_member_devices, member_id, entity_ids)
    return ok({"message": "专属设备已更新"})


async def member_tag_add(request: Request):
    _, err = require_user(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    body = await json_body(request)
    tag = (body.get("tag") or "").strip()
    if not tag:
        return error("缺少标签 tag")
    # MA-24 同批自撞：原写法 `float(body.get("confidence", 0.0) or 0.0)` 裸在 handler 里，
    # `confidence=abc` 抛 ValueError → Starlette 500，而 confidence 的契约域是 [0, 1]。
    confidence, conf_err = _num(body.get("confidence"), name="confidence",
                                 cast=float, default=0.0, lo=0.0, hi=1.0)
    if conf_err:
        return error(conf_err)
    member = await asyncio.to_thread(
        runtime(request).store.add_member_tag,
        member_id=member_id,
        tag=tag,
        category=body.get("category", "other") or "other",
        emoji=body.get("emoji", "") or "",
        confidence=confidence,
        evidence=body.get("evidence") if isinstance(body.get("evidence"), list) else None,
        source=body.get("source", "agent") or "agent",
    )
    return ok({"message": f"标签已写回: {tag}", "tag": member})


async def member_tag_delete(request: Request):
    _, err = require_user(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    tag = request.path_params.get("tag", "")
    await asyncio.to_thread(runtime(request).store.delete_member_tag, member_id, tag)
    return ok({"message": "标签已删除"})


async def member_appearance(request: Request):
    """保存成员外观档案（多模态命名识别用）。

    入参 ``appearance`` 为结构化对象，字段见交接卡 §2.1。校验：至少填
    ``gender`` 或一项可区分特征（approx_age/body_type/hair/clothing 子项/height/
    typical_location），否则拒绝，避免写入空档案。
    """
    _, err = require_user(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    body = await json_body(request)
    appearance = body.get("appearance")
    if not isinstance(appearance, dict):
        appearance = body.get("appearance_json")
    if not isinstance(appearance, dict):
        return error("appearance 必须是对象")
    gender = (appearance.get("gender") or "").strip()
    clothing = appearance.get("clothing") if isinstance(appearance.get("clothing"), dict) else {}
    distinguishing = any(
        appearance.get(k) for k in ("approx_age", "body_type", "hair", "height", "typical_location")
    ) or any(clothing.get(k) for k in ("top_color", "top_style", "bottom_color", "bottom_style", "distinctive"))
    if not gender and not distinguishing:
        return error("外观档案至少需要填写「性别」或一项可区分特征")
    store = runtime(request).store

    def _save():
        # 归一化与写库是同一次落盘动作，合成一个 worker 调用，别让"归一化"单独占一次线程跳转
        return store.update_member(member_id, appearance_json=store._normalize_appearance(appearance))

    member = await asyncio.to_thread(_save)
    if not member:
        return error("成员不存在", 404)
    return ok({"message": "外观档案已保存", "member": member})


async def member_insight_feedback(request: Request):
    """v0.8-3 该成员相关洞察记忆 + 👍/👎 汇总（洞察反馈反哺成员档案视图）。"""
    _, err = require_user(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    store = runtime(request).store

    def _fetch():
        # 两步取数在同一次线程跳转里做完：第二步要用第一步读出的成员名
        member = store.get_member(member_id)
        if not member:
            return None
        return store.member_insight_feedback(member_id, member.get("name", ""))

    data = await asyncio.to_thread(_fetch)
    if data is None:
        return error("成员不存在", 404)
    return ok(data)


async def member_face_orphans(request: Request):
    """列出待归属的 orphan 人脸（节点本地有、MA 无归属；WebUI 人工归属）。"""
    _, err = require_user(request)
    if err:
        return err
    items = await asyncio.to_thread(runtime(request).store.get_face_orphans)
    return ok({"orphans": items, "total": len(items)})


async def member_face_orphan_resolve(request: Request):
    """人工归属一条 orphan：action = new（新建成员）/ merge（并入已有成员）/ ignore（忽略）。"""
    _, err = require_admin(request)
    if err:
        return err
    body = await json_body(request)
    res = await asyncio.to_thread(
        runtime(request).store.resolve_face_orphan,
        body.get("node_id", ""), body.get("name", ""), body.get("action", ""),
        body.get("member_id", ""), body.get("new_member_name", ""),
    )
    if not res.get("ok"):
        return error(res.get("error", "归属失败"))
    return ok({"message": "已归属", **res})


async def member_face_features(request: Request):
    """人脸数据库管理视图：按成员列模板元数据（不含特征本体，只给长度/来源/时间）。"""
    _, err = require_user(request)
    if err:
        return err
    data = await asyncio.to_thread(runtime(request).store.get_face_features_ui)
    return ok(data)


async def member_face_feature_delete(request: Request):
    """删除某成员的一条人脸模板。"""
    _, err = require_admin(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    feature_id = request.path_params.get("feature_id", "")
    res = await asyncio.to_thread(
        runtime(request).store.delete_member_face_feature, member_id, feature_id)
    if not res.get("ok"):
        return error(res.get("error", "删除失败"))
    return ok({"message": "人脸模板已删除", **res})


async def member_face_features_clear(request: Request):
    """清空某成员全部人脸模板。"""
    _, err = require_admin(request)
    if err:
        return err
    member_id = request.path_params.get("member_id", "")
    res = await asyncio.to_thread(
        runtime(request).store.clear_member_face_features, member_id)
    if not res.get("ok"):
        return error(res.get("error", "清空失败"))
    return ok({"message": "该成员人脸模板已清空", **res})


ROUTES = [
    # orphan / 人脸库静态路径必须排在 /api/members/{member_id} 之前，否则会被动态段吞掉
    Route("/api/members/face-orphans", member_face_orphans, methods=["GET"]),
    Route("/api/members/face-orphans/resolve", member_face_orphan_resolve, methods=["POST"]),
    Route("/api/members/face-features", member_face_features, methods=["GET"]),
    Route("/api/members/{member_id}/face-features", member_face_features_clear, methods=["DELETE"]),
    Route("/api/members/{member_id}/face-features/{feature_id}", member_face_feature_delete, methods=["DELETE"]),
    Route("/api/members", member_list, methods=["GET"]),
    Route("/api/members", member_create, methods=["POST"]),
    Route("/api/members/{member_id}", member_detail, methods=["GET"]),
    Route("/api/members/{member_id}", member_update, methods=["PUT"]),
    Route("/api/members/{member_id}", member_patch, methods=["PATCH"]),
    Route("/api/members/{member_id}", member_delete, methods=["DELETE"]),
    Route("/api/members/{member_id}/merge", member_merge, methods=["POST"]),
    Route("/api/members/{member_id}/rooms", member_rooms, methods=["PUT"]),
    Route("/api/members/{member_id}/devices", member_devices, methods=["PUT"]),
    Route("/api/members/{member_id}/tags", member_tag_add, methods=["POST"]),
    Route("/api/members/{member_id}/tags/{tag}", member_tag_delete, methods=["DELETE"]),
    Route("/api/members/{member_id}/appearance", member_appearance, methods=["PUT"]),
    Route("/api/members/{member_id}/insight-feedback", member_insight_feedback, methods=["GET"]),
]
