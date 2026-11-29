#!/usr/bin/env python3
"""OMP dispatch (MaxKB-free, Spec-aligned 4-tier auto-resolver on NAS :8317).
Usage: omp_dispatch.py <config.env> [--once] [--phase ID] [--dry]
"""
from __future__ import annotations
import datetime
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import omp_llm
try:
    import omp_alert as alert
except Exception:
    alert = None

MAX_AUTO_RESOLVE = 3
PROTECTED_EXACT = {"run_tests.py", ".gitignore", "run-phases.sh"}
PROTECTED_PREFIXES = ("tests/", "control/", "report/", "docs/", ".git/")
PROTECTED_SUFFIXES = ("security.py",)
TRANSIENT_PATTERNS = (
    r"HTTP Error 429",
    r"Too Many Requests",
    r"HTTP Error 50[234]",
    r"Service Unavailable",
    r"Bad Gateway",
    r"Gateway Timeout",
    r"ReadTimeoutError|timed out|ETIMEDOUT|ECONNRESET|Connection reset by peer",
    r"三方请求失败",
)

CONTRACT = """
## 诊断与自动排障输出契约
请只输出合法 JSON（不要 Markdown 代码围栏之外的解释），结构如下：
{
  "verdict": "RETRY|RETRY_WITH_HINT|WIDEN_CARD|SPLIT_CARD|REVERT|STOP",
  "phase": "<阶段id>",
  "root_cause": "用一句话说明失败根因（须贴合现场日志与Spec）",
  "evidence": "必须逐字复制自上方原始日志/diff/status/json中的一段连续文本",
  "hint": "当 verdict=RETRY_WITH_HINT 时填写：给下一轮 OMP 的明确修正指示（基于架构说明书与接口契约）",
  "widen_paths": ["当 verdict=WIDEN_CARD 时填写：需要追加进 # 允许改动 的仓库相对路径"],
  "subcards": [
    {"phase": "<阶段id>a-<子名>", "title": "子卡标题", "depends": [], "card": "完整五段式阶段卡 Markdown"}
  ]
}

裁决规则（请严格按 Spec 对齐原则裁决，避免无脑 STOP 阻塞无人值守）：
0. 本系统的目标是「无人看守跑完整本任务书」。STOP 会让用户的项目永久停在原地，
   所以 STOP 不是"更安全"的选择，而是代价最高的选择；只有当下面第 6 条全部命中时才能用。
   若你还有任何一条能自行推进的路（限范围/换文件/调顺序/先走最小实现再补齐），优先选它。
1. RETRY：明确属于瞬时网络抖动/5xx/超时/锁冲突，且不需要改卡或给额外提示。
2. RETRY_WITH_HINT：门禁/测试失败或越权改动源于 OMP 理解偏差、漏改/误改文件、或未按 Spec/契约实现；当问题可以通过在卡末尾追加一条清晰指导（例如要求不要创建/修改白名单外文件、将辅助逻辑内联到允许文件内、或按契约修正字段）解决时，选此项并给出具体 hint。
3. WIDEN_CARD：如果阶段卡功能按 Spec 与 API_CONTRACT 确实需要合理修改某个共享模块（例如 db.py / config.py / errors.ts / 新建子组件），而原卡 `# 允许改动` 漏列了该文件，且该文件不属于受保护禁区（tests/、run_tests.py、docs/、control/、report/、.gitignore、security.py），选此项并在 widen_paths 列出路径。
4. SPLIT_CARD：仅当单卡范围过大导致超时（omp_rc=124/143）或强耦合无法一次过门禁时使用，拆分为 2~3 张满足五段式与 `^[0-9]{2}[a-z]?-.+` 命名的子卡（严禁触碰受保护路径）。
   子卡编号必须沿用父卡的两位前缀：父卡 `08-deploy-mode-ab` 的子卡可以是 `08a-...`、`08b-...`，
   用 `08a` 这种「编号+x」形式会让依赖别名的重命名出现循环依赖并被拒绝。
5. REVERT：需回滚最近一次 `auto: <phase>` 提交再处理（罕见，仅当已提交坏变更阻断基线时使用）。
6. STOP：仅以下情况必须 STOP：
   - 卡或 Spec 要求弱化受保护文件（tests/、run_tests.py、security.py 的鉴权/租户校验），且没有任何不改门禁的可行实现；
   - 需要系统级权限（sudo/端口/既有数据库删除）或密钥，且 Spec 与日志都没有给出可用的既有资源；
   - 你能给出的每条推进路线都会被上面两条之一否决（在 root_cause 里逐条说明为什么）。
   若只是「根因不明确」「试过几次没成功」「实现比较难」，不许 STOP：给出最可能的那条路，附上 hint。
注意：所有裁决的 evidence 必须逐字出现在上方输入材料中，否则护栏会强制转为 STOP。
"""


