#!/bin/bash
# MA WebUI 自更新宿主侧执行脚本（DCD 20261010 Q1=B）
# crontab: * * * * * /vol1/1000/docker/memory-agent/scripts/host_update.sh
#
# CI 门禁（2026-11-30 Chief 拍板，出资人同意）：本脚本在 `git reset` **之前**
# 调 `scripts/ci_gate.py` 查 GitHub Actions——四个必需 check（test 3.11/3.12、
# ast-gates、smoke-gates）全绿才放行。fail-closed：CI 红、缺 check、查询失败/
# 限流 ⇒ 拒绝部署（工作树不动、摘 marker、结果体写明原因）。
# 显式 override：MA_UPDATE_FORCE=1 ＋ MA_UPDATE_FORCE_BY ＋ MA_UPDATE_FORCE_REASON
# 三者齐才放行，并写 data/update_force_audit.jsonl（who/why/sha/当时门禁读数）；
# 缺任一项按拒绝处理。⛔ 改人工显式 sha 部署路径（`git reset --hard <sha>` + build
# 不经本脚本，不受门禁影响）。

set -uo pipefail

REPO_DIR="${MA_REPO_DIR:-/vol1/1000/docker/memory-agent}"
DATA_DIR="$REPO_DIR/data"
MARKER="$DATA_DIR/.update_request.json"
RESULT="$DATA_DIR/.update_result.json"
LOG="$DATA_DIR/update.log"
PY="${MA_PYTHON:-python3}"
# Python 子进程的 stdout/stderr 固定 UTF-8（中文 reason 在非 UTF-8 locale 上⛔ 变乱码/解码失败）
export PYTHONIOENCODING=utf-8

export GIT_SSH_COMMAND="ssh -i /home/lidicn/.ssh/id_ed25519_github -o StrictHostKeyChecking=no"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }

write_result() {
    # $1=ok(true/false)  $2=error_message
    export _UR_OK="$1"
    export _UR_ERR="$2"
    export _UR_FROM="$FROM_SHA"
    export _UR_FROM_TAG="$FROM_TAG"
    export _UR_TO="$TO_SHA"
    export _UR_TO_TAG="$TO_TAG"
    export _UR_CHANGELOG="$CHANGELOG"
    export _UR_RESULT="$RESULT"
    "$PY" << 'PYEOF' >> "$LOG" 2>&1
import json, time, os
r = {
    "ok": os.environ.get("_UR_OK", "False") == "True",
    "from": os.environ.get("_UR_FROM", "unknown"),
    "from_tag": os.environ.get("_UR_FROM_TAG", "unknown"),
    "to": os.environ.get("_UR_TO", "unknown"),
    "to_tag": os.environ.get("_UR_TO_TAG", "unknown"),
    "error": os.environ.get("_UR_ERR", ""),
    "changelog": json.loads(os.environ.get("_UR_CHANGELOG", "[]")),
    "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
}
with open(os.environ["_UR_RESULT"], "w", encoding="utf-8") as f:
    json.dump(r, f, ensure_ascii=False, indent=2)
PYEOF
}

