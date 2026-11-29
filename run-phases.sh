#!/usr/bin/env bash
# ============================================================================
# OMP Orchestrator - generic phase runner (engine level, shared by all projects)
# v2.3.0-factory
#
# Usage:  run-phases.sh <config.env> [--dry]
#
# One cycle: flock -> preflight -> consume action.json -> iterate phase cards
#            -> execute OMP -> gates -> commit / rollback -> state files -> alert.
# ============================================================================
set -u

VERSION="2.3.0-factory"
SELF_DIR="$(cd "$(dirname "$0")" && pwd)"
DRY=0
CONFIG=""
for a in "$@"; do
  case "$a" in
    --dry) DRY=1 ;;
    -*) echo "unknown arg: $a"; exit 2 ;;
    *) [ -z "$CONFIG" ] && CONFIG="$a" ;;
  esac
done
[ -n "$CONFIG" ] || { echo "usage: run-phases.sh <config.env> [--dry]"; exit 2; }
[ -f "$CONFIG" ] || { echo "config not found: $CONFIG"; exit 2; }

# ----------------------------------------------------------------------------
# 1. Load project config
# ----------------------------------------------------------------------------
# shellcheck disable=SC1090
. "$CONFIG"
: "${PROJECT_ID:?PROJECT_ID missing in config}"
: "${REPO_DIR:?REPO_DIR missing in config}"
: "${OMP_BIN:?OMP_BIN missing in config}"

CONTROL_DIR="${CONTROL_DIR:-${REPO_DIR}/control}"
REPORT_DIR="${REPORT_DIR:-${REPO_DIR}/report}"
LOCK_FILE="/tmp/omp-orchestrator-$(printf '%s' "$(cd "$REPO_DIR" && pwd -P)" | md5sum | cut -d' ' -f1).lock"
OMP_TIMEOUT="${OMP_TIMEOUT:-4500}"
GATE_TIMEOUT="${GATE_TIMEOUT:-300}"
NEWLINE="
"

card_failed() { # $1=card id -> 0 if the card has a real failure on record
  local n
  n=$(cat "${REPORT_DIR}/state/${1}.failed.count" 2>/dev/null || echo 0)
  case "$n" in (''|*[!0-9]*) n=0 ;; esac
  [ "$n" -gt 0 ]
}

allow_parse() { # $1=card -> json on stdout
  python3 - "$1" <<'PYA'
import json, os, re, sys
text = open(sys.argv[1], encoding='utf-8').read()
m = re.search(r'^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)', text, re.S | re.M)
sec = m.group(1) if m else ''
allow, globs, protect = set(), [], set()
for raw in sec.splitlines():
    line = raw.strip().lstrip('-*').strip()
    if not line:
        continue
    forbid = line.startswith('禁止')
    line = re.sub(r'^#+ ?禁止[ \t]*', '', line)
    for t in re.findall(r'[.\w/*][\w./*?\[\]-]*', line):
        t = re.split(r'[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]', t)[0]
        if not ('.' in t or '/' in t):
            continue
        t = t.rstrip('/')
        if not t or t in ('.', '..') or t.startswith(('..', '/')) or '/../' in t:
            continue
        if any(c in t for c in '*?['):
            if forbid:
                protect.add(t)
            else:
                globs.append(t)
        elif forbid:
            protect.add(t)
        else:
            allow.add(t)
print(json.dumps({'allow': sorted(allow), 'globs': globs,
                  'protect': sorted(protect)}, ensure_ascii=False))
PYA
}

allow_violations() { # $1=repo $2=base $3=json-from-allow_parse -> violations
  python3 - "$1" "$2" "$3" <<'PYV'
import fnmatch, json, subprocess, sys
repo, base, spec = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
allow = [p.rstrip('/') for p in spec['allow']]
# 证据落点是运行产物,不是改动:与 omp_plan_next.EVIDENCE_LINE_RE 同一口径
# (`- report/evidence/<id>.md` 单独一行),它在「允许改动」里的唯一作用是让
# 只产出证据的卡不被判越权——别的 report/ 路径仍然算越权。
allow = [p for p in allow if p.startswith('report/evidence/')] + \
        [p for p in allow if not p.startswith('report/')]
globs = spec['globs']
protect = spec['protect']
changed = set()
out = subprocess.run(['git', '-C', repo, 'diff', '--name-only', base],
                     capture_output=True, text=True).stdout
changed.update(l for l in out.splitlines() if l)
st = subprocess.run(['git', '-C', repo, 'status', '--porcelain', '-uall'],
                    capture_output=True, text=True).stdout
for line in st.splitlines():
    if not line:
        continue
    for part in line[3:].split(' -> '):
        changed.add(part.strip().strip('"'))
bad = []
for p in sorted(changed):
    if not p:
        continue
    if any(p == g or fnmatch.fnmatch(p, g) for g in protect) or \
       any(g.rstrip('/') in p.split('/') for g in protect if '/' not in g):
        bad.append(p + '  (在禁止清单)')
        continue
    if p in allow or any(p.startswith(t + '/') for t in allow):
        continue
    if any(fnmatch.fnmatch(p, g) or fnmatch.fnmatch(p, g.rstrip('/') + '/**') for g in globs):
        continue
    bad.append(p + '  (不在允许清单)')
print('\n'.join(bad))
print('\n'.join(changed))
PYV
}

card_sig() { # $1=card path -> stable hash
  sha256sum < "$1" | cut -c1-16
}

card_evidence_from_omp() {
  grep -Eq '无法提供|写明即可|不可从工作区|report/ 被忽略|report/ 整目录忽略' "$1"
}

card_gate_only() {
  local body
  body=$(awk '/^#+ ?完成证据/{f=1;next} /^#+ /{f=0} f' "$1")
  printf '%s' "$body" | grep -q 'run_tests\.py' \
    && ! printf '%s' "$body" | grep -q 'report/evidence/'
}

card_is_housekeeping() {
  grep -Eq '不动代码|零改动(合法|允许)|不要求代码改动|no code change' "$1"
}
card_is_ownership() { grep -Eq '署名卡|ownership|归属合并|authority-merge' "$1"; }
ownership_tokens() {
  awk '/^#+ ?完成证据/{f=1;next} /^#+ /{f=0} f' "$1" \
    | grep -oE 'authority-merge:[A-Za-z0-9_.:-]+' | sort -u
}

backlog_card_ready() {
  python3 - "$REPORT_DIR/state/.plan-last.json" <<'PYB'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
ok = bool(d.get("next_phase") and d.get("card_md") and d.get("_raw"))
sys.exit(0 if ok else 1)
PYB
}

draft_ingest() { # returns 0 when a draft was written
  local last="${REPORT_DIR}/state/.plan-last.json" raw phase sig base name card
  [ -f "$last" ] || return 1
  raw=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("_raw",""))' "$last" 2>/dev/null)
  phase=$(python3 -c 'import json,sys;d=json.load(open(sys.argv[1],encoding="utf-8"));print(d.get("_phase",""))' "$last" 2>/dev/null)
  [ -n "$raw" ] || return 1
  local pend="${REPORT_DIR}/state/drafts" seen="${REPORT_DIR}/state/.plan-seen"
  mkdir -p "$pend"
  base=$(git -C "$REPO_DIR" rev-parse HEAD)
  sig=$(card_sig /dev/stdin <<<"$raw")
  if [ -f "$seen" ] && grep -qxF "$sig" "$seen"; then
    log "planner draft unchanged (sig $sig), not re-queued"
    return 1
  fi
  name=$(printf '%s' "$phase" | tr -c 'A-Za-z0-9_.-' '_' | cut -c1-40)
  [ -n "$name" ] || name="unnamed"
  card="${pend}/$(date '+%Y%m%d-%H%M%S')-${name}.md"
  printf '%s\n' "$raw" > "$card.tmp" && mv "$card.tmp" "$card"
  printf '%s\n' "$sig" >> "$seen"
  log "planner draft -> $card (base ${base:0:8})"
  return 0
}