def load_env(path: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in open(path, encoding="utf-8").readlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        v = re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
            lambda m: env.get(m.group(1) or m.group(2), os.environ.get(m.group(1) or m.group(2), "")),
            v,
        )
        env[k.strip()] = v
    return env


def read_if(path: str, max_bytes: int = 60000, keep_head: bool = False) -> str:
    if not path or not os.path.exists(path):
        return ""
    try:
        data = open(path, "rb").read()
        if len(data) > max_bytes:
            data = data[:max_bytes] if keep_head else data[-max_bytes:]
        return data.decode("utf-8", errors="replace")
    except Exception:
        return ""


def evidence_pool(report_dir: str, pid: str) -> str:
    pool = []
    for rel in ("logs/gates.log", f"logs/{pid}.log", f"logs/{pid}.gate.log", f"evidence/{pid}.failed.diff", f"evidence/{pid}.failed.status", f"state/{pid}.failed.json"):
        txt = read_if(os.path.join(report_dir, rel), 120000)
        pool.append(txt)
        if rel.endswith(".failed.json") and txt.strip():
            try:
                errs = json.loads(txt).get("errors") or []
                if isinstance(errs, list) and errs:
                    pool.append("\n".join(str(x) for x in errs))
            except Exception:
                pass
    for fn in sorted(os.listdir(report_dir)) if os.path.isdir(report_dir) else []:
        if fn.endswith((".failed.json", ".failed.diff", ".failed.status")):
            pool.append(read_if(os.path.join(report_dir, fn), 60000))
    return "\n".join(pool)


def evidence_matches(ev: str, pool: str) -> bool:
    ev = (ev or "").strip()
    if not ev:
        return False
    if ev in pool:
        return True
    nev = re.sub(r"\s+", " ", ev)
    npool = re.sub(r"\s+", " ", pool)
    if len(nev) >= 6 and nev in npool:
        return True
    # 容错：去掉 JSON 转义/反引号/标点差异，避免模型轻微概括或转义被护栏误杀为 STOP
    clean_ev = nev.replace('\\n', ' ').replace('\\"', '"').replace("`", "")
    clean_pool = npool.replace('\\n', ' ').replace('\\"', '"').replace("`", "")
    if len(clean_ev) >= 6 and clean_ev in clean_pool:
        return True
    for clause in re.split(r"[\n;；。|]+", clean_ev):
        c = clause.strip()
        if len(c) >= 10 and c in clean_pool:
            return True
    ascii_toks = re.findall(r"[A-Za-z0-9_./:-]{3,}", clean_ev)
    zh_toks = [c[i:i + 2] for c in re.findall(r"[\u4e00-\u9fff]{2,}", clean_ev) for i in range(len(c) - 1)]
    tokens = ascii_toks + zh_toks
    if len(tokens) >= 2:
        hits = sum(1 for t in tokens if t in clean_pool)
        ascii_ok = (not ascii_toks) or any(t in clean_pool for t in ascii_toks)
        if ascii_ok and hits >= 2 and (hits / len(tokens) >= 0.40):
            return True
    return False


def is_protected_path(p: str) -> bool:
    p = p.strip().lstrip("./")
    if not p or p.startswith(("/", "..")) or "/../" in p:
        return True
    if p in PROTECTED_EXACT:
        return True
    if any(p == pref.rstrip("/") or p.startswith(pref) for pref in PROTECTED_PREFIXES):
        return True
    if any(p.endswith(suf) for suf in PROTECTED_SUFFIXES):
        return True
    return False


def validate_subcard_text(pid: str, card_text: str) -> str | None:
    if not re.match(r"^[0-9]{2}[a-z]?-.+", pid):
        return f"invalid subcard phase id {pid!r}"
    for sec in ("目标", "允许改动", "必须遵守", "完成证据", "禁止"):
        if not re.search(r"^#+ ?" + sec + r"[ \t]*$", card_text or "", re.M):
            return f"subcard {pid} missing section {sec}"
    m = re.search(r"^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)", card_text, re.S | re.M)
    sec_body = (m.group(1) if m else "").strip()
    if not sec_body:
        return f"subcard {pid} empty 允许改动"
    for tok in re.findall(r"[.\w/*][\w./*?\[\]-]*", sec_body):
        tok = re.split(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]", tok)[0].rstrip("/")
        if ("." in tok or "/" in tok) and is_protected_path(tok):
            return f"subcard {pid} grants protected path {tok}"
    return None


