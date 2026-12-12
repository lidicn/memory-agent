"""T2 电视端融合识别订阅：解析 / 去重 / 归一化入库的单元测试。

不连 broker：直接喂 _on_message 假消息，用假 store 捕获 insert_perception_event。
"""
from memory_agent.tv_fusion import TvFusionSubscriber, FACE_TOPIC, FUSED_TOPIC


class _Cfg:
    tv_fusion_enabled = True
    tv_fusion_room = "客厅"
    tv_fusion_dedup_s = 10.0


class _Store:
    def __init__(self):
        self.rows = []

    def insert_perception_event(self, d):
        self.rows.append(d)
        return len(self.rows)


class _Msg:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload


def test_fused_ingest_and_dedup():
    s = _Store()
    sub = TvFusionSubscriber(_Cfg(), s)
    body = (b'{"name":"lidicn","similarity":0.86,"age":-1,"gender":-1,'
            b'"fromTv":true,"fromPano":true,"ts":1765512345678}')
    sub._on_message(None, None, _Msg(FUSED_TOPIC, body))
    assert len(s.rows) == 1
    r = s.rows[0]
    assert r["source"] == "tv"
    assert r["room"] == "客厅"
    assert r["kind"] == "face_known"
    assert r["payload"]["person"] == "lidicn"
    assert r["payload"]["fromTv"] is True
    assert r["payload"]["fromPano"] is True
    # 同人同房，窗口内从另一话题再来一条 → 去重，不入第二条
    sub._on_message(None, None, _Msg(FACE_TOPIC, b'{"name":"lidicn","similarity":0.9}'))
    assert len(s.rows) == 1


def test_pano_only_source_and_score_scale():
    s = _Store()
    sub = TvFusionSubscriber(_Cfg(), s)
    body = (b'{"name":"Emily","similarity":95,"fromTv":false,'
            b'"fromPano":true,"ts":1765512345999}')
    sub._on_message(None, None, _Msg(FUSED_TOPIC, body))
    assert len(s.rows) == 1
    r = s.rows[0]
    assert r["source"] == "mijia:客厅"
    assert abs(r["confidence"] - 0.95) < 1e-6  # 0~100 归一到 0~1


def test_bad_payload_ignored():
    s = _Store()
    sub = TvFusionSubscriber(_Cfg(), s)
    sub._on_message(None, None, _Msg(FUSED_TOPIC, b"not-json"))
    sub._on_message(None, None, _Msg(FUSED_TOPIC, b'{"similarity":0.5}'))  # 无 name
    sub._on_message(None, None, _Msg("other/topic", b'{"name":"x"}'))
    assert s.rows == []