card_promote() { # $1=card id ($2=card text) -> 0 written
  local id="$1" body="${2:-}" card
  if [ -z "$body" ]; then
    [ -f "/tmp/omp_card_${id}.md" ] && body=$(cat "/tmp/omp_card_${id}.md")
  fi
  [ -n "$body" ] || { log "promote $id: card body missing, ignored"; return 1; }
  card="${CONTROL_DIR}/phases/${id}.md"
  if [ -f "$card" ]; then
    [ "$(card_sig "$card")" = "$(card_sig /dev/stdin <<<"$body")" ] && return 0
    log "promote $id: card already exists with different content, refused"
    return 1
  fi
  printf '%s\n' "$body" > "$card.tmp" && mv "$card.tmp" "$card"
  log "promoted $id -> $card"
  return 0
}

for d in "${CONTROL_DIR}/phases" "${CONTROL_DIR}/actions" \
         "${CONTROL_DIR}/inbox/pending" \
         "${REPORT_DIR}/logs" "${REPORT_DIR}/state" "${REPORT_DIR}/evidence"; do
  mkdir -p "$d"
done
RUNNER_LOG="${REPORT_DIR}/logs/runner.log"
log() { echo "[$(date '+%F %T')] [${PROJECT_ID}] $*" >> "$RUNNER_LOG"; }
die() { log "FATAL: $*"; echo "FATAL: $*" >&2; exit 1; }

# ----------------------------------------------------------------------------
# 2. flock - one runner per project.
# ----------------------------------------------------------------------------
PID_FILE="${LOCK_FILE}.pid"
APPROVE_KEY_FILE="${OMP_APPROVE_KEY_FILE:-$HOME/.omp-approve.key}"
[ -r "$APPROVE_KEY_FILE" ] || log "WARN: approval key $APPROVE_KEY_FILE unreadable: any card_md approval will be archived as unsigned"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
  HOLDER=$(cat "$PID_FILE" 2>/dev/null)
  if [ -n "$HOLDER" ] && ! kill -0 "$HOLDER" 2>/dev/null; then
    log "stale lock from dead pid $HOLDER: cycle died mid-run (check its log tail), retry next tick"
    echo "stale lock (holder $HOLDER dead), retry next tick"
    exit 4
  fi
  log "cycle in progress (pid ${HOLDER:-?}), skip"
  echo "skip: cycle in progress"
  exit 0
fi
printf '%s\n' "$$" > "$PID_FILE"
log "--- cycle start pid=$$ dry=$DRY v=$VERSION ---"
TERM_USR=$(printf 'cycle-start %s pid=%s\n' "$(date '+%F %T')" "$$")
printf '%s\n' "$TERM_USR" > "${REPORT_DIR}/state/.runner-current"
trap 'printf "cycle-end %s rc=%s\n" "$(date "+%F %T")" "$?" >> "${REPORT_DIR}/state/.runner-current"' EXIT

# ----------------------------------------------------------------------------
# 3. preflight
# ----------------------------------------------------------------------------
if [ -f "${REPO_DIR}/.gitignore" ]; then
  grep -qx "/control/" "${REPO_DIR}/.gitignore" || die ".gitignore lacks /control/"
  grep -qx "/report/" "${REPO_DIR}/.gitignore" || die ".gitignore lacks /report/"
fi

if ! git -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  die "REPO_DIR is not a git repo: $REPO_DIR"
fi
# 清理宿主/代理工具留下的未跟踪运行缓存，避免无关文件阻断周期或误判越权
git -C "$REPO_DIR" clean -fdq -- .agnes .box-agent .pytest_cache 2>/dev/null || true
DIRTY=$(git -C "$REPO_DIR" status --porcelain)
if [ -n "$DIRTY" ]; then
  die "dirty worktree, refusing to run:
$DIRTY
commit or stash first"
fi

ROLE_CLAIM=$(printf '%s' "$(cd "$REPO_DIR" && pwd -P)" | md5sum | cut -d' ' -f1)
ROLE_FILE="/tmp/omp-orchestrator-role-${ROLE_CLAIM}"
if [ -f "$ROLE_FILE" ] && [ "$(cat "$ROLE_FILE" 2>/dev/null)" != "$PROJECT_ID" ]; then
  die "REPO_DIR $REPO_DIR is owned by project '$(cat "$ROLE_FILE")', not '$PROJECT_ID'"
fi
printf '%s\n' "$PROJECT_ID" > "$ROLE_FILE"

if [ -f "${REPORT_DIR}/state/.stop" ]; then
  log "stop token present, aborting cycle"
  echo "stop requested; aborting (rm $REPORT_DIR/state/.stop to re-arm)"
  exit 0
fi

validate_card() {
  local card="$1" sec allow allow_trim
  local id; id=$(basename "$card" .md)
  echo "$id" | grep -Eq '^[0-9]{2}[a-z]?-.+' || {
    echo "name must match NN[x]-name.md"; return 1; }
  for sec in 目标 允许改动 必须遵守 完成证据 禁止; do
    grep -qE "^#+ ?${sec}[[:space:]]*$" "$card" || {
      echo "missing section header '$sec'"; return 1; }
  done
  allow=$(awk '/^#+ ?允许改动/{f=1;next} /^#+ /{f=0} f' "$card")
  allow_trim=$(printf '%s' "$allow" | tr -d '[:space:]')
  [ -n "$allow_trim" ] || { echo "empty 允许改动 section"; return 1; }
  if printf '%s\n' "$allow" \
     | grep -Eq 'run_tests\.py|tests/|chmod|git config|\.done|\.failed|control/'; then
    echo "允许改动 touches gate/runner state (blocked)"; return 1
  fi
  return 0
}
log "preflight OK"

