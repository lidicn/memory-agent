#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`scripts/ci_gate.py` 的判据锁：CI 门禁必须绿放、红拒、查不到拒（fail-closed）。

为什么要有这一格（2026-11-30 Chief 拍板）：宿主 `host_update.sh` 是 WebUI
「更新并重启」的唯一执行体，它 `reset --hard origin/main` 之后直接重启。门禁
一旦判错（把红读成绿、把查不到读成绿），未验证的提交就上了生产。本文件用
本地夹具驱动**真脚本**（不碰网络、不碰容器、不碰 GitHub 配额），逐格钉住：

* 四绿 ⇒ 退出码 0、verdict=allow；
* 任一必需 check 红 ⇒ 退出码 2、verdict=deny_red 并点名；
* 缺 check / 未完成 ⇒ 退出码 3、verdict=deny_unverified；
* 查询失败（网络不通/HTTP 404/限流）⇒ 退出码 3，⛔ 静默放过；
* 额外 check 红 ⇒ 退出码 2（宁可卡住）；
* allow 结果走缓存（同 sha 第二次不再查、也不消耗匿名配额），红不缓存；
* `--list` 能列出真实 check 名，供 workflow 改名后核对。

夹具格式见 `ci_gate.py::_read_fixture`：普通 JSON = 200 响应；
`{"__http_status__": 403, "__body__": {...}, "__headers__": {...}}` = 错误响应。
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
GATE_PATH = ROOT / "scripts" / "ci_gate.py"
SHA = "0123456789abcdef0123456789abcdef01234567"

GREEN_RUNS = [
    {"name": "test (3.11)", "status": "completed", "conclusion": "success"},
    {"name": "test (3.12)", "status": "completed", "conclusion": "success"},
    {"name": "ast-gates", "status": "completed", "conclusion": "success"},
    {"name": "smoke-gates", "status": "completed", "conclusion": "success"},
]