write_force_audit() {
    # CI 门禁被 override 放行时的审计留痕（who/why/sha/当时门禁读数）。
    export _AF_PATH="$DATA_DIR/update_force_audit.jsonl"
    export _AF_SHA="$CI_GATE_SHA"
    export _AF_FROM="$FROM_SHA"
    export _AF_REF="$REF"
    export _AF_MODE="$GATE_MODE"
    export _AF_VERDICT="$GATE_VERDICT"
    export _AF_REASON="$GATE_REASON"
    export _AF_BY="${MA_UPDATE_FORCE_BY:-}"
    export _AF_WHY="${MA_UPDATE_FORCE_REASON:-}"
    "$PY" << 'PYEOF' >> "$LOG" 2>&1
import json, os, time
row = {
    "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    "event": "ci_gate_override",
    "by": os.environ.get("_AF_BY", ""),
    "why": os.environ.get("_AF_WHY", ""),
    "ref": os.environ.get("_AF_REF", ""),
    "sha": os.environ.get("_AF_SHA", ""),
    "from_sha": os.environ.get("_AF_FROM", ""),
    "gate_mode": os.environ.get("_AF_MODE", ""),
    "gate_verdict": os.environ.get("_AF_VERDICT", ""),
    "gate_reason": os.environ.get("_AF_REASON", ""),
}
with open(os.environ["_AF_PATH"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
print("[ci_gate] override 审计已写：%s sha=%s by=%s"
      % (row["ts"], row["sha"][:12], row["by"]))
PYEOF
}

[ ! -f "$MARKER" ] && exit 0
log "=== 收到更新请求 ==="

REF=$("$PY" -c "import json; print(json.load(open('$MARKER', encoding='utf-8')).get('ref','main'))" 2>/dev/null || echo "main")
log "目标 ref: $REF"

cd "$REPO_DIR"
FROM_SHA=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
FROM_TAG=$(git describe --tags --always 2>/dev/null || echo "$FROM_SHA")
log "当前: $FROM_SHA"

# 备份
BACKUP="$DATA_DIR/update-backup-$(date +%Y%m%d-%H%M%S).tar.gz"
tar czf "$BACKUP" -C "$REPO_DIR" --exclude='.git' --exclude='data' src/ docker-compose.yml >> "$LOG" 2>&1
log "备份: $BACKUP"

# 备份回收：每收一次请求就留一枚 tar.gz，⛔ 无上限会吃穿 data 卷
# （2026-10-13 现读：部署目录 64 枚共 143 MB，最旧那批是 10-10 bring-up 期按分钟连点留下的）。
# 排在"备份创建之后"⇒ 本次新件必落在最新 N 枚里、不会被自己删掉。
# 旧部署目录可能还没有这个脚本（它随本次更新才被拉进来），所以失败只记 WARN，⛔ 不阻断本次更新。
PRUNER="$REPO_DIR/scripts/prune_update_backups.py"
if [ -f "$PRUNER" ]; then
    "$PY" "$PRUNER" --dir "$DATA_DIR" --keep 10 >> "$LOG" 2>&1 || log "WARN: 备份回收未成功（不影响本次更新）"
fi

TO_SHA=""
TO_TAG=""
CHANGELOG="[]"

# fetch
if ! git fetch --force origin "$REF" >> "$LOG" 2>&1; then
    log "ERROR: git fetch 失败"
    TO_SHA="$FROM_SHA"; TO_TAG="$FROM_TAG"
    write_result False "git fetch 失败，请检查网络或 SSH 密钥"
    rm -f "$MARKER"
    exit 1
fi
log "fetch 成功"

# ── CI 门禁（fail-closed）────────────────────────────────────────────────────
# 判定脚本优先用「当前部署树里的版本」（已知受信任）；首次上线时部署树还没有它，
# 回退到待部署提交里的同路径（bootstrap），并把 mode 记进日志。
CI_GATE_SHA=$(git rev-parse "origin/$REF" 2>/dev/null || echo "")
REPO_URL=$(git config --get remote.origin.url 2>/dev/null || echo "")
GATE_CACHE="$DATA_DIR/.ci_gate_cache.json"
GATE_OUT="$DATA_DIR/.ci_gate_result.json"
GATE_RC=0
GATE_VERDICT="deny_unverified"
GATE_REASON="门禁未执行"
GATE_MODE="deployed"
GATE_SCRIPT="${MA_CI_GATE_SCRIPT:-$REPO_DIR/scripts/ci_gate.py}"

if [ -z "$CI_GATE_SHA" ]; then
    GATE_REASON="origin/$REF 解析不出 sha"
else
    if [ ! -s "$GATE_SCRIPT" ]; then
        GATE_SCRIPT="$DATA_DIR/.ci_gate.bootstrap.$$.py"
        if git show "origin/$REF:scripts/ci_gate.py" > "$GATE_SCRIPT" 2>/dev/null && [ -s "$GATE_SCRIPT" ]; then
            GATE_MODE="bootstrap"
        else
            rm -f "$GATE_SCRIPT"
            GATE_SCRIPT=""
            GATE_REASON="部署树与待部署提交里都取不到 scripts/ci_gate.py，无法验证 CI"
        fi
    fi

    if [ -n "$GATE_SCRIPT" ]; then
        GATE_ARGS=(--sha "$CI_GATE_SHA" --repo-url "$REPO_URL" --json --cache "$GATE_CACHE")
        [ -n "${MA_CI_GATE_REPO:-}" ] && GATE_ARGS+=(--repo "$MA_CI_GATE_REPO")
        log "CI 门禁：sha=$CI_GATE_SHA mode=$GATE_MODE"
        "$PY" "$GATE_SCRIPT" "${GATE_ARGS[@]}" > "$GATE_OUT" 2>> "$LOG" || GATE_RC=$?
        GATE_VERDICT=$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1], encoding="utf-8")).get("verdict","deny_unverified"))' "$GATE_OUT" 2>/dev/null || echo "deny_unverified")
        GATE_REASON=$("$PY" -c 'import json,sys;d=json.load(open(sys.argv[1], encoding="utf-8"));print(d.get("reason") or "（无）")' "$GATE_OUT" 2>/dev/null || echo "门禁结果文件读不出")
    fi
