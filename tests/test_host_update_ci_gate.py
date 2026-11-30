#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`scripts/host_update.sh` 的 CI 门禁接线锁：绿放、红拒、查不到拒、override 记审计。

为什么要有这一格（2026-11-30 Chief 拍板）：门禁单独测通不等于**接线**通。
本文件在临时目录里搭一个真 git 仓库（裸远端 + 工作树 + 待部署提交），把
`host_update.sh` 当黑盒跑，逐格证明：

* 四绿 ⇒ 工作树前进到目标 sha、`result.ok=true`、日志有 `CI 门禁 PASS`、容器重启；
* CI 红 ⇒ 工作树**不动**（仍是旧 sha）、`result.ok=false` 且 error 点名门禁、摘 marker；
* 查不到（无夹具 + API 不可达）⇒ 同样拒绝，⛔ 静默放过；
* override（`MA_UPDATE_FORCE=1` ＋ BY ＋ REASON）⇒ 红也放行，但
  `data/update_force_audit.jsonl` 落一行 who/why/sha/当时门禁读数；
* override 缺 BY/REASON ⇒ 仍拒绝，且不写审计。

边界：只在临时目录跑，⛔ 碰容器（`docker` 用 PATH 前置的桩）、⛔ 触网
（`CI_GATE_FIXTURE` 夹具或 `CI_GATE_API_BASE` 指向不可达本地端口）、⛔ 改真仓库。
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

# 每格都要真起 bash + 建临时 git 仓；CI runner 再慢也不该在 60s 全局超时上误杀。
pytestmark = pytest.mark.timeout(180)

ROOT = pathlib.Path(__file__).resolve().parents[1]
HOST_UPDATE = ROOT / "scripts" / "host_update.sh"
CI_GATE = ROOT / "scripts" / "ci_gate.py"

GREEN_RUNS = [
    {"name": "test (3.11)", "status": "completed", "conclusion": "success"},
    {"name": "test (3.12)", "status": "completed", "conclusion": "success"},
    {"name": "ast-gates", "status": "completed", "conclusion": "success"},
    {"name": "smoke-gates", "status": "completed", "conclusion": "success"},
]


def _find_bash():
    candidates = []
    explicit = os.environ.get("MA_TEST_BASH")
    if explicit:
        candidates.append(explicit)
    candidates.extend([
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        "/bin/bash",
        "/usr/bin/bash",
    ])
    which = shutil.which("bash")
    if which:
        candidates.append(which)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


@pytest.fixture(scope="session")
def bash_bin():
    path = _find_bash()
    if not path:
        pytest.skip("没有可用的 bash")
    probe = subprocess.run([path, "-c", "echo ok"], capture_output=True, text=True, timeout=30)
    if probe.returncode != 0:
        pytest.skip("bash 起不来：%s" % (probe.stderr or probe.stdout)[:200])
    return path


def _git(cwd, *args, check=True):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(
            "git %s 失败：%s %s" % (" ".join(args), proc.stdout, proc.stderr)
        )
    return proc


def _make_repo(tmp_path: pathlib.Path) -> dict:
    """裸远端 + seed（base/target 两枚提交）+ work（回退到 base 的克隆）。"""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(remote)],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "init", "-b", "main", str(seed)],
        check=True, capture_output=True,
    )
    _git(seed, "config", "user.email", "ma-test@invalid")
    _git(seed, "config", "user.name", "ma-test")
    (seed / "src" / "memory_agent").mkdir(parents=True)
    (seed / "src" / "memory_agent" / "__init__.py").write_text("", encoding="utf-8")
    (seed / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    _git(seed, "add", "src/memory_agent/__init__.py", "docker-compose.yml")
    _git(seed, "commit", "-m", "base")
    base = _git(seed, "rev-parse", "HEAD").stdout.strip()

    # 待部署提交：带上门禁脚本（真文件），模拟 origin/main 上的下一枚提交
    scripts = seed / "scripts"
    scripts.mkdir()
    shutil.copyfile(CI_GATE, scripts / "ci_gate.py")
    shutil.copyfile(HOST_UPDATE, scripts / "host_update.sh")
    _git(seed, "add", "scripts/ci_gate.py", "scripts/host_update.sh")
    _git(seed, "commit", "-m", "target: ci gate")
    target = _git(seed, "rev-parse", "HEAD").stdout.strip()
    _git(seed, "push", str(remote), "main")

    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(remote), str(work)], check=True, capture_output=True)
    _git(work, "reset", "--hard", base)
    return {"remote": remote, "work": work, "base": base, "target": target}