@pytest.fixture(scope="module")
def gate_module():
    spec = importlib.util.spec_from_file_location("ci_gate_under_test", GATE_PATH)
    assert spec and spec.loader, "取不到 scripts/ci_gate.py"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_fixture(tmp_path: pathlib.Path, payload: dict) -> pathlib.Path:
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _run_cli(tmp_path: pathlib.Path, args, env_extra):
    env = os.environ.copy()
    for key in ("CI_GATE_FIXTURE", "CI_GATE_API_BASE", "CI_GATE_REQUIRED",
                "GITHUB_TOKEN", "GH_TOKEN"):
        env.pop(key, None)
    env.update(env_extra)
    env["CI_GATE_CACHE"] = str(tmp_path / "cache.json")
    return subprocess.run(
        [sys.executable, str(GATE_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _runs_with(replacements):
    runs = [dict(item) for item in GREEN_RUNS]
    for name, patch in replacements.items():
        found = False
        for run in runs:
            if run["name"] == name:
                run.update(patch)
                found = True
        assert found, "测试自身错误：GREEN_RUNS 里没有 %s" % name
    return runs


# ─────────────────────────── 纯函数：repo/必需项 ───────────────────────────

def test_parse_repo_slug_accepts_the_three_github_forms(gate_module):
    cases = {
        "git@github.com:lidicn/memory-agent.git": "lidicn/memory-agent",
        "https://github.com/lidicn/memory-agent.git": "lidicn/memory-agent",
        "ssh://git@github.com/lidicn/memory-agent.git": "lidicn/memory-agent",
        "https://github.com/lidicn/memory-agent": "lidicn/memory-agent",
    }
    for url, expected in cases.items():
        assert gate_module.parse_repo_slug(url) == expected, url


def test_parse_repo_slug_rejects_non_github(gate_module):
    for url in ("", "/vol1/git/memory-agent.git", "https://gitlab.com/a/b.git", "nas-bare"):
        assert gate_module.parse_repo_slug(url) == "", url


def test_parse_required_defaults_to_the_four_checks(gate_module):
    assert gate_module.parse_required("") == ["test (3.11)", "test (3.12)", "ast-gates", "smoke-gates"]
    assert gate_module.parse_required("a, b ,,c") == ["a", "b", "c"]


# ─────────────────────────── 判定：绿/红/缺/未完成 ───────────────────────────

def test_evaluate_allows_four_green(gate_module):
    result = gate_module.evaluate(GREEN_RUNS, gate_module.DEFAULT_REQUIRED)
    assert result["verdict"] == "allow"
    assert result["reason"] == ""
    assert [c["name"] for c in result["checks"]][:4] == list(gate_module.DEFAULT_REQUIRED)


def test_evaluate_denies_red_and_names_the_check(gate_module):
    runs = _runs_with({"test (3.12)": {"conclusion": "failure"}})
    result = gate_module.evaluate(runs, gate_module.DEFAULT_REQUIRED)
    assert result["verdict"] == "deny_red"
    assert "test (3.12)=failure" in result["reason"]


def test_evaluate_missing_required_check_is_unverified(gate_module):
    runs = [r for r in GREEN_RUNS if r["name"] != "smoke-gates"]
    result = gate_module.evaluate(runs, gate_module.DEFAULT_REQUIRED)
    assert result["verdict"] == "deny_unverified"
    assert "smoke-gates" in result["reason"]
    assert result["missing"] == ["smoke-gates"]


def test_evaluate_pending_required_check_is_unverified(gate_module):
    runs = _runs_with({"ast-gates": {"status": "in_progress", "conclusion": None}})
    result = gate_module.evaluate(runs, gate_module.DEFAULT_REQUIRED)
    assert result["verdict"] == "deny_unverified"
    assert "ast-gates" in result["reason"]


def test_evaluate_extra_red_check_blocks(gate_module):
    runs = list(GREEN_RUNS) + [
        {"name": "codeql", "status": "completed", "conclusion": "failure"}
    ]
    result = gate_module.evaluate(runs, gate_module.DEFAULT_REQUIRED)
    assert result["verdict"] == "deny_red"
    assert "codeql" in result["reason"]


def test_evaluate_extra_green_or_neutral_check_is_ignored(gate_module):
    runs = list(GREEN_RUNS) + [
        {"name": "dependabot", "status": "completed", "conclusion": "neutral"},
        {"name": "labeler", "status": "completed", "conclusion": "skipped"},
    ]
    result = gate_module.evaluate(runs, gate_module.DEFAULT_REQUIRED)
    assert result["verdict"] == "allow"


# ─────────────────────────── CLI：退出码与 fail-closed ───────────────────────────

def test_cli_green_returns_0_and_json_contract(tmp_path):
    fixture = _write_fixture(tmp_path, {"total_count": 4, "check_runs": GREEN_RUNS})
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "lidicn/memory-agent", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["verdict"] == "allow"
    assert data["source"] == "api"
    assert data["sha"] == SHA
    assert data["repo"] == "lidicn/memory-agent"
    assert data["repo_source"] == "arg"
    assert len([c for c in data["checks"] if c.get("required", True)]) == 4


def test_cli_red_returns_2(tmp_path):
    fixture = _write_fixture(
        tmp_path,
        {"check_runs": _runs_with({"ast-gates": {"conclusion": "failure"}})},
    )
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert proc.returncode == 2, proc.stderr
    data = json.loads(proc.stdout)
    assert data["verdict"] == "deny_red"
    assert "ast-gates" in data["reason"]


def test_cli_missing_check_returns_3(tmp_path):
    fixture = _write_fixture(
        tmp_path,
        {"check_runs": [r for r in GREEN_RUNS if r["name"] != "test (3.11)"]},
    )
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert proc.returncode == 3, proc.stderr
    data = json.loads(proc.stdout)
    assert data["verdict"] == "deny_unverified"
    assert "test (3.11)" in data["reason"]


def test_cli_network_failure_returns_3(tmp_path):
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json", "--timeout", "2"],
        {"CI_GATE_API_BASE": "http://127.0.0.1:1"},
    )
    assert proc.returncode == 3, proc.stderr
    data = json.loads(proc.stdout)
    assert data["verdict"] == "deny_unverified"
    assert "查询失败" in data["reason"]


def test_cli_rate_limit_returns_3(tmp_path):
    fixture = _write_fixture(
        tmp_path,
        {
            "__http_status__": 403,
            "__body__": {"message": "API rate limit exceeded for 1.2.3.4."},
            "__headers__": {"x-ratelimit-remaining": "0"},
        },
    )
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert proc.returncode == 3, proc.stderr
    data = json.loads(proc.stdout)
    assert "限流" in data["reason"]


def test_cli_404_returns_3(tmp_path):
    fixture = _write_fixture(
        tmp_path,
        {"__http_status__": 404, "__body__": {"message": "Not Found"}},
    )
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert proc.returncode == 3, proc.stderr
    data = json.loads(proc.stdout)
    assert "404" in data["reason"]


def test_cli_unparsable_repo_url_falls_back_to_default(tmp_path):
    """本地 bare 镜像/非 GitHub remote：回退默认仓库名，查询仍打 GitHub 真接口。

    兜底只避免「解析不出 remote 就永远卡住」；⛔ 放松判定——回退后 404/红照样拒。
    """
    fixture = _write_fixture(tmp_path, {"check_runs": GREEN_RUNS})
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo-url", "/vol1/1000/git/memory-agent.git", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["repo"] == "lidicn/memory-agent"
    assert data["repo_source"] == "default"


def test_cli_bad_sha_returns_4(tmp_path):
    proc = _run_cli(tmp_path, ["--sha", "not-a-sha", "--repo", "o/r"], {})
    assert proc.returncode == 4, proc.stderr


def test_cli_empty_required_returns_4(tmp_path):
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--required", ","],
        {},
    )
    assert proc.returncode == 4, proc.stderr


# ─────────────────────────── 缓存：allow 才缓存 ───────────────────────────

def test_cache_hit_avoids_second_query(tmp_path):
    fixture = _write_fixture(tmp_path, {"check_runs": GREEN_RUNS})
    first = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["source"] == "api"
    cache_file = tmp_path / "cache.json"
    assert cache_file.is_file(), "allow 结果没落缓存"

    # 第二次：夹具删掉、API 指向不可达地址；若真去查必然 deny ⇒ 只能命中缓存。
    fixture.unlink()
    second = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json"],
        {"CI_GATE_API_BASE": "http://127.0.0.1:1"},
    )
    assert second.returncode == 0, second.stderr
    data = json.loads(second.stdout)
    assert data["source"] == "cache"
    assert data["verdict"] == "allow"


