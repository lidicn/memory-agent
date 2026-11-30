#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CI 放行门禁：查 GitHub Actions 对指定 commit 的四个必需 check，四绿才放行。

为什么钉（2026-11-30 Chief 拍板，出资人同意）：
    ``scripts/host_update.sh`` 是 WebUI「更新并重启」的宿主侧执行体，它在
    旧版里 ``git reset --hard origin/main`` 后直接重启，**不看 CI**。最近两次
    生产部署（``4bc5cd6``、``3a1a60f``）都是人工显式 sha reset，靠执行人自觉；
    一旦有人点 WebUI 更新，未验证的提交就会上生产。本脚本把「只上 CI 绿」
    钉成门禁，宿主脚本在 reset **之前**调用它。

口径三条（Chief 2026-11-30）：
    1. fail-closed：CI 红、check 缺失/未完成、查询失败/网络不通/限流 → 拒绝
       （退出码非 0），⛔ 静默放过；宁可卡住人工看，也不上未验证的提交。
    2. 显式 override：由调用方（host_update.sh）处理并记审计，本脚本只负责
       判定，⛔ 提供 force 捷径。
    3. ⛔ 改人工显式 sha 部署路径（``git reset --hard <sha>`` + build 不经本脚本）。

必需 check（``ci.yml`` 的 matrix 两腿 + ``gates.yml`` 两个 job）：
    ``test (3.11)``、``test (3.12)``、``ast-gates``、``smoke-gates``
    可用 ``CI_GATE_REQUIRED``（逗号分隔）覆盖，供 workflow 改名时调整；
    覆盖成空/解析后为空 → 拒绝（⛔ 把门禁改成无 check 可查）。

退出码：
    0  allow：四个必需 check 全 success，且无额外 check 为红
    2  deny_red：有 check 结论非 success
    3  deny_unverified：check 缺失/未完成，或查询失败（网络/HTTP/限流/404）
    4  用法错误（参数不全、repo 解析失败、必需 check 列表为空）

输出（``--json``）：单行 JSON，含 verdict/sha/repo/checks/red/missing/reason。
``--list``：只打印该 sha 的全部 check 名与结论，供核对 workflow 改名后的名字。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

DEFAULT_REQUIRED = ("test (3.11)", "test (3.12)", "ast-gates", "smoke-gates")
# remote 不是 GitHub（例如本地 bare 镜像）时的兜底仓库名：查询仍打 GitHub 真接口，
# sha 查不到照样 404 ⇒ 拒绝。兜底只避免「解析不出 remote 就永远卡住」，⛔ 放松判定。
DEFAULT_REPO_SLUG = "lidicn/memory-agent"
CACHE_VERSION = 1
DEFAULT_TTL_SECONDS = 3600
DEFAULT_TIMEOUT_SECONDS = 10.0