fi
[ "$GATE_MODE" = "bootstrap" ] && rm -f "$GATE_SCRIPT"

FORCE_OK=0
if [ "${MA_UPDATE_FORCE:-}" = "1" ]; then
    if [ -n "${MA_UPDATE_FORCE_BY:-}" ] && [ -n "${MA_UPDATE_FORCE_REASON:-}" ]; then
        FORCE_OK=1
    else
        log "ERROR: override 缺 MA_UPDATE_FORCE_BY / MA_UPDATE_FORCE_REASON，按拒绝处理"
    fi
fi

if [ "$GATE_RC" -eq 0 ] && [ "$GATE_VERDICT" = "allow" ]; then
    log "CI 门禁 PASS：4/4 绿（$CI_GATE_SHA）"
elif [ "$FORCE_OK" -eq 1 ]; then
    log "WARN: CI 门禁 override 放行：verdict=$GATE_VERDICT reason=$GATE_REASON by=$MA_UPDATE_FORCE_BY"
    write_force_audit
else
    log "ERROR: CI 门禁未放行：verdict=$GATE_VERDICT reason=$GATE_REASON"
    TO_SHA="$CI_GATE_SHA"
    TO_TAG=$(git describe --tags --always "$CI_GATE_SHA" 2>/dev/null || echo "$CI_GATE_SHA")
    SHORT_REASON=$("$PY" -c 'import sys;print((sys.argv[1] or "")[:200])' "$GATE_REASON" 2>/dev/null || echo "原因读不出")
    write_result False "CI 门禁未放行（${GATE_VERDICT}）：${SHORT_REASON} ⇒ 未部署，代码树未改动。确需绕过：MA_UPDATE_FORCE=1 ＋ MA_UPDATE_FORCE_BY ＋ MA_UPDATE_FORCE_REASON（会写审计）"
    rm -f "$MARKER"
    exit 1
fi

# reset to origin/$REF
if ! git reset --hard "origin/$REF" >> "$LOG" 2>&1; then
    log "ERROR: git reset 失败"
    TO_SHA="$FROM_SHA"; TO_TAG="$FROM_TAG"
    write_result False "git reset 失败，代码可能有冲突"
    rm -f "$MARKER"
    exit 1
fi
TO_SHA=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
TO_TAG=$(git describe --tags --always 2>/dev/null || echo "$TO_SHA")
log "更新到: $TO_SHA ($TO_TAG)"

# changelog
CHANGELOG=$(git log --oneline "$FROM_SHA..$TO_SHA" --no-merges 2>/dev/null | head -20 | "$PY" -c "
import sys, json
commits = [l.strip() for l in sys.stdin if l.strip()]
print(json.dumps(commits, ensure_ascii=False))
" 2>/dev/null || echo "[]")

# py_compile
if ! "$PY" -m py_compile src/memory_agent/*.py >> "$LOG" 2>&1; then
    log "ERROR: py_compile 失败，回滚"
    git reset --hard "$FROM_SHA" >> "$LOG" 2>&1
    write_result False "语法检查失败，已自动回滚"
    rm -f "$MARKER"
    exit 1
fi
log "py_compile 通过"

write_result True ""
rm -f "$MARKER"
log "=== 更新完成，重启容器 ==="

sleep 2
docker restart memory-agent >> "$LOG" 2>&1