def load_approve_key(cfg: dict) -> bytes | None:
    path = cfg.get("OMP_APPROVE_KEY_FILE") or os.path.expanduser("~/.omp-approve.key")
    if not os.path.exists(path):
        return None
    try:
        k = bytes.fromhex(open(path, encoding="ascii").read().strip())
        return k if len(k) == 32 else None
    except Exception:
        return None


def sign_action(key: bytes, ts: str, phase: str, bound_text: str, kind: str) -> str:
    digest = hashlib.sha256(bound_text.encode("utf-8")).hexdigest()
    return hmac.new(key, f"{kind}\n{ts}\n{phase}\n{digest}".encode("utf-8"), hashlib.sha256).hexdigest()


def widen_card_text(card_text: str, add_paths: list[str], phase: str) -> tuple[str, bool]:
    m = re.search(r"(^#+ 允许改动[ \t]*\n)(.*?)(?=^#+ |\Z)", card_text, re.S | re.M)
    if not m:
        return card_text, False
    body = m.group(2)
    existing = set(re.findall(r"[.\w/*][\w./*?\[\]-]*", body))
    to_add = [p for p in add_paths if p not in existing]
    if not to_add:
        return card_text, False
    add_block = "".join(f"{p}（按 Spec 对齐自动增补：{phase} 所需联动文件）\n" for p in to_add)
    new_body = body.rstrip("\n") + "\n" + add_block
    return card_text[: m.start(2)] + new_body + card_text[m.end(2) :], True


def append_hint_to_card(card_text: str, hint: str) -> str:
    marker = "## 自动排障提示（对齐 Spec 约束，下一轮请务必遵守）"
    cleaned = re.sub(r"\n*" + re.escape(marker) + r".*\Z", "", card_text, flags=re.S).rstrip()
    return cleaned + f"\n\n{marker}\n- {hint.strip()}\n"


def recall_hits(stdout: str, rc: int) -> str:
    """Return recall body only when it carries real memories. omp_memory.py 的
    MEM-RECALL-EMPTY / "(no memories yet)" 是失败或空结果的哨兵，当成历史经验喂给
    诊断模型会诱发伪造 root_cause（卡 39 即被据此误判 RETRY）。"""
    if rc != 0 or "MEM-RECALL-EMPTY" in stdout:
        return ""
    head, sep, body = stdout.partition("\n")
    if not sep or "(no memories yet)" in body or not body.strip():
        return ""
    return stdout.strip()


def repair_mojibake(text: str) -> str:
    """latin-1 误解码（'Tier-1 ç¡®å®\\x9aå®\\x9a'）可逆还原；上游已把非 ASCII 压成 '?'
    （'Tier-1 ????…'）则字节已丢，无法复原，原样返回。"""
    if "?" not in text and not any("\x80" <= c <= "\xff" for c in text):
        return text
    try:
        fixed = text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text
    return fixed if sum(1 for c in fixed if "\u4e00" <= c <= "\u9fff") > sum(1 for c in text if "\u4e00" <= c <= "\u9fff") else text


def append_note_to_card(card_text: str, note: str) -> str:
    marker = "## 人工裁决提示（人工在看板上写入，约束自动排障，请下一轮遵守）"
    cleaned = re.sub(r"\n*" + re.escape(marker) + r".*\Z", "", card_text, flags=re.S).rstrip()
    return cleaned + f"\n\n{marker}\n- {note.strip()}\n"


def reap_orphan_split(repo: str, state_dir: str) -> list[str]:
    """SPLIT_CARD 的父卡永远不会 .done；它的子卡被人工删掉/改名后，backlog 就卡在
    "父卡 .failed 等诊断、诊断又被 .diagnosed 跳过"的死角。这里把「已诊断、但在
    backlog 里既不在也不剩任何子卡」的父卡恢复成待诊断，让它下一轮被重新裁决。"""
    bpath = os.path.join(repo, "docs", "omp-backlog.json")
    if not os.path.exists(bpath):
        return []
    try:
        phases = [str(it.get("phase", "")) for it in (json.load(open(bpath, encoding="utf-8")).get("items") or [])]
    except Exception:
        return []
    present = set(phases)
    out = []
    for fn in sorted(os.listdir(state_dir)):
        if not fn.endswith(".diagnosed"):
            continue
        ph = fn[: -len(".diagnosed")]
        if ph in present or not os.path.exists(os.path.join(state_dir, ph + ".failed")):
            continue
        if any(p != ph and p.startswith(ph) for p in phases):
            continue
        os.remove(os.path.join(state_dir, fn))
        out.append(ph)
    return out