def _run_host(tmp_path, bash_bin, *, fixture=None, extra_env=None):
    """搭仓库、写 marker、造 docker 桩，跑真 `host_update.sh`。"""
    paths = _make_repo(tmp_path)
    work = paths["work"]
    data = work / "data"
    data.mkdir()
    (data / ".update_request.json").write_text(
        json.dumps({"ref": "main", "requested_by": "ma-selftest"}), encoding="utf-8"
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_stub = bin_dir / "docker"
    docker_stub.write_text(
        "#!/bin/sh\necho \"[stub] docker $*\" >> \"$STUB_LOG\"\n", encoding="utf-8"
    )
    os.chmod(docker_stub, 0o755)
    stub_log = tmp_path / "docker.log"

    env = os.environ.copy()
    for key in ("MA_UPDATE_FORCE", "MA_UPDATE_FORCE_BY", "MA_UPDATE_FORCE_REASON",
                "CI_GATE_FIXTURE", "CI_GATE_API_BASE"):
        env.pop(key, None)
    env.update({
        "MA_REPO_DIR": work.as_posix(),
        "MA_PYTHON": pathlib.Path(sys.executable).as_posix(),
        "MA_CI_GATE_REPO": "lidicn/memory-agent",
        "STUB_LOG": stub_log.as_posix(),
        "PATH": bin_dir.as_posix() + ":" + env.get("PATH", ""),
    })
    if fixture is not None:
        fixture_path = tmp_path / "fixture.json"
        fixture_path.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
        env["CI_GATE_FIXTURE"] = fixture_path.as_posix()
    if extra_env:
        env.update(extra_env)

    proc = subprocess.run(
        [bash_bin, HOST_UPDATE.as_posix()],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=45,
    )
    result_path = data / ".update_result.json"
    result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else None
    return {
        "proc": proc,
        "work": work,
        "data": data,
        "result": result,
        "head": _git(work, "rev-parse", "HEAD").stdout.strip(),
        "log": (data / "update.log").read_text(encoding="utf-8", errors="replace")
        if (data / "update.log").is_file() else "",
        "stub_log": stub_log.read_text(encoding="utf-8", errors="replace")
        if stub_log.is_file() else "",
        "paths": paths,
    }


# ─────────────────────────── 绿放 ───────────────────────────

def test_green_ci_allows_and_advances(tmp_path, bash_bin):
    out = _run_host(tmp_path, bash_bin, fixture={"check_runs": GREEN_RUNS})
    assert out["head"] == out["paths"]["target"], "四绿没前进到目标 sha"
    assert out["result"] and out["result"]["ok"] is True, out["result"]
    assert "CI 门禁 PASS：4/4 绿" in out["log"]
    assert "restart memory-agent" in out["stub_log"], "放行后没走到容器重启"
    assert not (out["data"] / ".update_request.json").exists(), "marker 没摘"


# ─────────────────────────── 红拒 ───────────────────────────

def test_red_ci_blocks_and_keeps_tree(tmp_path, bash_bin):
    runs = [dict(run) for run in GREEN_RUNS]
    runs[1]["conclusion"] = "failure"  # test (3.12) 红
    out = _run_host(tmp_path, bash_bin, fixture={"check_runs": runs})
    assert out["head"] == out["paths"]["base"], "CI 红却动了工作树"
    assert out["result"] and out["result"]["ok"] is False, out["result"]
    assert "CI 门禁未放行" in out["result"]["error"]
    assert "test (3.12)=failure" in out["result"]["error"]
    assert "CI 门禁未放行" in out["log"]
    assert out["stub_log"] == "", "CI 红却重启了容器"
    assert not (out["data"] / ".update_request.json").exists(), "失败必须摘 marker"


# ─────────────────────────── 查不到拒 ───────────────────────────

def test_unverified_ci_blocks(tmp_path, bash_bin):
    runs = [dict(run) for run in GREEN_RUNS if run["name"] != "smoke-gates"]
    out = _run_host(tmp_path, bash_bin, fixture={"check_runs": runs})
    assert out["head"] == out["paths"]["base"], "缺 check 却动了工作树"
    assert out["result"] and out["result"]["ok"] is False, out["result"]
    assert "deny_unverified" in out["result"]["error"]
    assert "smoke-gates" in out["result"]["error"]
    assert out["stub_log"] == ""


def test_query_failure_blocks(tmp_path, bash_bin):
    # 无夹具 + API 指向不可达地址 ⇒ 查询失败 ⇒ 拒绝（fail-closed）
    out = _run_host(
        tmp_path, bash_bin, fixture=None,
        extra_env={"CI_GATE_API_BASE": "http://127.0.0.1:1"},
    )
    assert out["head"] == out["paths"]["base"], "查询失败却动了工作树"
    assert out["result"] and out["result"]["ok"] is False, out["result"]
    assert "deny_unverified" in out["result"]["error"]
    assert "查询失败" in out["result"]["error"]
    assert out["stub_log"] == ""


# ─────────────────────────── override：放行但记审计 ───────────────────────────

def test_override_allows_and_writes_audit(tmp_path, bash_bin):
    runs = [dict(run) for run in GREEN_RUNS]
    runs[0]["conclusion"] = "failure"
    out = _run_host(
        tmp_path, bash_bin, fixture={"check_runs": runs},
        extra_env={
            "MA_UPDATE_FORCE": "1",
            "MA_UPDATE_FORCE_BY": "lidicn",
            "MA_UPDATE_FORCE_REASON": "紧急热修，CI 基建故障（selftest 注入）",
        },
    )
    assert out["head"] == out["paths"]["target"], "override 没放行"
    assert out["result"] and out["result"]["ok"] is True, out["result"]
    audit_path = out["data"] / "update_force_audit.jsonl"
    assert audit_path.is_file(), "override 放行却没写审计"
    rows = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["event"] == "ci_gate_override"
    assert row["by"] == "lidicn"
    assert "紧急热修" in row["why"]
    assert row["sha"] == out["paths"]["target"]
    assert row["gate_verdict"] == "deny_red"
    assert "test (3.11)=failure" in row["gate_reason"]


def test_override_without_reason_still_blocks(tmp_path, bash_bin):
    runs = [dict(run) for run in GREEN_RUNS]
    runs[0]["conclusion"] = "failure"
    out = _run_host(
        tmp_path, bash_bin, fixture={"check_runs": runs},
        extra_env={
            "MA_UPDATE_FORCE": "1",
            "MA_UPDATE_FORCE_BY": "lidicn",
            # 缺 MA_UPDATE_FORCE_REASON
        },
    )
    assert out["head"] == out["paths"]["base"], "override 缺 reason 却放行"
    assert out["result"] and out["result"]["ok"] is False, out["result"]
    assert not (out["data"] / "update_force_audit.jsonl").exists(), "未放行却写了 override 审计"