# 额外 check（非必需）出现这些结论时也算红：宁可卡住，不放过一个红着的提交。
EXTRA_RED_CONCLUSIONS = frozenset(
    {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"}
)

_GITHUB_REPO_RE = re.compile(
    r"github\.com[:/]+(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+?)(?:\.git)?/?$"
)


def parse_repo_slug(url: str) -> str:
    """从 remote URL 解析 ``owner/repo``；非 GitHub 或解析不出返回空串。"""
    text = (url or "").strip()
    if not text:
        return ""
    match = _GITHUB_REPO_RE.search(text)
    if not match:
        return ""
    owner = match.group("owner").strip()
    repo = match.group("repo").strip()
    if not owner or not repo:
        return ""
    return "%s/%s" % (owner, repo)


def parse_required(raw: str) -> list:
    """解析必需 check 列表；空串回落到默认四项。"""
    text = (raw or "").strip()
    if not text:
        return list(DEFAULT_REQUIRED)
    names = [part.strip() for part in text.split(",") if part.strip()]
    return names


def _pick_latest(rows):
    """同一 check 名可能因重跑出现多条；取最新一条（GitHub 的 latest 过滤兜底）。"""

    def sort_key(run):
        return (
            str(run.get("started_at") or ""),
            str(run.get("completed_at") or ""),
            int(run.get("id") or 0),
        )

    return max(rows, key=sort_key)


def evaluate(check_runs, required):
    """对 ``check_runs`` 做判定，返回结果 dict（不含 source/checked_at）。"""
    by_name = {}
    for run in check_runs or []:
        if not isinstance(run, dict):
            continue
        name = str(run.get("name") or "").strip()
        if name:
            by_name.setdefault(name, []).append(run)

    checks = []
    red = []
    unverified = []

    for name in required:
        rows = by_name.get(name)
        if not rows:
            checks.append({"name": name, "status": "missing", "conclusion": None})
            unverified.append("缺 check：%s" % name)
            continue
        run = _pick_latest(rows)
        status = str(run.get("status") or "")
        conclusion = run.get("conclusion")
        checks.append({"name": name, "status": status, "conclusion": conclusion})
        if status != "completed":
            unverified.append("%s 未完成（status=%s）" % (name, status or "?"))
        elif conclusion != "success":
            red.append("%s=%s" % (name, conclusion or "?"))

    for name in sorted(by_name):
        if name in required:
            continue
        run = _pick_latest(by_name[name])
        status = str(run.get("status") or "")
        conclusion = run.get("conclusion")
        checks.append(
            {"name": name, "status": status, "conclusion": conclusion, "required": False}
        )
        if status == "completed" and conclusion in EXTRA_RED_CONCLUSIONS:
            red.append("%s=%s（额外 check）" % (name, conclusion))

    if red:
        verdict, reason = "deny_red", "；".join(red)
    elif unverified:
        verdict, reason = "deny_unverified", "；".join(unverified)
    else:
        verdict, reason = "allow", ""

    return {
        "verdict": verdict,
        "reason": reason,
        "required": list(required),
        "checks": checks,
        "red": red,
        "missing": [item.split("：", 1)[1] for item in unverified if item.startswith("缺 check：")],
    }


def _read_fixture(path: str):
    """测试/离线用：从本地 JSON 文件模拟 GitHub 响应。

    普通 JSON ⇒ 200；``{"__http_status__": 403, "__body__": {...}}`` ⇒ 模拟错误。
    """
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return 500, {"__error__": "fixture 不是 JSON 对象"}, {}
    status = int(data.get("__http_status__", 200))
    body = data.get("__body__", data)
    headers = data.get("__headers__") or {}
    return status, body, {str(k).lower(): str(v) for k, v in headers.items()}


def _api_base() -> str:
    return (os.environ.get("CI_GATE_API_BASE") or "https://api.github.com").rstrip("/")


def _request_check_runs(repo: str, sha: str, timeout: float):
    """返回 ``(http_status, body, headers)``；网络层失败时 status 为 None。"""
    fixture = os.environ.get("CI_GATE_FIXTURE")
    if fixture:
        try:
            return _read_fixture(fixture)
        except Exception as exc:  # 夹具坏了也是「查不到」⇒ 拒绝
            return None, {"__error__": "fixture 读取失败：%s: %s" % (type(exc).__name__, exc)}, {}

    url = "%s/repos/%s/commits/%s/check-runs?per_page=100&filter=latest" % (
        _api_base(),
        repo,
        sha,
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "memory-agent-ci-gate/1",
    }
    # 可选令牌：只为提高匿名限流配额，⛔ 打印/落盘。公开仓通常不配。
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token

    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8", errors="replace"))
            return int(getattr(response, "status", 200)), body, dict(response.headers)
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        try:
            body = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        except Exception:
            body = {"message": raw.decode("utf-8", errors="replace")[:500]}
        return int(exc.code), body, dict(exc.headers or {})
    except Exception as exc:  # 超时/连接失败/DNS/TLS 全归「查不到」⇒ 拒绝
        return None, {"__error__": "%s: %s" % (type(exc).__name__, exc)}, {}


def _is_rate_limited(status, headers, body) -> bool:
    if status != 403:
        return False
    remaining = str((headers or {}).get("x-ratelimit-remaining") or "").strip()
    message = str((body or {}).get("message") or "")
    return remaining == "0" or "rate limit" in message.lower()


def _cache_key(repo: str, sha: str, required) -> str:
    # 必需 check 集也进 key：workflow 改名/加项后，旧 allow 缓存⛔ 被复用（fail-closed）。
    return "%s@%s@%s" % (repo, sha.lower(), "|".join(required))


def _read_cache(path: str) -> dict:
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def _cache_get(path: str, repo: str, sha: str, required, ttl: int):
    entries = _read_cache(path)
    item = entries.get(_cache_key(repo, sha, required))
    if not isinstance(item, dict):
        return None
    try:
        verified_at = float(item.get("verified_at") or 0)
    except (TypeError, ValueError):
        return None
    if ttl <= 0 or (time.time() - verified_at) > ttl:
        return None
    result = item.get("result")
    if not isinstance(result, dict) or result.get("verdict") != "allow":
        return None
    return result


def _cache_put(path: str, repo: str, sha: str, required, result: dict) -> None:
    """只缓存 allow：红/未验证不缓存，配额恢复后要能立刻重判。"""
    if not path or result.get("verdict") != "allow":
        return
    entries = _read_cache(path)
    entries[_cache_key(repo, sha, required)] = {"verified_at": time.time(), "result": result}
    payload = {"version": CACHE_VERSION, "entries": entries}
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".ci_gate_cache.", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)  # type: ignore[possibly-undefined]
        except Exception:
            pass


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _emit(result: dict, as_json: bool, source: str):
    result.setdefault("checked_at", _now_iso())
    result["source"] = source
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print("CI 门禁：%s" % result["verdict"])
        print("sha：%s" % result.get("sha", ""))
        print("repo：%s" % result.get("repo", ""))
        for check in result.get("checks") or []:
            print(
                "  %-16s %-10s %s"
                % (
                    check.get("name", ""),
                    check.get("status", ""),
                    check.get("conclusion", ""),
                )
            )
        if result.get("reason"):
            print("原因：%s" % result["reason"])
    verdict = result.get("verdict")
    if verdict == "allow":
        return 0
    if verdict == "deny_red":
        return 2
    return 3


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="MA CI 放行门禁：四个 GitHub Actions check 全绿才放行"
    )
    parser.add_argument("--sha", required=True, help="待部署的 commit sha")
    parser.add_argument("--repo", default=os.environ.get("CI_GATE_REPO", ""),
                        help="owner/repo；与 --repo-url 二选一（--repo 优先）")
    parser.add_argument("--repo-url", default="", help="git remote URL，自动解析 owner/repo")
    parser.add_argument("--required", default=os.environ.get("CI_GATE_REQUIRED", ""),
                        help="逗号分隔的必需 check 名（默认四项）")
    parser.add_argument("--cache", default=os.environ.get("CI_GATE_CACHE", ""),
                        help="allow 结果的本地缓存文件（可选）")
    parser.add_argument("--ttl", type=int,
                        default=int(os.environ.get("CI_GATE_CACHE_TTL", DEFAULT_TTL_SECONDS)),
                        help="缓存 TTL 秒（默认 3600）")
    parser.add_argument("--timeout", type=float,
                        default=float(os.environ.get("CI_GATE_TIMEOUT", DEFAULT_TIMEOUT_SECONDS)),
                        help="GitHub 查询超时秒（默认 10）")
    parser.add_argument("--json", action="store_true", help="输出单行 JSON")
    parser.add_argument("--list", action="store_true", help="只列出该 sha 的 check 名与结论")
    args = parser.parse_args(argv)

    sha = (args.sha or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
        print("用法错误：--sha 不像 git sha：%r" % args.sha, file=sys.stderr)
        return 4

    repo = (args.repo or "").strip()
    repo_source = "arg"
    if not repo:
        repo = parse_repo_slug(args.repo_url)
        repo_source = "url" if repo else ""
    if not repo:
        repo = DEFAULT_REPO_SLUG
        repo_source = "default"
    if not repo:  # 防御：默认值也被清空时仍然拒绝
        result = {
            "verdict": "deny_unverified",
            "sha": sha,
            "repo": "",
            "repo_source": repo_source,
            "reason": "解析不出 GitHub 仓库（repo-url=%r）；未验证即拒绝"
            % (args.repo_url or ""),
            "checks": [],
            "red": [],
            "missing": [],
        }
        return _emit(result, args.json, source="none")

    required = parse_required(args.required)
    if not required:
        print("用法错误：必需 check 列表为空", file=sys.stderr)
        return 4

    cached = _cache_get(args.cache, repo, sha, required, args.ttl)
    if cached is not None:
        cached = dict(cached)
        cached["sha"] = sha
        cached["repo"] = repo
        cached["repo_source"] = repo_source
        return _emit(cached, args.json, source="cache")

    status, body, headers = _request_check_runs(repo, sha, args.timeout)

    if status is None:
        result = {
            "verdict": "deny_unverified",
            "sha": sha,
            "repo": repo,
            "repo_source": repo_source,
            "reason": "GitHub 查询失败（网络/超时）：%s"
            % str((body or {}).get("__error__") or "未知错误")[:300],
            "checks": [],
            "red": [],
            "missing": [],
        }
        return _emit(result, args.json, source="none")

    if _is_rate_limited(status, headers, body):
        result = {
            "verdict": "deny_unverified",
            "sha": sha,
            "repo": repo,
            "repo_source": repo_source,
            "reason": "GitHub API 限流（匿名 60 次/时/出口 IP）；等配额恢复或用 override 并记台账",
            "checks": [],
            "red": [],
            "missing": [],
        }
        return _emit(result, args.json, source="none")

    if status == 404:
        result = {
            "verdict": "deny_unverified",
            "sha": sha,
            "repo": repo,
            "repo_source": repo_source,
            "reason": "GitHub 404：该 sha 不在远端仓库（可能未 push），无法验证",
            "checks": [],
            "red": [],
            "missing": [],
        }
        return _emit(result, args.json, source="none")

    if status >= 400:
        message = str((body or {}).get("message") or (body or {}).get("__error__") or "")
        result = {
            "verdict": "deny_unverified",
            "sha": sha,
            "repo": repo,
            "repo_source": repo_source,
            "reason": "GitHub HTTP %d：%s" % (status, message[:300] or "（无 message）"),
            "checks": [],
            "red": [],
            "missing": [],
        }
        return _emit(result, args.json, source="none")

    check_runs = (body or {}).get("check_runs") or []
    if args.list:
        for run in check_runs:
            print(
                "%s\t%s\t%s"
                % (run.get("name", ""), run.get("status", ""), run.get("conclusion", ""))
            )
        return 0

    result = evaluate(check_runs, required)
    result["sha"] = sha
    result["repo"] = repo
    result["repo_source"] = repo_source
    if result["verdict"] == "allow":
        _cache_put(args.cache, repo, sha, required, result)
    return _emit(result, args.json, source="api")


if __name__ == "__main__":
    sys.exit(main())