def un_diagnose(state_dir: str, pid: str) -> None:
    """让本卡重新进入「待诊断」：删 .diagnosed 和 .failed 里的瞬时行。
    两处都必须动，否则 cycle 的 plan 写 BACKLOG-BLOCKED、dispatch 又跳过 .diagnosed，
    卡就永久停在那里（这个状态过去只在人工 rm 时被解开）。"""
    for suf in (".diagnosed", ".last-verdict.json", ".failed"):
        p = os.path.join(state_dir, pid + suf)
        if os.path.exists(p):
            os.remove(p)
    fj = os.path.join(state_dir, pid + ".failed.json")
    if os.path.exists(fj):
        try:
            d = json.load(open(fj, encoding="utf-8"))
        except Exception:
            return
        kept = [e for e in (d.get("errors") or []) if not detect_transient_failure("", str(e))]
        d["errors"] = kept or ["[TRANSIENT] 本卡失败仅为瞬时故障, 已被 dispatch 就地去重并自动重排"]
        tmp = fj + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, fj)


def human_note(state_dir: str, pid: str) -> str:
    p = os.path.join(state_dir, pid + ".human")
    return read_if(p, 4000).strip()


def detect_transient_failure(fj_txt: str, log_txt: str) -> str | None:
    try:
        errs = json.loads(fj_txt).get("errors", []) if fj_txt.strip() else []
    except Exception:
        errs = []
    joined_errs = " ".join(errs)
    if any(bad in joined_errs for bad in ("越权", "禁改", "门禁", "证据", "空改动")):
        return None
    # 忽略 OMP 启动期非致命 Warning，避免将 Hindsight recall 超时误判为瞬时断网
    filtered_log = "\n".join(
        line for line in log_txt.splitlines()
        if "Memory recall failed" not in line and "MCP server" not in line
    )
    for pat in TRANSIENT_PATTERNS:
        m = re.search(pat + r"[^\r\n]*", filtered_log)
        if m:
            return m.group(0).strip()
    return None


