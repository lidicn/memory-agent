"""联动读门面的「取数形状」锁。

2026-11-28 AF 联调暴露的两处静默假读数，根子都在**调用点把参数按位置塞错了**：

`Store.list_behavior_states(self, member, room, since, limit)` —— 首位是 ``member``，
次位是 ``room``。写成 ``to_thread(fn, since_iso, 200)`` 时，时间窗被当成成员名、200 被
当成房间名 ⇒ SQL ``WHERE member=<iso> AND room=200`` **恒 0 行**，而工具仍回
``ok:true``（behavior_state 恒 ``unknown``、``observed_days`` 恒 0）。这正是
「恒空但 ok:true」那一族假绿，⛔ 用文本面 grep 抓，判据取**调用点 AST**。

本文件锁两件事：
1. AST：任何 ``to_thread(…list_behavior_states, …)`` 要么全关键字（since=／limit=），
   要么按签名顺序给满 4 个位置参数；⛔ 半位置半省略。
2. 语义：用真 SQLite（临时库）跑正控／反控同批，把「位置传 ⇒ 0 行 / 关键字传 ⇒ N 行」
   钉成可复跑的事实，而不是注释里的一句话。
"""

import ast
import os
import sys

import pytest

_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
if _SRC not in sys.path:
    sys.path.insert(0, os.path.abspath(_SRC))

_SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "memory_agent"))


def _py_files(root):
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if name.endswith(".py"):
                yield os.path.join(dirpath, name)


def _call_name(node):
    fn = node.func
    return getattr(fn, "attr", None) or getattr(fn, "id", None)


def test_to_thread_list_behavior_states_never_half_positional():
    """AST 锁：⛔ ``to_thread(list_behavior_states, 时间窗, 200)``。"""
    offenders = []
    seen = 0
    for path in _py_files(_SRC_DIR):
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node) != "to_thread":
                continue
            if not node.args or _call_name_safe(node.args[0]) != "list_behavior_states":
                continue
            seen += 1
            kwargs = {k.arg for k in node.keywords if k.arg}
            rel = os.path.relpath(path, _SRC_DIR)
            if len(node.args) == 1:
                # 全关键字（`since=`／`limit=`／`lock_timeout=` 都算）：没有位置参数可错位
                assert kwargs <= {"member", "room", "since", "limit", "lock_timeout"}, (
                    f"{rel}:{node.lineno} 未知关键字 {kwargs}")
            elif len(node.args) != 5:  # 1 个函数 + 4 个签名参数＝按签名顺序给满，允许
                offenders.append(
                    f"{rel}:{node.lineno} 危险形状：{len(node.args) - 1} 个位置参数"
                    "（首位是 member、次位是 room，会静默恒空）")
    assert seen >= 2, f"没扫到 list_behavior_states 的 to_thread 调用点（seen={seen}）"
    assert not offenders, "位置参数错位：" + "；".join(offenders)


def _call_name_safe(node):
    return getattr(node, "attr", None) or getattr(node, "id", None)


def test_store_list_behavior_states_signature_order_is_documented_trap():
    """签名顺序本身也是判据：一旦有人把 since 挪到首位，上面的 AST 锁会失效。"""
    from memory_agent.store import Store

    params = list(Store.list_behavior_states.__code__.co_varnames[
        :Store.list_behavior_states.__code__.co_argcount])
    assert params == ["self", "member", "room", "since", "limit", "lock_timeout"], params


@pytest.fixture()
def store_with_states(tmp_path):
    from memory_agent.store import Store

    st = Store(str(tmp_path / "bind.db"))
    st.init_schema()
    conn = st.connect()
    base = {"member": "lidicn", "room": "客厅", "activity": "在看电视",
            "confidence": 0.9, "source": "ha", "evidence_json": "[]"}
    for i, ts in enumerate(["2026-11-28T20:00:00", "2026-11-28T21:00:00",
                            "2026-11-28T22:00:00"], start=1):
        conn.execute(
            "INSERT INTO behavior_states"
            " (state_id,member,room,activity,confidence,ts,source,evidence_json,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (f"s{i}", base["member"], base["room"], base["activity"],
             base["confidence"], ts, base["source"], base["evidence_json"], ts),
        )
    conn.commit()
    yield st
    st.close()


def test_positional_call_silently_returns_empty_while_keyword_returns_rows(store_with_states):
    """正控／反控同批：同一份数据，位置传 0 行、关键字传 3 行。"""
    st = store_with_states
    since = "2000-01-01T00:00:00"
    assert len(st.list_behavior_states(since, 200)) == 0, "位置传（member=since, room=200）必须 0 行"
    assert len(st.list_behavior_states(since=since, limit=200)) == 3, "关键字传必须真取到 3 行"
    assert len(st.list_behavior_states("lidicn", "客厅")) == 3, "真位置语义（member, room）仍可用"
    assert len(st.list_behavior_states(room=200)) == 0, "room=200 是错误形状的旁证"