# ----------------------------------------------------------------------------
# 4. consume action.json {"action":"revert|retry|retry_with_hint|split_card|stop",...}
# ----------------------------------------------------------------------------
if [ -f "${CONTROL_DIR}/action.json" ]; then
  TS=$(date +%Y%m%d-%H%M%S)
  PARSED=$(OMP_APPROVE_KEY_FILE="$APPROVE_KEY_FILE" OMP_CONTROL_DIR="$CONTROL_DIR" python3 -c '
import hashlib, hmac, json, os, sys, tempfile
try:
    a = json.load(open(sys.argv[1], encoding="utf-8"))
    act = a.get("action")
    assert act in ("revert", "retry", "retry_with_hint", "split_card", "stop")
    assert act == "stop" or a.get("phase")
    if act == "split_card":
        ts = a.get("ts")
        subs = a.get("subcards")
        assert isinstance(ts, str) and ts, "split_card must carry ts"
        assert isinstance(subs, list) and subs, "split_card must carry subcards"
        assert a.get("sig"), "split_card must be signed"
        canon = json.dumps(subs, sort_keys=True, ensure_ascii=False)
        bound = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        with open(os.environ.get("OMP_APPROVE_KEY_FILE", ""), encoding="ascii") as kf:
            key = bytes.fromhex(kf.read().strip())
        assert len(key) == 32, "approval key must be 64 hex chars"
        ph = a["phase"]
        want = hmac.new(key, ("split\n%s\n%s\n%s" % (ts, ph, bound)).encode("utf-8"), hashlib.sha256).hexdigest()
        assert hmac.compare_digest(str(a.get("sig") or ""), want), "split_card signature mismatch for %s" % ph
        fd, tmp = tempfile.mkstemp(prefix="omp_split_", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(subs, f, ensure_ascii=False)
        print("SPLIT-OK")
        print(tmp)
        print("split_card " + ph)
    elif not a.get("card_md") and a.get("sig"):
        import hashlib as _h
        ts = a.get("ts")
        assert isinstance(ts, str) and ts, "signed action must carry ts"
        if act in ("retry", "retry_with_hint"):
            cardf = os.path.join(os.environ["OMP_CONTROL_DIR"], "phases", a["phase"] + ".md")
            bound = _h.sha256(open(cardf, encoding="utf-8").read().encode("utf-8")).hexdigest()
            kind = "rearm"
        else:
            bound = _h.sha256(b"").hexdigest()
            kind = "revert" if act == "revert" else "stop"
        with open(os.environ.get("OMP_APPROVE_KEY_FILE", ""), encoding="ascii") as kf:
            key = bytes.fromhex(kf.read().strip())
        assert len(key) == 32, "approval key must be 64 hex chars"
        ph = a.get("phase") or "stop"
        want = hmac.new(key, ("%s\n%s\n%s\n%s" % (kind, ts, ph, bound)).encode(
            "utf-8"), _h.sha256).hexdigest()
        assert hmac.compare_digest(str(a.get("sig") or ""), want), \
            "%s signature mismatch for %s" % (act, ph)
        hint_tmp = ""
        if a.get("hint"):
            fd, hint_tmp = tempfile.mkstemp(prefix="omp_hint_", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as hf:
                hf.write(str(a["hint"]).strip() + "\n")
        marker = {"retry": "REARM-OK", "retry_with_hint": "REARM-HINT-OK", "revert": "REVERT-OK", "stop": "STOP-OK"}[act]
        print(marker)
        if hint_tmp:
            print(hint_tmp)
        else:
            print("-")
        print(act + " " + ph)
    elif a.get("card_md"):
        assert act == "retry", "card_md only rides a retry"
        ts = a.get("ts")
        assert isinstance(ts, str) and ts, "approval must carry ts"
        with open(os.environ.get("OMP_APPROVE_KEY_FILE", ""), encoding="ascii") as kf:
            key = bytes.fromhex(kf.read().strip())
        assert len(key) == 32, "approval key must be 64 hex chars"
        want = hmac.new(key, ("%s\n%s\n%s" % (ts, a["phase"], hashlib.sha256(
            a["card_md"].encode("utf-8")).hexdigest())).encode("utf-8"),
            hashlib.sha256).hexdigest()
        assert hmac.compare_digest(str(a.get("sig") or ""), want), "unsigned or altered card_md"
        fd, tmp = tempfile.mkstemp(prefix="omp_card_", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(a["card_md"])
        print("OK")
        print(tmp)
        print(act, a.get("phase") or "stop")
    else:
        print("UNSIGNED")
        print(act, a.get("phase") or "stop")
except Exception as e:
    print("BAD-MARK")
    print(e)' "${CONTROL_DIR}/action.json" 2>/dev/null)
  PARSED_ERR=""
  case "$PARSED" in
    "BAD-MARK"*) PARSED_ERR=$(printf '%s\n' "$PARSED" | sed -n '2p')
                 PARSED="" ;;
  esac
  CARD_TMP=""
  HINT_TMP=""
  SPLIT_TMP=""
  REARM_SIGNED=0
  CARRIER=$(printf '%s\n' "$PARSED" | sed -n '1p')
  if [ "$CARRIER" = "OK" ]; then
    CARD_TMP=$(printf '%s\n' "$PARSED" | sed -n '2p')
    PARSED=$(printf '%s\n' "$PARSED" | sed -n '3p')
  elif [ "$CARRIER" = "SPLIT-OK" ]; then
    REARM_SIGNED=1
    SPLIT_TMP=$(printf '%s\n' "$PARSED" | sed -n '2p')
    PARSED=$(printf '%s\n' "$PARSED" | sed -n '3p')
  elif [ "$CARRIER" = "REARM-OK" ] || [ "$CARRIER" = "REARM-HINT-OK" ] \
    || [ "$CARRIER" = "REVERT-OK" ] || [ "$CARRIER" = "STOP-OK" ]; then
    REARM_SIGNED=1
    HINT_TMP=$(printf '%s\n' "$PARSED" | sed -n '2p')
    [ "$HINT_TMP" = "-" ] && HINT_TMP=""
    PARSED=$(printf '%s\n' "$PARSED" | sed -n '3p')
  elif [ "$CARRIER" = "UNSIGNED" ]; then
    PARSED=$(printf '%s\n' "$PARSED" | sed -n '2p')
  fi
  if [ -z "$PARSED" ]; then
    REARM_PH=$(python3 -c '
import json, sys
try:
    a = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
if a.get("action") in ("retry", "retry_with_hint", "split_card", "revert") and not a.get("card_md"):
    print(a.get("action", ""), a.get("phase", ""))' "${CONTROL_DIR}/action.json" 2>/dev/null)
    REARM_ACT=$(printf '%s' "$REARM_PH" | cut -d' ' -f1)
    REARM_PH=$(printf '%s' "$REARM_PH" | cut -d' ' -f2)
    if [ -n "$REARM_PH" ] && [ -f "${CONTROL_DIR}/phases/${REARM_PH}.md" ]; then
      touch "${REPORT_DIR}/state/${REARM_PH}.failed"
      printf 'gate-refused\n' > "${REPORT_DIR}/state/${REARM_PH}.failed.count"
      log "unsigned $REARM_ACT of $REARM_PH refused (bad/missing signature): $REARM_PH.failed + failed.count written so the card does NOT run"
    fi
    if grep -q '"card_md"' "${CONTROL_DIR}/action.json" 2>/dev/null; then
      log "action.json UNSIGNED: card_md without a valid human signature, archived (card NOT promoted)"
      echo "action.json rejected (unsigned card_md), archived to control/actions/"
      mv "${CONTROL_DIR}/action.json" "${CONTROL_DIR}/actions/${TS}-unsigned.json"
    else
      [ -n "$PARSED_ERR" ] || PARSED_ERR="no parseable action/phase"
      log "action.json invalid: $PARSED_ERR"
      echo "action.json rejected (invalid), archived to control/actions/"
      mv "${CONTROL_DIR}/action.json" "${CONTROL_DIR}/actions/${TS}-invalid.json"
    fi
  else
    ACT=${PARSED%% *}; PH=${PARSED#* }
    SIGNED_NOTE=""
    [ "$REARM_SIGNED" -eq 1 ] && SIGNED_NOTE=" (signed $ACT)"
    log "action.json: $ACT $PH${CARD_TMP:+ (signed card_md)}${SIGNED_NOTE}"
    [ -n "$CARD_TMP" ] && mv -f "$CARD_TMP" "/tmp/omp_card_${PH}.md"
    case "$ACT" in
      revert)
        if [ "$DRY" -eq 0 ] && [ "$REARM_SIGNED" -ne 1 ]; then
          touch "${REPORT_DIR}/state/${PH}.failed"
          [ -s "${REPORT_DIR}/state/${PH}.failed.count" ] || \
            printf 'gate-refused\n' > "${REPORT_DIR}/state/${PH}.failed.count"
          log "revert of $PH needs a signature: unsigned action.json archived, card NOT reverted (engine/omp_sign.py revert $PH)"
          echo "action.json rejected (unsigned revert of $PH), archived to control/actions/"
          mv "${CONTROL_DIR}/action.json" "${CONTROL_DIR}/actions/${TS}-unsigned.json"
        elif [ "$DRY" -eq 1 ]; then
          log "[dry] would revert $PH"
        else
          if [ -n "${OMP_COMMIT_AUTHOR:-}" ]; then
            LAST=$(git -C "$REPO_DIR" log --format=%H --author="$OMP_COMMIT_AUTHOR" --grep="^auto: ${PH}\b" -1)
          else
            LAST=$(git -C "$REPO_DIR" log --format=%H --grep="^auto: ${PH}\b" -1)
          fi
          REVERTED=0
          # 只回退**还是 HEAD** 的那次卡提交:中间若已有人的/其它卡的新提交,硬回退会丢工作。
          if [ -n "${LAST:-}" ] && [ "${LAST}" != "$(git -C "$REPO_DIR" rev-parse HEAD)" ]; then
            log "revert refused: $PH commit $LAST is no longer HEAD (later commits exist), human decision needed"
          elif [ -n "${LAST:-}" ] \
               && git -C "$REPO_DIR" reset -q --hard "${LAST}^"; then
            REVERTED=1
            log "reverted auto-commit $LAST of $PH"
          fi
          if [ "$REVERTED" -eq 1 ]; then
            rm -f "${REPORT_DIR}/state/${PH}.done"
            MAXF="${PLAN_MAX_FAILS:-3}"
            FC=$(cat "${REPORT_DIR}/state/${PH}.failed.count" 2>/dev/null || echo 0)
            if [ "${FC:-0}" -ge "${MAXF:-3}" ]; then
              echo "phase $PH reverted/failed ${FC} times (>= ${MAXF}); auto-re-arming disabled" > "${REPORT_DIR}/state/.stalled"
              log "revert STALLED $PH (failed ${FC}x >= ${MAXF}); .stalled written"
            else
              rm -f "${REPORT_DIR}/state/${PH}.failed"
              log "revert re-armed $PH (failed marker cleared; fails=${FC}/${MAXF})"
            fi
          fi
        fi ;;
      retry|retry_with_hint)
        if [ "$DRY" -eq 0 ] && [ "$REARM_SIGNED" -ne 1 ] \
           && { [ "$ACT" = "retry_with_hint" ] || { ! grep -qxF "$PH" "${REPORT_DIR}/state/.approval-gate" 2>/dev/null && ! card_failed "$PH"; }; }; then
          touch "${REPORT_DIR}/state/${PH}.failed"
          printf 'gate-refused\n' > "${REPORT_DIR}/state/${PH}.failed.count"
          log "$ACT on $PH needs a signed re-arm: unsigned action.json archived"
          echo "action.json rejected (unsigned re-arm of $PH), archived to control/actions/"
          mv "${CONTROL_DIR}/action.json" "${CONTROL_DIR}/actions/${TS}-unsigned.json"
          [ -n "$HINT_TMP" ] && rm -f "$HINT_TMP"
        elif [ "$DRY" -eq 1 ]; then
          [ -n "$HINT_TMP" ] && rm -f "$HINT_TMP"
        else
          MAXF="${PLAN_MAX_FAILS:-3}"
          FC=$(cat "${REPORT_DIR}/state/${PH}.failed.count" 2>/dev/null || echo 0)
          if [ "${FC:-0}" -ge "${MAXF:-3}" ]; then
            echo "phase $PH failed ${FC} times (>= ${MAXF}); auto-re-arming disabled" > "${REPORT_DIR}/state/.stalled"
            log "$ACT STALLED $PH (failed ${FC}x >= ${MAXF}); .stalled written"
            [ -n "$HINT_TMP" ] && rm -f "$HINT_TMP"
          else
            rm -f "${REPORT_DIR}/state/${PH}.failed" "${REPORT_DIR}/state/${PH}.failed.count"
            # 消费了本轮诊断产出的裁决(action.json)后必须清掉诊断标记：
            # 否则卡再次失败时 .diagnosed 还在，dispatch 会判 stranded 跳过重诊断，
            # autoresolve 熔断(3次)形同虚设，卡永久卡在 awaiting diagnosis。
            [ "$REARM_SIGNED" -eq 1 ] && rm -f "${REPORT_DIR}/state/${PH}.diagnosed" "${REPORT_DIR}/state/${PH}.last-verdict.json"
            [ -n "$HINT_TMP" ] && mv -f "$HINT_TMP" "${REPORT_DIR}/state/${PH}.hint"
            log "$ACT armed for $PH (failed state cleared; fails=${FC}/${MAXF})"
          fi
          if [ -f "/tmp/omp_card_${PH}.md" ]; then
            card_promote "$PH"
            rm -f "/tmp/omp_card_${PH}.md"
          fi
        fi ;;
      split_card)
        if [ "$DRY" -eq 0 ] && [ "$REARM_SIGNED" -ne 1 ]; then
          log "split_card on $PH needs signature, refused"
          mv "${CONTROL_DIR}/action.json" "${CONTROL_DIR}/actions/${TS}-unsigned.json"
          [ -n "$SPLIT_TMP" ] && rm -f "$SPLIT_TMP"
        elif [ "$DRY" -eq 1 ]; then
          log "[dry] would split $PH"
          [ -n "$SPLIT_TMP" ] && rm -f "$SPLIT_TMP"
        else
          if [ -n "$SPLIT_TMP" ] && [ -f "$SPLIT_TMP" ]; then
            python3 - "$SPLIT_TMP" "${CONTROL_DIR}/phases" <<'PYS'
import json, os, re, sys
subs = json.load(open(sys.argv[1], encoding="utf-8"))
pdir = sys.argv[2]
for sub in subs:
    sp = str(sub.get("phase", "")).strip()
    cm = str(sub.get("card_md", "")).rstrip("\n") + "\n"
    if not re.match(r"^[0-9]{2}[a-z]?-.+", sp):
        raise ValueError(f"bad subcard phase {sp}")
    dst = os.path.join(pdir, sp + ".md")
    open(dst + ".tmp", "w", encoding="utf-8").write(cm)
    os.replace(dst + ".tmp", dst)
PYS
            if [ "$?" -eq 0 ]; then
              [ -f "${CONTROL_DIR}/phases/${PH}.md" ] && \
                mv -f "${CONTROL_DIR}/phases/${PH}.md" "${REPORT_DIR}/state/${PH}.split.md"
              rm -f "${REPORT_DIR}/state/${PH}.failed" "${REPORT_DIR}/state/${PH}.failed.count" "${REPORT_DIR}/state/${PH}.hint"
              log "split_card applied for $PH"
            else
              log "split_card write failed for $PH"
            fi
            rm -f "$SPLIT_TMP"
          fi
        fi ;;
      stop)
        if [ "$DRY" -eq 0 ] && [ "$REARM_SIGNED" -ne 1 ]; then
          log "stop needs a signature: unsigned action.json archived, cycle NOT stopped"
          echo "action.json rejected (unsigned stop), archived to control/actions/"
          mv "${CONTROL_DIR}/action.json" "${CONTROL_DIR}/actions/${TS}-unsigned.json"
        else
          [ "$DRY" -eq 1 ] || echo "stop $(date '+%F %T')" > "${REPORT_DIR}/state/.stop"
          log "stop requested (signed); next cycle aborts"
        fi ;;
    esac
    [ "$DRY" -eq 1 ] || [ ! -f "${CONTROL_DIR}/action.json" ] || \
      mv "${CONTROL_DIR}/action.json" "${CONTROL_DIR}/actions/${TS}-${ACT}-${PH}.json"
  fi
fi


if [ -f "${REPORT_DIR}/state/.stop" ]; then
  log "stop token present after action.json, aborting cycle"
  echo "stop requested; aborting (rm $REPORT_DIR/state/.stop to re-arm)"
  exit 0
fi

GATE_BASELINE_RC=0
if [ -n "${EVALS_CMD:-}" ]; then
  ( cd "$REPO_DIR" && timeout "$GATE_TIMEOUT" bash -c "$EVALS_CMD" \
      > "${REPORT_DIR}/logs/gate-baseline.log" 2>&1 )
  GATE_BASELINE_RC=$?
  if [ "$GATE_BASELINE_RC" -ne 0 ]; then
    log "gate baseline red (rc=$GATE_BASELINE_RC), holding queue (a phase red is caught later and rolled back)"
    printf 'baseline-red %s rc=%s head=%s\n' "$(date '+%F %T')" "$GATE_BASELINE_RC" \
      "$(git -C "$REPO_DIR" rev-parse --short HEAD)" > "${REPORT_DIR}/state/.gate-red"
    echo "gate baseline red, held (log: ${REPORT_DIR}/logs/gate-baseline.log)"
    exit 3
  fi
  [ -f "${REPORT_DIR}/state/.gate-red" ] && {
    rm -f "${REPORT_DIR}/state/.gate-red"
    log "gate baseline green again, hold cleared"
  }
fi

# ----------------------------------------------------------------------------
# 5. helpers
# ----------------------------------------------------------------------------
gate_run() { # $1=output log file; returns 0 green / 1 red
  ( cd "$REPO_DIR" && timeout "$GATE_TIMEOUT" bash -c "$EVALS_CMD" ) >"$1" 2>&1
  local rc=$?
  if [ -n "${ARCH_GUARD_CMD:-}" ] && [ "$rc" -eq 0 ]; then
    ( cd "$REPO_DIR" && timeout "$GATE_TIMEOUT" bash -c "$ARCH_GUARD_CMD" ) >>"$1" 2>&1
    rc=$?
  fi
  if [ -n "${GATE_SUMMARY_LINE:-}" ]; then
    grep -qF "$GATE_SUMMARY_LINE" "$1" || {
      echo "GATE: summary line '$GATE_SUMMARY_LINE' not found" >> "$1"; rc=1; }
  fi
  return $rc
}

fail_phase() { # $1=id $2=base $3=omp_rc $4=errs
  local id="$1" base="$2" omp_rc="$3" errs="$4"
  log "phase $id FAILED: $(printf '%s' "$errs" | grep -m1 . | cut -c1-160)"
  git -C "$REPO_DIR" add -A
  git -C "$REPO_DIR" diff --cached "$base" \
    > "${REPORT_DIR}/evidence/${id}.failed.diff" 2>/dev/null
  git -C "$REPO_DIR" status --porcelain \
    > "${REPORT_DIR}/evidence/${id}.failed.status" 2>/dev/null
  python3 - "$id" "$base" "$omp_rc" "$errs" "$REPO_DIR" <<'PY' \
    > "${REPORT_DIR}/state/${id}.failed.json"
import json, sys, datetime
iid, base, rc, errs, repo = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
try:
    head = json.load(open(f'{repo}/report/state/{iid}.failed.head'))
except Exception:
    head = '?'
log_tail = []
try:
    log_tail = open(f'{repo}/report/logs/{iid}.log', encoding='utf-8', errors='replace').read().splitlines()[-40:]
except Exception:
    pass
print(json.dumps({
  "id": iid, "base": base, "head": head,
  "omp_rc": int(rc or 0),
  "errors": [l for l in errs.splitlines() if l.strip()],
  "log_tail": log_tail,
  "ts": datetime.datetime.now().isoformat(timespec='seconds'),
}, ensure_ascii=False, indent=1))
PY
  git -C "$REPO_DIR" reset -q --hard "$base"
  git -C "$REPO_DIR" clean -fdq -e control -e report
  STILL=$(git -C "$REPO_DIR" status --porcelain)
  [ -n "$STILL" ] && log "CRITICAL: leftover after cleanup: $STILL"
  touch "${REPORT_DIR}/state/${id}.failed"
  local n; n=$(cat "${REPORT_DIR}/state/${id}.failed.count" 2>/dev/null)
  case "$n" in (''|*[!0-9]*) n=0 ;; esac
  echo $((n+1)) > "${REPORT_DIR}/state/${id}.failed.count"
  log "phase $id fail count now $((n+1))"
}

# ----------------------------------------------------------------------------
# 6. execute one phase
# ----------------------------------------------------------------------------
run_phase() { # $1=card path; returns 0 success
  local card="$1"
  local id base marker prompt log errs omp_rc
  id=$(basename "$card" .md)
  base=$(git -C "$REPO_DIR" rev-parse HEAD)
  log="${REPORT_DIR}/logs/${id}.log"
  local why rej
  if ! why=$(validate_card "$card"); then
    log "phase $id rejected: $why"
    rej="${REPORT_DIR}/logs/${id}.rejected.log"
    git -C "$REPO_DIR" reset -q --hard "$base"
    git -C "$REPO_DIR" clean -fdq -e control -e report
    mv "$card" "${REPORT_DIR}/state/${id}.rejected.md"
    printf '%s\n' "$why" > "$rej"
    touch "${REPORT_DIR}/state/${id}.failed"
    return 2
  fi
  marker=$(mktemp /tmp/omp-phase.XXXXXX)
  prompt=$(mktemp /tmp/omp-prompt.XXXXXX)

  {
    printf '[项目上下文] PROJECT_ID=%s | REPO_DIR=%s' "${PROJECT_ID}" "${REPO_DIR}"
    [ -n "${SPEC_FILE:-}" ] && printf ' | SPEC_FILE=%s' "${SPEC_FILE}"
    printf '\n'
    if [ -f "$SELF_DIR/prompt-header.txt" ]; then
      cat "$SELF_DIR/prompt-header.txt"
      echo
    else
      log "WARNING: prompt-header.txt not found, using raw card"
    fi
    cat "$card"
    if [ -s "${REPORT_DIR}/state/${id}.hint" ]; then
      echo
      echo "## 自动排障提示（对齐 Spec 约束，本轮请务必遵守）"
      cat "${REPORT_DIR}/state/${id}.hint"
    elif [ -s "${REPORT_DIR}/state/${id}.failed.json" ]; then
      python3 - "${REPORT_DIR}/state/${id}.failed.json" <<'PYH' 2>/dev/null || true
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    errs = [str(e).strip() for e in (d.get("errors") or []) if str(e).strip()]
    if errs:
        print("\n## 上轮失败摘要（避免重犯）")
        for e in errs[:8]:
            print("- " + e[:200])
except Exception:
    pass
PYH
    fi
  } > "$prompt"

  if [ "$DRY" -eq 1 ]; then
    log "[dry] would execute $id (base ${base:0:8})"
    rm -f "$marker" "$prompt"; return 0
  fi

  log "phase $id start (base ${base:0:8})"
  ( cd "$REPO_DIR" \
      && timeout -k 60 "$OMP_TIMEOUT" "$OMP_BIN" --cwd "$REPO_DIR" \
         -p "$(cat "$prompt")" </dev/null > "$log" 2>&1 )
  omp_rc=$?
  log "omp rc=$omp_rc (124/143=timeout; verdict from gates below)"

  errs=""
  local gstat
  gate_run "${REPORT_DIR}/logs/${id}.gate.log"; gstat=$?
  [ "$gstat" -eq 0 ] || errs="门禁红, 见 report/logs/${id}.gate.log"

  local ev="${REPORT_DIR}/evidence/${id}.md"
  if card_gate_only "$card"; then
    [ "$omp_rc" -eq 0 ] || errs="纯门禁卡要求 omp rc=0, 实际 rc=$omp_rc"
  elif card_evidence_from_omp "$card" && [ "$omp_rc" -eq 0 ]; then
    log "phase $id: evidence supplied by omp (rc=0), no worktree artifact expected"
  elif [ ! -s "$ev" ]; then
    errs="${errs}${errs:+$NEWLINE}证据缺失: report/evidence/${id}.md"
  elif [ ! "$ev" -nt "$marker" ]; then
    errs="${errs}${errs:+$NEWLINE}证据非本轮产出(过期): ${ev}"
  fi

  # 清掉运行时产生的未跟踪宿主缓存目录，不让它们被误判为越权改动或带进提交
  git -C "$REPO_DIR" clean -fdq -- .agnes .box-agent .pytest_cache 2>/dev/null || true
  local spec changed viol
  spec=$(allow_parse "$card") || spec='{"allow":[],"globs":[],"protect":[]}'
  viol=$(allow_violations "$REPO_DIR" "$base" "$spec")
  changed="${viol#*$NEWLINE}"
  viol=$(printf '%s\n' "$viol" | sed -n '1p')
  [ -n "$viol" ] && errs="${errs}${errs:+$NEWLINE}越权改动:
$(printf '%s' "$viol" | grep .)"

  if [ -z "$changed" ]; then
    # 纯取证卡(允许改动 = 单独的 report/evidence/<id>.md)的产物就是证据文件本身:
    # 它已在忽略目录里,永远不会有工作区变化,判"零改动"等于把正确的卡记成失败。
    # 判据看"本卡允许改的证据文件是否就是本卡那份",不看 JSON 的逗号写法:卡面写
    # `- report/evidence/<id>.md` 会被解析成裸词,再拿 `"report/...` 去匹配永远不中。
    if printf '%s' "$spec" | grep -qF "report/evidence/${id}.md" \
       && [ -s "$ev" ] && [ "$ev" -nt "$marker" ] && [ -z "$errs" ]; then
      log "phase $id: evidence-only card, evidence ${ev} produced this round, no code change"
    elif card_evidence_from_omp "$card" && [ -z "$errs" ]; then
      log "phase $id: evidence-only card (card declares it may), no code change required"
    elif card_is_ownership "$card"; then
      found=0
      for t in $(ownership_tokens "$card"); do
        [ -z "$(git -C "$REPO_DIR" log --all -S"$t" --format=%h)" ] && found=1
      done
      [ "$found" -eq 1 ] && log "phase $id: ownership claim, no code change" \
        || errs="${errs}${errs:+$NEWLINE}零改动: 署名卡未写入任何新署名"
    else
      errs="${errs}${errs:+$NEWLINE}零改动: omp 未产生任何工作区变化"
    fi
  fi

  rm -f "$marker"

  if [ -n "$errs" ]; then
    git -C "$REPO_DIR" rev-parse HEAD > "${REPORT_DIR}/state/${id}.failed.head"
    fail_phase "$id" "$base" "$omp_rc" "$errs"
    rm -f "${REPORT_DIR}/state/${id}.failed.head"
    rm -f "$prompt"
    return 1
  fi

  local head_now changed_cnt
  head_now=$(git -C "$REPO_DIR" rev-parse HEAD)
  if [ "$head_now" != "$base" ]; then
    log "$id: omp self-committed, soft-resetting to $base"
    git -C "$REPO_DIR" reset -q --soft "$base"
  fi
  changed_cnt=$(printf '%s\n' "$changed" | grep -c . || echo 0)
  git -C "$REPO_DIR" add -A
  if [ -z "$(git -C "$REPO_DIR" status --porcelain)" ]; then
    mkdir -p "${REPORT_DIR}/evidence/${id}"
    cp "${REPORT_DIR}/evidence/${id}.md" "${REPORT_DIR}/evidence/${id}/PASS.md" 2>/dev/null || true
    cp "${REPORT_DIR}/logs/${id}.gate.log" "${REPORT_DIR}/evidence/${id}/gate.log" 2>/dev/null || true
    printf '%s\t%s\t%s\tno-code\n' "$(date '+%F %T')" "$id" "$base" \
      >> "${REPORT_DIR}/state/commits.tsv"
    touch "${REPORT_DIR}/state/${id}.done"
    rm -f "${REPORT_DIR}/state/${id}.failed.count" "${REPORT_DIR}/state/${id}.hint"
    log "$id PASS (no code change; evidence ${REPORT_DIR}/evidence/${id}/PASS.md)"
    if [ "$DRY" -eq 0 ] && [ -f "$SELF_DIR/engine/omp_alert.py" ]; then
      timeout 15 python3 "$SELF_DIR/engine/omp_alert.py" "$CONFIG" --pass "$id" "no-code" "$changed_cnt" >> "$RUNNER_LOG" 2>&1 || true
    fi
    rm -f "$prompt"
    return 0
  fi
  if git -C "$REPO_DIR" commit -q -m "auto: $id"; then
    local sha
    sha=$(git -C "$REPO_DIR" rev-parse --short HEAD)
    touch "${REPORT_DIR}/state/${id}.done"
    rm -f "${REPORT_DIR}/state/${id}.failed.count" "${REPORT_DIR}/state/${id}.hint"
    log "$id PASS -> $sha"
    if [ "$DRY" -eq 0 ] && [ -f "$SELF_DIR/engine/omp_alert.py" ]; then
      timeout 15 python3 "$SELF_DIR/engine/omp_alert.py" "$CONFIG" --pass "$id" "$sha" "$changed_cnt" >> "$RUNNER_LOG" 2>&1 || true
    fi
  else
    fail_phase "$id" "$base" "$omp_rc" "git commit 失败"
    rm -f "$prompt"
    return 1
  fi
  rm -f "$prompt"
  return 0
}

# ----------------------------------------------------------------------------
# 6b. 收尾判据(统一):账本必须自证——无未覆盖条目 + spec_sha256 与当前说明书一致 +
#     verified。`.planner-done` 只是陈旧标记:规划器被拒/中断时它不会自己消失,曾经
#     因此写出过假 .complete。凡写 .complete 的地方(8b/8c/规划器)都必须过这道门。
# ----------------------------------------------------------------------------
COV_CMD="${COV_CMD:-python3 ${SELF_DIR}/engine/omp_plan_next.py}"
# 账本在 report/state(已忽略)里:收尾判定每轮重写它,写进 docs/ 会让 runner 自己
# 把工作树弄脏,下一个 tick 的 preflight 就 FATAL dirty worktree。
COVERAGE_LEDGER="${REPORT_DIR}/state/spec-coverage.json"
spec_verified() {
  [ -n "${SPEC_FILE:-}" ] && [ -f "${SPEC_FILE}" ] || return 1
  timeout 300 bash -c "$COV_CMD \"$CONFIG\" --check-coverage" >> "${REPORT_DIR}/logs/runner.log" 2>&1 || true
  python3 "${SELF_DIR}/engine/omp_coverage_gate.py" "${COVERAGE_LEDGER}" "${SPEC_FILE}"
}

# ----------------------------------------------------------------------------
# 7. planner hook
# ----------------------------------------------------------------------------
if [ "${DRY}" -eq 0 ] && [ -n "${SPEC_FILE:-}" ] && [ -f "${SPEC_FILE}" ] \
   && [ ! -f "${REPORT_DIR}/state/.complete" ] \
   && [ ! -f "${REPORT_DIR}/state/.stop" ] \
   && [ ! -f "${REPORT_DIR}/state/.stalled" ] \
   && [ ! -f "${REPORT_DIR}/state/.planner-off" ]; then
  PENDING=0
  for card in "${CONTROL_DIR}"/phases/*.md; do
    [ -f "$card" ] || continue
    PID_=$(basename "$card" .md)
    [ -f "${REPORT_DIR}/state/${PID_}.done" ] && continue
    [ -f "${REPORT_DIR}/state/${PID_}.failed" ] && continue
    PENDING=1
    break
  done
  if [ "$PENDING" -eq 0 ]; then
   while :; do
    PLAN_ERR="${REPORT_DIR}/state/.plan-err"
    if [ -f "${PLAN_ERR}" ] && [ -n "$(find "${PLAN_ERR}" -mmin -30 2>/dev/null)" ]; then
      log "planner backoff active (error <30min ago), skip planner this cycle"
      break
    fi
    if [ -z "${PLAN_CMD:-}" ]; then
      log "SPEC_FILE set but PLAN_CMD missing, planner skipped"
      touch "${REPORT_DIR}/state/.planner-off"
      break
    fi
    log "no pending card, invoking planner: ${PLAN_CMD}"
    if ! timeout 1500 bash -c "$PLAN_CMD \"$CONFIG\"" >> "${REPORT_DIR}/logs/runner.log" 2>&1; then
      # 规划器自己可能把"这条发不出来"的原因写进 .plan-last.json(依赖未满足等)
      log "planner invocation failed, backoff active for 30min"
      break
    fi
    rm -f "${PLAN_ERR}"

    # --- 续建裁决：写下来的卡全过了，但说明书是否交付完成要分开判断 -------------
    # 判据(确定性优先)：coverage 无未覆盖条目才算交付完。账本自证(spec_sha256 +
    # cover_sig 一致 + verified)，否则先让续建规划器重新对账——账本绝不能比现状跑得快。
    if grep -q '"done": *true' "${REPORT_DIR}/state/.plan-last.json" 2>/dev/null; then
      if spec_verified; then
        touch "${REPORT_DIR}/state/.planner-done" "${REPORT_DIR}/state/.planner-verified"
        log "verified: every spec item is covered by a done card -> .planner-done"
        break
      fi
      GAP=$(python3 "${SELF_DIR}/engine/omp_backlog.py" "$CONFIG" --gap 2>/dev/null | head -1)
      [ -n "$GAP" ] && log "spec gap: $GAP"
      if [ -z "${NEXT_CMD:-}" ]; then
        # 没有续建规划器 = 只能说"写下来的卡跑完了"，不能说"说明书交付完了"。
        # 不写 .complete，每轮来重算账本；人要收工就 rm/re-touch 哨兵自己决定。
        log "no NEXT_CMD: backlog drained but spec coverage unverified, cannot continue"
        touch "${PLAN_ERR}"
        break
      fi
      log "backlog drained but spec not verified complete, invoking continuation planner: ${NEXT_CMD}"
      if ! timeout 1800 bash -c "$NEXT_CMD \"$CONFIG\"" >> "${REPORT_DIR}/logs/runner.log" 2>&1; then
        log "continuation planner failed, backoff active for 30min"
        touch "${PLAN_ERR}"
        break
      fi
      if grep -q '"status": *"reject"' "${REPORT_DIR}/state/.plan-next.json" 2>/dev/null; then
        log "continuation planner refused: $(python3 -c 'import json,sys;print(str(json.load(open(sys.argv[1],encoding="utf-8")).get("reason",""))[:200])' "${REPORT_DIR}/state/.plan-next.json" 2>/dev/null)"
        touch "${PLAN_ERR}"
        break
      fi
      if grep -q '"status": *"done"' "${REPORT_DIR}/state/.plan-next.json" 2>/dev/null; then
        # 规划器写完 .plan-next.json 才落 .planner-claim-done,但同名旧文件会让 grep 抢先
        # 命中上一轮的结论:以提案文件为准,再现场复核一次账本。
        if [ -f "${REPORT_DIR}/state/.planner-claim-done" ] && spec_verified; then
          touch "${REPORT_DIR}/state/.planner-done" "${REPORT_DIR}/state/.planner-verified"
          log "continuation planner delivered the spec and the ledger agrees -> .planner-done"
        else
          log "continuation planner reported done but coverage disagrees: keep planning"
          rm -f "${REPORT_DIR}/state/.planner-claim-done" "${REPORT_DIR}/state/.planner-done"
          touch "${PLAN_ERR}"
        fi
        break
      fi
      if grep -q '"status": *"cards"' "${REPORT_DIR}/state/.plan-next.json" 2>/dev/null; then
        # 新卡已进 backlog：把第一批里**已可执行**的那张写进 control/phases/。
        # 取不出来说明这批卡依赖未满足，别原地空转。
        if ! timeout 1500 bash -c "$PLAN_CMD \"$CONFIG\"" >> "${REPORT_DIR}/logs/runner.log" 2>&1 \
           || ! backlog_card_ready; then
          log "continuation cards not runnable yet (deps pending), backoff"
          touch "${PLAN_ERR}"
          break
        fi
        PHN=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("next_phase",""))' "${REPORT_DIR}/state/.plan-last.json")
        RAW=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("card_md",""))' "${REPORT_DIR}/state/.plan-last.json")
        card_promote "$PHN" "$RAW" && log "promoted continuation card $PHN"
        break
      fi
      log "continuation planner output unreadable, backoff"
      touch "${PLAN_ERR}"
      break
    fi

    if ! draft_ingest; then
      log "planner produced no new draft, queue stays empty this cycle"
      touch "${PLAN_ERR}"
      break
    fi
    if [ "${CARDS_FROM_BACKLOG:-0}" -eq 1 ] && backlog_card_ready; then
      PHN=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("next_phase",""))' \
        "${REPORT_DIR}/state/.plan-last.json")
      RAW=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("card_md",""))' \
        "${REPORT_DIR}/state/.plan-last.json")
      card_promote "$PHN" "$RAW" && log "promoted backlog card $PHN"
    fi
    [ -f "${CONTROL_DIR}/action.json" ] && break
    [ -n "$(ls "${CONTROL_DIR}"/phases/*.md 2>/dev/null)" ] && break
   done
  fi
fi

# ----------------------------------------------------------------------------
# 8. iterate cards in lexicographic order
# ----------------------------------------------------------------------------
PHASES_RUN=0 PHASES_OK=0 PHASES_FAIL=0
for card in $(ls "${CONTROL_DIR}"/phases/*.md 2>/dev/null | sort); do
  [ -f "$card" ] || continue
  ID=$(basename "$card" .md)
  [ -f "${REPORT_DIR}/state/${ID}.done" ] && { log "$ID done, skip"; continue; }
  [ -f "${REPORT_DIR}/state/${ID}.failed" ] && { log "$ID failed, awaiting diagnosis, skip"; continue; }
  # 依赖门（独立于 planner）：backlog 有依赖但手工放进 control/phases 的卡同样要等。
  WAIT=$(python3 "$SELF_DIR/engine/omp_backlog.py" "$CONFIG" --waiting "$ID" 2>/dev/null)
  if [ -n "$WAIT" ]; then log "$ID waits on $WAIT, skip"; continue; fi
  PHASES_RUN=$((PHASES_RUN+1))
  run_phase "$card"; RC_PHASE=$?
  case "$RC_PHASE" in
    0) PHASES_OK=$((PHASES_OK+1)) ;;
    2) log "$ID rejected (card invalid), queue continues" ;;
    *) PHASES_FAIL=$((PHASES_FAIL+1))
       log "fail-fast: stopping cycle after $ID"
       break ;;
  esac
done

# ----------------------------------------------------------------------------
# 8b. completion sentinel
# ----------------------------------------------------------------------------
if [ "$DRY" -eq 0 ] && [ -n "${SPEC_FILE:-}" ] \
   && [ ! -f "${REPORT_DIR}/state/.complete" ] \
   && [ ! -f "${REPORT_DIR}/state/.stop" ] \
   && [ -f "${REPORT_DIR}/state/.planner-done" ]; then
  if [ -f "${REPORT_DIR}/state/.planner-claim-done" ] && ! spec_verified; then
    # 规划器自称"说明书都交付了",账本不认账:不是收工,是"还缺卡"。清掉提案并把
    # 续建规划器请回来,否则 8c 只在有 .failed 时才转规划器,而一排 done 卡没有。
    rm -f "${REPORT_DIR}/state/.planner-claim-done" "${REPORT_DIR}/state/.planner-done"
    log "planner claimed done but spec coverage disagrees: asking the continuation planner again"
    if [ -n "${NEXT_CMD:-}" ]; then
      timeout 1800 bash -c "$NEXT_CMD \"$CONFIG\"" >> "${REPORT_DIR}/logs/runner.log" 2>&1 \
        && log "continuation planner: $(head -c 200 "${REPORT_DIR}/state/.plan-next.json" 2>/dev/null)" \
        || { log "continuation planner failed, backoff active for 30min"; touch "${PLAN_ERR}"; }
    else
      touch "${PLAN_ERR}"
    fi
  fi
  ALLDONE=1
  for card in "${CONTROL_DIR}"/phases/*.md; do
    [ -f "$card" ] || continue
    ID=$(basename "$card" .md)
    [ -f "${REPORT_DIR}/state/${ID}.done" ] || ALLDONE=0
  done
  if [ "$ALLDONE" -eq 1 ] && ! spec_verified; then
    log "8b: every card passed but spec coverage unverified -> no .complete (8c/planner must close the spec)"
    rm -f "${REPORT_DIR}/state/.planner-done"
  elif [ "$ALLDONE" -eq 1 ]; then
    echo "planner done and every card passed, sentinel written $(date '+%F %T')" \
      > "${REPORT_DIR}/state/.complete"
    log "planner done + every card passed -> .complete (rm it + add a card to resume)"
    if [ -f "$SELF_DIR/engine/omp_alert.py" ]; then
      timeout 15 python3 "$SELF_DIR/engine/omp_alert.py" "$CONFIG" >> "$RUNNER_LOG" 2>&1 || true
    fi
  fi
fi

# ----------------------------------------------------------------------------
# 8c. backlog drain: every item .done but a .failed card is still on disk
#     (a SPLIT_CARD leaves the parent .failed and adds subcards with NEW ids,
#      so 8b's "every phase in control/phases has .done" is false forever and
#      nothing after the split could ever run). Diagnose anything undiagnosed,
#      then run the live source's own completion predicate.
# ----------------------------------------------------------------------------
if [ "$DRY" -eq 0 ] && [ -f "${REPORT_DIR}/state/.planner-done" ] \
   && [ ! -f "${REPORT_DIR}/state/.complete" ] && [ ! -f "${REPORT_DIR}/state/.stop" ]; then
  UNDIAGNOSED=""
  for f in "${REPORT_DIR}"/state/*.failed; do
    [ -f "$f" ] || continue
    ID=$(basename "$f" .failed)
    [ -f "${REPORT_DIR}/state/${ID}.done" ] && continue
    [ -f "${REPORT_DIR}/state/${ID}.rejected.md" ] && continue
    [ -f "${REPORT_DIR}/state/${ID}.diagnosed" ] && [ "${REPORT_DIR}/state/${ID}.diagnosed" -nt "$f" ] && continue
    UNDIAGNOSED="${UNDIAGNOSED}${UNDIAGNOSED:+,}${ID}"
  done
  [ -n "$UNDIAGNOSED" ] && timeout 900 bash -c "$PLAN_CMD \"$CONFIG\"" >> "$RUNNER_LOG" 2>&1
  if ! spec_verified; then
    # 卡全 done、账本不认账：写 .complete 就是假收工。把续建规划器请回来一轮,
    # 规划器写下的结论也不能直接采信——它回来后再 audit 一次才允许落哨兵。
    log "backlog drained but spec coverage unverified: not writing .complete"
    if [ -n "${NEXT_CMD:-}" ]; then
      timeout 1800 bash -c "$NEXT_CMD \"$CONFIG\"" >> "${REPORT_DIR}/logs/runner.log" 2>&1 \
        && log "continuation planner: $(head -c 200 "${REPORT_DIR}/state/.plan-next.json" 2>/dev/null)" \
        || { log "continuation planner failed, backoff active for 30min"; touch "${PLAN_ERR}"; }
    else
      touch "${PLAN_ERR}"
    fi
  fi
  if spec_verified; then
    echo "spec verified after drain, sentinel written $(date '+%F %T')" \
      > "${REPORT_DIR}/state/.complete"
    log "backlog drained -> .complete (every backlog item has .done)"
    if [ -f "$SELF_DIR/engine/omp_alert.py" ]; then
      timeout 15 python3 "$SELF_DIR/engine/omp_alert.py" "$CONFIG" >> "$RUNNER_LOG" 2>&1 || true
    fi
  fi
fi

# ----------------------------------------------------------------------------
# 9. summary
# ----------------------------------------------------------------------------
log "--- cycle end: run=$PHASES_RUN ok=$PHASES_OK fail=$PHASES_FAIL ---"
echo "cycle complete: run=$PHASES_RUN ok=$PHASES_OK fail=$PHASES_FAIL (log: $RUNNER_LOG)"
[ "$PHASES_FAIL" -eq 0 ] || exit 1
exit 0