def main():
    raw_args = sys.argv[1:]
    once = "--once" in raw_args
    dry = "--dry" in raw_args
    force_id = None
    if "--phase" in raw_args:
        idx = raw_args.index("--phase")
        if idx + 1 >= len(raw_args):
            sys.exit("--phase requires value")
        force_id = raw_args[idx + 1]
    pos = [a for i, a in enumerate(raw_args) if a not in ("--once", "--dry", "--phase") and not (i > 0 and raw_args[i - 1] == "--phase")]
    if not pos:
        sys.exit("usage: omp_dispatch.py <config.env> [--once] [--phase ID] [--dry]")
    cfg_path = pos[0]
    cfg = load_env(cfg_path)
    repo = cfg["REPO_DIR"]
    control = cfg.get("CONTROL_DIR", repo + "/control")
    report = cfg.get("REPORT_DIR", repo + "/report")
    sdir = os.path.join(report, "state")

    candidates = []
    for fn in sorted(os.listdir(sdir)) if os.path.isdir(sdir) else []:
        if not fn.endswith(".failed"):
            continue
        pid = fn[:-7]
        if os.path.exists(os.path.join(sdir, pid + ".done")):
            continue
        marker = os.path.join(sdir, pid + ".diagnosed")
        if os.path.exists(marker):
            # 已诊断过的卡只在「人工在看板上写了裁决」(state/<id>.human 比 .diagnosed 新) 时重开。
            # 别用「.failed 或 .failed.json 更新就把 .diagnosed 作废」的规则：runner 收到
            # rearm 后会重写一个 .failed 占位(mtime 更新)，那样每次重跑都会重新烧一次 LLM 诊断，
            # 反而绕过 .autoresolve.count 的熔断。
            human = os.path.join(sdir, pid + ".human")
            if not (os.path.exists(human) and os.path.getmtime(human) > os.path.getmtime(marker)):
                continue
        candidates.append(pid)
    if not dry:
        reaped = reap_orphan_split(repo, sdir)
        if reaped:
            print("SPLIT-ORPHAN re-queued for diagnosis: %s" % ",".join(reaped))
    if force_id:
        candidates = [force_id]
    if not candidates:
        # 区分「没有失败卡」与「失败卡已诊断、裁决丢了」：后者会静默停摆（卡 39 的
        # RETRY action.json 消失后无人补发），告警后仍然 idle，由 run-phases 主循环续跑。
        stranded = [
            pid for pid in (fn[: -len(".diagnosed")] for fn in sorted(os.listdir(sdir)) if fn.endswith(".diagnosed"))
            if not os.path.exists(os.path.join(sdir, pid + ".done"))
            and not os.path.exists(os.path.join(sdir, pid + ".failed"))
        ] if os.path.isdir(sdir) else []
        if stranded:
            try:
                alert.emit("[OMP][%s] 诊断卡滞留" % (cfg.get("PROJECT_ID") or "omp"),
                           "已诊断但无可执行裁决(action.json 缺失/被消费), 需人工或重跑 dispatch: " + ",".join(stranded),
                           "omp-dispatch")
            except Exception:
                pass
        print("DISPATCH-IDLE no pending .failed" + (" (stranded: %s)" % ",".join(stranded) if stranded else ""))
        return
    if once and len(candidates) > 1:
        print("pending: %s" % ",".join(candidates))

    # 先清瞬时故障再挑卡：一个纯瞬时失败的卡不该占住名额，让真正的卡面缺陷先被诊断。
    for c in candidates:
        if not dry:
            lc = read_if(os.path.join(report, "logs", c + ".log"), 40000)
            fc = read_if(os.path.join(sdir, c + ".failed.json"), 20000)
            if detect_transient_failure(fc, lc):
                un_diagnose(sdir, c)
                print("UN-DIAGNOSED %s: transient failure only (Tier-1), re-queued for the next runs" % c)
    candidates = [c for c in candidates if os.path.exists(os.path.join(sdir, c + ".failed"))]
    if not candidates:
        print("DISPATCH-IDLE every pending .failed was transient (Tier-1 cleared)")
        return

    pid = candidates[-1]
    print("dispatching diagnosis for: %s%s" % (pid, " (dry)" if dry else ""))

    ar_count_file = os.path.join(sdir, pid + ".autoresolve.count")
    ar_count = 0
    if os.path.exists(ar_count_file):
        try:
            ar_count = int(open(ar_count_file, encoding="utf-8").read().strip() or 0)
        except Exception:
            ar_count = 0

    log_txt = read_if(os.path.join(report, "logs", pid + ".log"), 40000)
    gate_txt = read_if(os.path.join(report, "logs", pid + ".gate.log"), 30000)
    diff_txt = read_if(os.path.join(report, "evidence", pid + ".failed.diff"), 35000)
    st_txt = read_if(os.path.join(report, "evidence", pid + ".failed.status"), 8000)
    fj_txt = read_if(os.path.join(report, "state", pid + ".failed.json"), 20000)
    card_path = os.path.join(control, "phases", pid + ".md")
    card_txt = read_if(card_path, 20000)
    spec_txt = read_if(cfg.get("SPEC_FILE", ""), 24000, keep_head=True)
    contract_txt = read_if(os.path.join(repo, "docs", "API_CONTRACT.md"), 14000, keep_head=True)

    m = None
    used_model = "tier1-deterministic"
    if ar_count >= MAX_AUTO_RESOLVE:
        m = {
            "verdict": "STOP",
            "phase": pid,
            "root_cause": f"自动排障次数已达上限 ({ar_count}/{MAX_AUTO_RESOLVE}), 需人工介入审定",
            "evidence": (fj_txt.splitlines()[0] if fj_txt.splitlines() else pid),
            "hint": "",
            "widen_paths": [],
        }
    else:
        # 人工在看板上写的裁决优先于一切自动裁决：它只约束"这一张卡怎么解"，不改门禁。
        note = human_note(sdir, pid)
        if note:
            m = {
                "verdict": "RETRY_WITH_HINT",
                "phase": pid,
                "root_cause": "人工裁决: " + note.splitlines()[0][:120],
                "evidence": (fj_txt.splitlines()[1] if len(fj_txt.splitlines()) > 1 else pid),
                "hint": note,
                "widen_paths": [],
                "_human": True,
            }
    if m is None:
        transient_line = detect_transient_failure(fj_txt, log_txt)
        if transient_line:
            m = {
                "verdict": "RETRY",
                "phase": pid,
                "root_cause": "Tier-1 确定性判定: 命中上游/网络瞬断日志特征",
                "evidence": transient_line,
                "hint": "",
                "widen_paths": [],
            }

    if m is None:
        mem_block = ""
        if cfg.get("HINDSIGHT_API"):
            try:
                _mem = os.path.join(HERE, "omp_memory.py")
                _r = subprocess.run(
                    [sys.executable, _mem, cfg_path, "recall", f"phase {pid} failure verdict root cause"],
                    capture_output=True, text=True, timeout=60,
                )
                hits = recall_hits(_r.stdout, _r.returncode)
                if hits:
                    mem_block = "\n\n====== 历史相似排障(Hindsight 召回) ======\n" + hits + "\n"
            except Exception:
                mem_block = ""

        material = (
            "你是 OMP 无人值守项目的 Spec 对齐自动排障大脑。\n"
            "请结合架构说明书与接口契约，精准定位下面阶段的失败根因并给出可执行裁决。\n"
            + mem_block
            + "\n====== 架构说明书摘要 ======\n" + (spec_txt or "(未配置 SPEC_FILE)")
            + "\n\n====== 接口与数据契约 ======\n" + (contract_txt or "(无)")
            + "\n\n====== 失败阶段 ======\n" + pid
            + "\n\n====== 当前阶段卡 ======\n" + card_txt
            + "\n\n====== 门禁输出(gate.log 尾部) ======\n" + (gate_txt or "(无)")
            + "\n\n====== OMP 执行日志(尾部) ======\n" + log_txt
            + "\n\n====== 脏文件列表(.failed.status) ======\n" + st_txt
            + "\n\n====== .failed.json ======\n" + fj_txt
            + "\n\n====== .failed.diff ======\n" + diff_txt
            + "\n" + CONTRACT
        )
        pool = evidence_pool(report, pid) + "\n" + card_txt + "\n" + gate_txt + "\n" + log_txt + "\n" + diff_txt + "\n" + st_txt + "\n" + fj_txt
        m = None
        raw = ""
        # 两条尝试，都失败才 STOP：一次「模型输出不合法/evidence 没命中」就把用户的
        # 项目钉死在原地，违反无人看守的目标——那是模型的一次过失，不是项目的缺陷。
        for attempt in (1, 2):
            try:
                raw, used_model = omp_llm.chat_completion(
                    [{"role": "user", "content": material + ("" if attempt == 1 else (
                        "\n\n====== 上一次答题被护栏否决 ======\n"
                        + str((m or {}).get("root_cause", ""))[:400]
                        + "\n请重新作答：evidence 必须是从上方材料里逐字复制的连续片段；"
                          "若仍无法推进，给出最可能的一条推进路线而不是 STOP。"))}],
                    timeout=240,
                )
            except Exception as e:
                print("DIAG-ERROR %s (attempt %d): %s" % (pid, attempt, str(e)[:200]))
                continue
            mb = re.search(r"\{.*\}", raw, re.S)
            try:
                cand = json.loads(mb.group(0)) if mb else None
            except Exception:
                cand = None
            if not isinstance(cand, dict) or cand.get("verdict") not in (
                    "RETRY", "RETRY_WITH_HINT", "WIDEN_CARD", "SPLIT_CARD", "REVERT", "STOP") or not cand.get("phase"):
                m = {"verdict": "STOP", "phase": pid, "root_cause": "诊断模型输出不合法", "hint": "", "widen_paths": []}
                continue
            ev = str(cand.get("evidence", "")).strip()
            if not evidence_matches(ev, pool):
                m = {"verdict": "STOP", "phase": pid,
                     "root_cause": "模型 evidence 未在日志原文命中: " + ev[:200], "hint": "", "widen_paths": []}
                continue
            if cand.get("verdict") == "WIDEN_CARD":
                wpaths = [str(p).strip() for p in (cand.get("widen_paths") or []) if str(p).strip()]
                bad = [p for p in wpaths if is_protected_path(p)]
                if not wpaths or bad:
                    # 想放宽受保护路径不是「该停」，是「这个答案不合法」：换一条不碰门禁的路。
                    m = {"verdict": "STOP", "phase": pid, "hint": "", "widen_paths": [],
                         "root_cause": "试图放宽受保护路径 %s" % bad}
                    continue
            if cand.get("verdict") == "SPLIT_CARD":
                subs = cand.get("subcards") or []
                if not isinstance(subs, list) or not (2 <= len(subs) <= 4):
                    m = {"verdict": "STOP", "phase": pid, "hint": "", "widen_paths": [],
                         "root_cause": "SPLIT_CARD 子卡数量不合法"}
                    continue
                seen_subs = set()
                bad = ""
                for sub in subs:
                    sp = str((sub or {}).get("phase", "")).strip()
                    err_sub = validate_subcard_text(sp, str((sub or {}).get("card", "")).strip())
                    if err_sub or sp in seen_subs or sp == pid:
                        bad = err_sub or sp
                        break
                    seen_subs.add(sp)
                if bad:
                    m = {"verdict": "STOP", "phase": pid, "hint": "", "widen_paths": [],
                         "root_cause": "SPLIT_CARD 子卡校验失败: " + bad}
                    continue
            m = cand
            break
        if m is None:
            m = {"verdict": "STOP", "phase": pid, "hint": "", "widen_paths": [],
                 "root_cause": "诊断模型两次调用都失败: " + str(raw)[:200]}

    m["_model"] = used_model
    ev = str(m.get("evidence", "")).strip()
    verdict = m["verdict"]

    if dry:
        print("DRY-VERDICT:", json.dumps(m, ensure_ascii=False))
        return

    action_file = os.path.join(control, "action.json")
    now = datetime.datetime.now().isoformat(timespec="seconds")
    key = load_approve_key(cfg)

    def write_signed_action(act: str, bound_text: str, kind: str, extra: dict | None = None):
        if os.path.exists(action_file):
            print("ACTION-BUSY existing action.json untouched for %s" % pid)
            return False
        payload = {
            "action": act,
            "phase": pid,
            "root_cause": m.get("root_cause", ""),
            "evidence": ev,
            "ts": now,
        }
        if extra:
            payload.update(extra)
        if key:
            payload["sig"] = sign_action(key, now, pid, bound_text, kind)
        tmp = action_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(tmp, action_file)
        return True

    acted = False
    note = human_note(sdir, pid)
    if note and os.path.exists(card_path):
        updated = append_note_to_card(read_if(card_path, 200000), note)
        tmp = card_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(updated)
        os.replace(tmp, card_path)
        with open(os.path.join(sdir, pid + ".hint"), "w", encoding="utf-8") as hf:
            hf.write(note + "\n")
        m["hint"] = note

    if verdict == "RETRY":
        live_card = read_if(card_path, 200000)
        acted = write_signed_action("retry", live_card, "rearm")
    elif verdict == "RETRY_WITH_HINT":
        hint = str(m.get("hint") or m.get("root_cause") or "").strip()
        if os.path.exists(card_path) and hint:
            with open(os.path.join(sdir, pid + ".hint"), "w", encoding="utf-8") as hf:
                hf.write(hint + "\n")
            updated_card = append_hint_to_card(open(card_path, encoding="utf-8").read(), hint)
            with open(card_path + ".tmp", "w", encoding="utf-8") as f:
                f.write(updated_card)
            os.replace(card_path + ".tmp", card_path)
            acted = write_signed_action("retry", updated_card, "rearm", {"hint": hint})
        else:
            m["verdict"] = "STOP"
    elif verdict == "WIDEN_CARD":
        wpaths = [str(p).strip().lstrip("./") for p in (m.get("widen_paths") or []) if str(p).strip()]
        if os.path.exists(card_path):
            orig = open(card_path, encoding="utf-8").read()
            updated_card, changed = widen_card_text(orig, wpaths, pid)
            if changed:
                with open(card_path + ".tmp", "w", encoding="utf-8") as f:
                    f.write(updated_card)
                os.replace(card_path + ".tmp", card_path)
                backlog = os.path.join(repo, "docs", "omp-backlog.json")
                if os.path.exists(backlog):
                    try:
                        bd = json.load(open(backlog, encoding="utf-8"))
                        b_changed = False
                        for it in bd.get("items", []):
                            if it.get("phase") == pid and "card" in it:
                                it["card"], ok2 = widen_card_text(it["card"], wpaths, pid)
                                b_changed = b_changed or ok2
                        if b_changed:
                            with open(backlog + ".tmp", "w", encoding="utf-8") as f:
                                json.dump(bd, f, ensure_ascii=False, indent=1)
                            os.replace(backlog + ".tmp", backlog)
                            st = subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True).stdout
                            dirty_other = [l for l in st.splitlines() if l.strip() and "docs/omp-backlog.json" not in l]
                            if not dirty_other:
                                subprocess.run(["git", "-C", repo, "add", "docs/omp-backlog.json"], check=False)
                                subprocess.run(["git", "-C", repo, "commit", "-q", "-o", "docs/omp-backlog.json", "-m", f"auto-resolve({pid}): widen allowlist += {','.join(wpaths)}"], check=False)
                    except Exception as e:
                        print("BACKLOG-WIDEN-WARN:", e)
                acted = write_signed_action("retry", updated_card, "rearm")
            else:
                acted = write_signed_action("retry", orig, "rearm")
        else:
            m["verdict"] = "STOP"
    elif verdict == "SPLIT_CARD":
        subs = m.get("subcards") or []
        sub_payload = [{"phase": str(s["phase"]).strip(), "card_md": str(s["card"]).rstrip("\n") + "\n"} for s in subs]
        backlog = os.path.join(repo, "docs", "omp-backlog.json")
        if os.path.exists(backlog):
            try:
                bd = json.load(open(backlog, encoding="utf-8"))
                items = bd.get("items", [])
                new_items = []
                last_sub = sub_payload[-1]["phase"]
                orig_deps = []
                replaced = False
                for it in items:
                    if it.get("phase") == pid:
                        orig_deps = list(it.get("depends") or [])
                        prev_dep = list(orig_deps)
                        for idx, s in enumerate(subs):
                            sp = str(s["phase"]).strip()
                            sdeps = list(s.get("depends") or prev_dep) if idx == 0 else list(s.get("depends") or [str(subs[idx - 1]["phase"]).strip()])
                            new_items.append({
                                "phase": sp,
                                "title": str(s.get("title") or sp),
                                "notes": f"split from {pid}",
                                "depends": sdeps,
                                "card": str(s["card"]).rstrip("\n") + "\n",
                            })
                        replaced = True
                    else:
                        deps = it.get("depends") or []
                        if pid in deps:
                            it["depends"] = [last_sub if d == pid else d for d in deps]
                        new_items.append(it)
                if replaced:
                    bd["items"] = new_items
                    with open(backlog + ".tmp", "w", encoding="utf-8") as f:
                        json.dump(bd, f, ensure_ascii=False, indent=1)
                    os.replace(backlog + ".tmp", backlog)
                    st = subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True).stdout
                    dirty_other = [l for l in st.splitlines() if l.strip() and "docs/omp-backlog.json" not in l]
                    if not dirty_other:
                        subprocess.run(["git", "-C", repo, "add", "docs/omp-backlog.json"], check=False)
                        subprocess.run(["git", "-C", repo, "commit", "-q", "-o", "docs/omp-backlog.json", "-m", f"auto-resolve({pid}): split into {','.join(x['phase'] for x in sub_payload)}"], check=False)
            except Exception as e:
                print("BACKLOG-SPLIT-WARN:", e)
        canon = json.dumps(sub_payload, sort_keys=True, ensure_ascii=False)
        def split_landed() -> bool:
            try:
                items = json.load(open(backlog, encoding="utf-8")).get("items") or []
            except Exception:
                return False
            return any(it.get("phase") == sub_payload[-1]["phase"] for it in items)

        backlog_ok = split_landed()
        if backlog_ok:
            acted = write_signed_action("split_card", canon, "split", {"subcards": sub_payload})
        else:
            # 没有新子卡的 backlog 就执行 split，runner 会把父卡藏起来、子卡却无人发卡 -> 死锁。
            # 原地重试一次（已落盘的写入与重试都幂等），仍不成就排一次不带拆卡的重诊断。
            try:
                time.sleep(2)
            except Exception:
                pass
            backlog_ok = split_landed()
            if backlog_ok:
                acted = write_signed_action("split_card", canon, "split", {"subcards": sub_payload})
            else:
                hint_rw = ("backlog 写入失败(可能被并发的 runner 锁住)。请不要再拆卡："
                           "围绕「" + str(m.get("root_cause", ""))[:160] + "」给出不拆卡的推进方案，"
                           "写在 hint 里，verdict 用 RETRY_WITH_HINT。")
                with open(os.path.join(sdir, pid + ".human"), "w", encoding="utf-8") as hf:
                    hf.write(hint_rw + "\n")
                if os.path.exists(os.path.join(sdir, pid + ".diagnosed")):
                    os.remove(os.path.join(sdir, pid + ".diagnosed"))
                print("SPLIT-NOT-LANDED %s: queued a no-split re-diagnosis for the next dispatch tick" % pid)
                m["verdict"] = "STOP"
                m["root_cause"] = str(m.get("root_cause", "")) + " | SPLIT_CARD 未能写入 backlog, 已转人工提示重诊断"
    elif verdict == "REVERT":
        acted = write_signed_action("revert", "", "revert")

    if m["verdict"] != "STOP" and acted:
        with open(ar_count_file, "w", encoding="utf-8") as f:
            f.write(str(ar_count + 1))
        print("ACTION-WRITTEN %s %s (model=%s, autoresolve=%d/%d)" % (m["verdict"], pid, used_model, ar_count + 1, MAX_AUTO_RESOLVE))
    elif m["verdict"] == "STOP":
        print("STOP-VERDICT no action.json (phase %s stays failed, model=%s)" % (pid, used_model))

    if m["verdict"] != "STOP" and acted:
        # RETRY_WITH_HINT 把提示写进卡里；留一份 .hint 会让下一轮重复注入同一段提示
        # （append_hint_to_card 只去重 marker，不去重正文）。WIDEN 的卡正文也变了。
        try:
            os.remove(os.path.join(sdir, pid + ".hint"))
        except OSError:
            pass
    if m["verdict"] != "STOP" and note:
        # 人工裁决一经采用即消费，避免下一张卡的诊断把旧提示当成新的人工指令。
        try:
            os.remove(os.path.join(sdir, pid + ".human"))
        except OSError:
            pass
    with open(os.path.join(sdir, pid + ".diagnosed"), "w", encoding="utf-8") as f:
        f.write(json.dumps(m, ensure_ascii=False))
    with open(os.path.join(sdir, pid + ".last-verdict.json"), "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    if alert:
        try:
            alert.main(cfg, m, pid)
        except Exception as e:
            print("ALERT-ERROR %s" % str(e)[:150])


if __name__ == "__main__":
    main()
