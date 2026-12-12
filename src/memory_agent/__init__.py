"""Memory Agent - 家庭行为记忆中枢"""

# 计划号：路线图/交接单对外的版本口径（vMA-x.y.z 里的 x.y.z）。
# DCD 裁定 20261002 Q7：`adm/*/caps.version` 报计划号而非包版本——DB/AF 读 caps 时
# 把包版本当成版本会以为 MA 停在 1.0，而各仓沟通用的是计划号。
# 每次按计划增量交付时与路线图同步上调这一处，caps/自检页同时跟随。
# 版本策略（2026-12-02 出资人授权 MA 自定，要求版本号对应开发/功能进度）：
#   1.3.0 = 大版本起点「洞察可信 + faceid 应用」；此后每完成一批功能即上调：
#   1.3.1 = 人脸库真源 P0 批收口（多模板子表/上行幂等/注册心跳带版本/节点自愈/去重/docker200 raw JPEG/orphan/?since= 增量+tombstone）；
#   1.3.2 = orphan 人工归属 WebUI（members 页待归属人脸卡片 + 归属弹窗：新建/并入/忽略）；
#   1.3.3 = 人脸数据库管理（members 页「人脸库」：按成员看模板元数据/删单条/清空，bump 版本让节点增量同步）；
#   1.3.4 = faceid 在场采集（MA 自己 ArcFace 周期识别三路摄像头→behavior_events）+ 在场时间线查询 + 成员页出现记录；
#   1.3.5 = 多模板与分数口径对齐（lib 去重+templates_count+image_id、raw_score/candidate 保留、心跳下发 match_threshold、phone 降为兜底）；
#   1.3.6 = 启动期设备端点 503 就绪门 + 只读线程栈调试端点（/api/debug/thread_stacks，定位后台 CPU 占用，免装 py-spy）；
#   1.3.7 = now_playing 重入采集（`*_now_playing` 的 unknown/unavailable 也更新 prev，使未知→游戏名/游戏名→游戏名都落事件）；
#   1.3.8 = AF 缺口 #W18：游戏问句路由到模板（xbox_game_time / game_title_daily）、新增 distinct_states 指标与 game_title_daily 模板、get_device_usage 显式 include_telemetry opt-in；
#   1.3.9 = 人脸库升级「图+特征+quality」三件套 P1：member_face_features 补 quality/image_sha256、上行收 quality+裁剪图落盘、下行带 quality+图（按定论 MA=唯一真源）；
#   1.3.x 继续修洞察/faceid 查询与洞察层，1.4.0 = Arcface 接摄像头 + 节点自动路由（全屋覆盖）。
PLAN_VERSION = "1.3.9"


def _resolve_version() -> str:
    import json
    import os

    data_dir = os.getenv("MA_DATA_DIR", "/data")
    preview = os.path.join(data_dir, ".update_available.json")
    try:
        if os.path.isfile(preview):
            with open(preview, encoding="utf-8") as f:
                d = json.load(f)
            commit = (d.get("local_commit") or "")[:7]
            if commit:
                return f"{PLAN_VERSION}+{commit}"
    except Exception as exc:
        # 导入期读数：坏 preview 不许把 `import memory_agent` 炸掉（审计 20261012 · D1 同族），
        # 但也不许静默——"版本退回计划号"这件事得能在日志里看见，否则线上读到 vMA+ 缺失只能靠猜。
        import logging

        logging.getLogger("memory_agent").warning(
            "[version] 读取 %s 失败，版本退回 PLAN_VERSION=%s：%r", preview, PLAN_VERSION, exc)
    return PLAN_VERSION


__version__ = _resolve_version()
del _resolve_version