def test_cache_key_includes_required_set(tmp_path):
    """必需 check 集变了就不能复用旧 allow 缓存（否则 workflow 加项后旧绿会放行）。"""
    fixture = _write_fixture(tmp_path, {"check_runs": GREEN_RUNS})
    first = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert first.returncode == 0, first.stderr

    second = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json", "--required", "test (3.11),codeql"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert second.returncode == 3, second.stderr
    data = json.loads(second.stdout)
    assert data["source"] == "api", "必需集变了却命中旧缓存"
    assert "codeql" in data["reason"]


def test_deny_result_is_not_cached(tmp_path):
    fixture = _write_fixture(
        tmp_path,
        {"check_runs": _runs_with({"test (3.12)": {"conclusion": "failure"}})},
    )
    first = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--json"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert first.returncode == 2
    assert not (tmp_path / "cache.json").is_file(), "红结果⛔ 进缓存（配额恢复后要能立刻重判）"


# ─────────────────────────── 核对工具：--list ───────────────────────────

def test_list_prints_every_check_name(tmp_path):
    fixture = _write_fixture(
        tmp_path,
        {"check_runs": GREEN_RUNS + [{"name": "codeql", "status": "completed", "conclusion": "success"}]},
    )
    proc = _run_cli(
        tmp_path,
        ["--sha", SHA, "--repo", "o/r", "--list"],
        {"CI_GATE_FIXTURE": str(fixture)},
    )
    assert proc.returncode == 0, proc.stderr
    assert "test (3.11)\tcompleted\tsuccess" in proc.stdout
    assert "smoke-gates\tcompleted\tsuccess" in proc.stdout
    assert "codeql\tcompleted\tsuccess" in proc.stdout
