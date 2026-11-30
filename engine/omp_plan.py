#!/usr/bin/env python3
"""OMP-Plan wrapper (MaxKB-free, routed via local :8317 OpenAI-compatible gateway).
Usage: omp_plan.py <config.env>             plan -> one draft card
       omp_plan.py <config.env> --ingest    promote the newest valid draft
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

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import omp_llm
from omp_dispatch import recall_hits

PLAN_SYSTEM_PROMPT = """你是 OMP 无人值守架构规划大脑（Spec -> 阶段卡）。
请严格根据提供的架构说明书与当前进度，输出唯一合法 JSON（禁止多余 Markdown 包裹之外的说明）：
{
  "done": false,
  "confidence": 0.9,
  "next_phase": "NN-kebab-slug",
  "card_md": "# 目标\\n...\\n# 允许改动\\n...\\n# 必须遵守\\n...\\n# 完成证据\\n...\\n# 禁止\\n..."
}
约束：
- 若架构说明书全部需求已落盘且门禁已通过，输出 "done": true, "confidence": 0.95, "next_phase": "", "card_md": ""。
- next_phase 必须匹配 ^[0-9]{2}[a-z]?-.+ 。
- card_md 必须严格包含五个一级标题：# 目标、# 允许改动、# 必须遵守、# 完成证据、# 禁止。
- # 允许改动 严禁出现 run_tests.py、tests/、control/、report/、chmod、git config。
  静态校验是**字面子串匹配**：段体里哪怕只是散文提到这些字样（例如「先 chmod 755」）也会整卡判拒。
- # 允许改动 只逐行列出本卡真正要新建/修改的源码文件路径（一行一条，如 `- backend/foo.py`）。
  验证命令（python3 run_tests.py、pytest 等）一律写进 # 完成证据，绝不写进 # 允许改动。
- 若需求文本末尾附了「上一轮被静态校验拒绝的草案」，必须逐条对照原因改写卡体，避免重犯同一错误。
"""

DIRECTIVE_SYSTEM_PROMPT = """你是 OMP 无人值守任务卡生成器（人工新需求 -> 阶段卡草案）。
这是操作者通过控制台**显式下发的新任务需求**（不是全量验收检查）。
请严格根据操作者给出的需求与仓库当前上下文，输出唯一合法 JSON（禁止多余 Markdown 包裹之外的说明）：
{
  "done": false,
  "confidence": 0.9,
  "next_phase": "NN-kebab-slug",
  "card_md": "# 目标\\n...\\n# 允许改动\\n...\\n# 必须遵守\\n...\\n# 完成证据\\n...\\n# 禁止\\n..."
}
硬约束：
- 严禁返回 "done": true！即使 git log 中存在看似相近的旧提交，也必须把本次输入当作新的增量/修复/重做任务，始终输出 "done": false 与完整的 card_md。
- 如果操作者直接贴入了阶段卡内容，请保留其目标、改动范围与验收口径，补齐/规范为合法的五段格式与 next_phase。
- next_phase 必须匹配 ^[0-9]{2}[a-z]?-.+ （若提示中给出建议起始编号，优先使用该编号前缀）。
- card_md 必须严格包含五个一级标题：# 目标、# 允许改动、# 必须遵守、# 完成证据、# 禁止。
- # 允许改动 严禁出现 run_tests.py、tests/、control/、report/、chmod、git config。
  静态校验是**字面子串匹配**：段体里哪怕只是散文提到这些字样（例如「先 chmod 755」）也会整卡判拒。
- # 允许改动 只逐行列出本卡真正要新建/修改的源码文件路径（一行一条，如 `- backend/foo.py`）。
  验证命令（python3 run_tests.py、pytest 等）一律写进 # 完成证据，绝不写进 # 允许改动。
- 若需求文本末尾附了「上一轮被静态校验拒绝的草案」，必须逐条对照原因改写卡体，避免重犯同一错误。
"""


def load_env(path):
    env = {}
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


def sign_approval(cfg, ts, phase, card_md):
    path = cfg.get("OMP_APPROVE_KEY_FILE") or os.path.expanduser("~/.omp-approve.key")
    try:
        key = bytes.fromhex(open(path, encoding="ascii").read().strip())
    except (OSError, UnicodeDecodeError, ValueError):
        sys.exit("approval key %s missing or not hex (run engine/omp_sign.py once)" % path)
    if len(key) != 32:
        sys.exit("approval key must be 64 hex chars: %s" % path)
    return hmac.new(
        key,
        ("%s\n%s\n%s" % (ts, phase, hashlib.sha256(card_md.encode("utf-8")).hexdigest())).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def sh(cmd, cwd=None, timeout=60):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, cwd=cwd, timeout=timeout)
    return r.stdout, r.stderr, r.returncode


def progress_summary(repo_dir, report_dir):
    lines = []
    st2, _, _ = sh("git status --porcelain", cwd=repo_dir)
    lines.append("git worktree: " + ("CLEAN (git status --porcelain empty)" if not st2.strip() else "DIRTY:\n" + st2.strip()[:800]))
    st, _, _ = sh("git log --oneline -8", cwd=repo_dir)
    lines.append("git log -8:\n" + (st.strip() or "(none)"))
    if os.path.isdir(report_dir + "/state"):
        states = sorted(os.listdir(report_dir + "/state"))
        keep = [s for s in states if s.endswith((".done", ".failed")) or s == ".stop"]
        lines.append("report/state: " + (", ".join(keep) if keep else "(empty)"))
        for s in keep:
            if not s.endswith(".done"):
                continue
            pid = s[:-5]
            c, _, _ = sh('git log -1 --format=%%h --grep="^auto: %s$"' % pid, cwd=repo_dir)
            if not c.strip():
                lines.append("done %s: (no code commit)" % pid)
                continue
            f, _, _ = sh("git show --stat --format= --name-only %s" % c.strip(), cwd=repo_dir)
            lines.append("done %s @ %s: %s" % (pid, c.strip(), " ".join(f.split())[:200]))
        for s in keep:
            if s.endswith(".failed"):
                pid = s[:-7]
                fp = os.path.join(report_dir, "state", pid + ".failed.json")
                if os.path.exists(fp):
                    try:
                        fj = json.load(open(fp, encoding="utf-8"))
                        lines.append("failed detail %s: " % pid + "; ".join(fj.get("errors", []))[:300])
                    except Exception:
                        pass
    gl = os.path.join(report_dir, "logs", "gates.log")
    if os.path.exists(gl):
        tail = open(gl, encoding="utf-8", errors="replace").read().splitlines()[-10:]
        lines.append("gates.log tail:\n" + "\n".join(tail))
    return "\n".join(lines)


def fail_count(report_dir, phase):
    fp = os.path.join(report_dir, "state", phase + ".failed.count")
    try:
        return int(open(fp, encoding="utf-8").read() or 0)
    except Exception:
        return 0


PLAN_REPORT = ".plan-last.json"


def _ingest(cfg):
    repo_dir = cfg.get("REPO_DIR", "")
    control_dir = cfg.get("CONTROL_DIR", repo_dir + "/control")
    report_dir = cfg.get("REPORT_DIR", repo_dir + "/report")
    ddir = os.path.join(report_dir, "state", "drafts")
    drafts = [os.path.join(ddir, f) for f in sorted(os.listdir(ddir)) if f.endswith(".md")] if os.path.isdir(ddir) else []
    if not drafts:
        print("INGEST-EMPTY no approved draft in %s" % ddir)
        return 1
    src = drafts[-1]
    text = re.sub(r"\A<!--.*?-->\s*", "", open(src, encoding="utf-8").read(), flags=re.S)
    m = re.match(r"^\d{8}-\d{6}-(.+)\.md$", os.path.basename(src))
    ident = m.group(1) if m else ""
    if not re.match(r"^[0-9]{2}[a-z]?-.+", ident):
        nums = [int(f[:2]) for f in os.listdir(os.path.join(control_dir, "phases")) if re.match(r"^[0-9]{2}", f)] if os.path.isdir(os.path.join(control_dir, "phases")) else []
        ident = "%02d-%s" % ((max(nums) if nums else 0) + 1, ident or "card")
    dst = os.path.join(control_dir, "phases", ident + ".md")
    if os.path.exists(dst):
        print("INGEST-EXISTS %s already queued, draft kept" % ident)
        return 1
    with open(dst + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(dst + ".tmp", dst)
    act = os.path.join(control_dir, "action.json")
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    with open(act + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"action": "retry", "phase": ident, "card_md": text, "ts": ts, "sig": sign_approval(cfg, ts, ident, text)}, f, ensure_ascii=False)
    os.replace(act + ".tmp", act)
    retired = os.path.join(report_dir, "state", "drafts-retired")
    os.makedirs(retired, exist_ok=True)
    os.replace(src, os.path.join(retired, os.path.basename(src)))
    print("INGEST-OK %s -> phases/%s.md + action.json retry" % (src, ident))
    return 0


def main():
    try:
        _main()
    except Exception as e:
        try:
            cfg0 = load_env(sys.argv[1])
            rp = cfg0.get("REPORT_DIR") or (cfg0.get("REPO_DIR", "") + "/report")
            os.makedirs(os.path.join(rp, "state"), exist_ok=True)
            open(os.path.join(rp, "state", ".plan-err"), "w").write(str(e)[:300] + "\n" + datetime.datetime.now().isoformat())
        except Exception:
            pass
        print("PLANNER-ERROR %s" % str(e)[:300])
        sys.exit(1)


def _main():
    if "--ingest" in sys.argv[1:]:
        cfg = load_env(sys.argv[1])
        sys.exit(_ingest(cfg))
    if len(sys.argv) < 2:
        sys.exit("usage: omp_plan.py <config.env> [--ingest]")
    cfg = load_env(sys.argv[1])
    spec_file = cfg.get("SPEC_FILE", "")
    repo_dir = cfg.get("REPO_DIR", "")
    control_dir = cfg.get("CONTROL_DIR", repo_dir + "/control")
    report_dir = cfg.get("REPORT_DIR", repo_dir + "/report")
    conf_min = float(cfg.get("PLAN_CONF_MIN", "0.7"))
    max_fails = int(cfg.get("PLAN_MAX_FAILS", "3"))
    if not spec_file or not os.path.exists(spec_file):
        sys.exit("SPEC_FILE missing: %s" % spec_file)

    spec = open(spec_file, encoding="utf-8").read()
    if len(spec) > 60000:
        spec = spec[:60000] + "\n...[truncated]..."
    progress = progress_summary(repo_dir, report_dir)
    mem_block = ""
    if cfg.get("HINDSIGHT_API"):
        try:
            _mem = os.path.join(HERE, "omp_memory.py")
            _r = subprocess.run([sys.executable, _mem, sys.argv[1], "recall", "recent card failures verdicts root causes lessons"], capture_output=True, text=True, timeout=90)
            hits = recall_hits(_r.stdout, _r.returncode)
            if hits:
                mem_block = "\n\n====== 历史经验(Hindsight 召回, 仅参考勿轻信) ======\n" + hits + "\n"
        except Exception:
            mem_block = ""
    # 上一轮被静态校验拒绝的卡（directive 回灌）：连提两次同一坑的防线。
    rejected_block = ""
    try:
        rej_file = os.path.join(report_dir, "state", "plan-rejected.json")
        if os.path.exists(rej_file):
            rejected = json.load(open(rej_file, encoding="utf-8")) or []
            rejected = [r for r in rejected if isinstance(r, dict)]
            if rejected:
                rejected_block = (
                    "\n\n====== 上一轮被静态校验拒绝的草案（必须规避，逐条对照改写） ======\n"
                    + "\n\n".join(
                        "- [%s] %s\n```\n%s\n```" % (r.get("phase", ""), r.get("why", ""), str(r.get("card", ""))[:2000])
                        for r in rejected[-3:]
                    )
                )
    except Exception:
        rejected_block = ""
    directive_mode = str(
        cfg.get("OMP_DIRECTIVE_MODE") or os.environ.get("OMP_DIRECTIVE_MODE") or ""
    ).strip().lower() in ("1", "true", "yes")
    next_phase_num = str(cfg.get("OMP_NEXT_PHASE_NUM") or "").strip()

    if directive_mode:
        num_hint = f"\n建议的 next_phase 编号前缀：{next_phase_num}-<kebab-slug>\n" if next_phase_num else ""
        material = (
            "====== 人工下发的新任务需求 ======\n"
            + spec
            + "\n\n====== 当前仓库上下文 ======\n"
            + progress
            + mem_block
            + rejected_block
            + num_hint
            + "\n请严格根据上述人工需求生成一张新的五段阶段卡 JSON（严禁返回 done=true）。"
        )
        sys_prompt = DIRECTIVE_SYSTEM_PROMPT
    else:
        material = (
            "====== 架构说明书 ======\n"
            + spec
            + "\n\n====== 当前进度 ======\n"
            + progress
            + mem_block
            + rejected_block
            + "\n\n请规划下一张阶段卡（或判断 done=true）。"
        )
        sys_prompt = PLAN_SYSTEM_PROMPT

    eng = omp_llm.load_engine_config()
    messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": material}]
    content, used_model = omp_llm.chat_completion(
        messages,
        max_tokens=int(eng.get("plan_max_tokens", 8192)),
        timeout=300,
        cfg=eng,
    )

    def _parse_plan(raw_txt: str) -> dict:
        m = re.search(r"\{.*\}", raw_txt, re.S)
        parsed = None
        if m:
            try:
                parsed = json.loads(m.group(0))
            except ValueError:
                parsed = None
        if not isinstance(parsed, dict) or (not parsed.get("next_phase") and not parsed.get("done")):
            parsed = {"next_phase": "", "card_md": "", "done": False, "confidence": 0.0, "root_cause": "planner output invalid"}
        parsed.setdefault("done", False)
        parsed.setdefault("confidence", 0.0)
        parsed.setdefault("card_md", "")
        parsed.setdefault("next_phase", "")
        return parsed

    v = _parse_plan(content)
    if directive_mode:
        if v.get("done") and str(v.get("card_md") or "").strip():
            v["done"] = False
        elif v.get("done") or not str(v.get("card_md") or "").strip():
            retry_msgs = [
                *messages,
                {"role": "assistant", "content": content},
                {
                    "role": "user",
                    "content": (
                        "你刚才错误地返回了 done=true 或空 card_md。这是人工显式下发的新任务，"
                        "严禁返回 done=true。请立即输出合法 JSON：done 必须为 false，"
                        "next_phase 匹配 ^[0-9]{2}[a-z]?-.+，card_md 包含完整的五个一级标题。"
                    ),
                },
            ]
            content2, used_model = omp_llm.chat_completion(
                retry_msgs,
                max_tokens=int(eng.get("plan_max_tokens", 8192)),
                timeout=300,
                cfg=eng,
            )
            v = _parse_plan(content2)
            v["done"] = False
    v["_model"] = used_model

    os.makedirs(os.path.join(control_dir, "inbox", "pending"), exist_ok=True)
    if (not directive_mode) and v["done"] and float(v.get("confidence", 0) or 0) >= conf_min:
        phases = os.path.join(control_dir, "phases")
        open_items = []
        for f in sorted(os.listdir(phases)) if os.path.isdir(phases) else []:
            if not f.endswith(".md"):
                continue
            pid = f[:-3]
            if not os.path.exists(os.path.join(report_dir, "state", pid + ".done")):
                open_items.append(pid)
        if open_items:
            print("PLANNER-DONE-IGNORED open cards remain: %s" % ",".join(open_items))
            v["done"] = False
        else:
            # 收工哨兵只有 runner 能落(spec_verified 现场重算账本之后)。规划器说
            # "都做完了"只是提案:写 .complete 就等于让 LLM 的自信替换掉账本。
            with open(os.path.join(report_dir, "state", ".planner-claim-done"), "w", encoding="utf-8") as f:
                f.write("planner reports all spec items met\n")
            print("PLANNER-CLAIM-DONE (runner must verify coverage before .complete)")
            return

    phase = str(v["next_phase"]).strip()
    card = v["card_md"]
    reason = ""
    if not re.match(r"^[0-9]{2}[a-z]?-.+", phase):
        reason = "invalid phase name %r" % phase[:60]
    for sec in ("# 目标", "# 允许改动", "# 必须遵守", "# 完成证据", "# 禁止"):
        if not reason and not re.search(r"^#+ ?" + sec.lstrip("# ") + r"[ \t]*$", card, re.M):
            reason = "card missing section %s" % sec
    allow_section = ""
    m2 = re.search(r"^#+ 允许改动[ \t]*\n(.*?)(?=^#+ |\Z)", card, re.S | re.M)
    if m2:
        allow_section = m2.group(1)
    forbidden_hits = sorted(set(re.findall(r"run_tests\.py|tests/|control/|report/|chmod|git config", allow_section)))
    if not reason and forbidden_hits:
        reason = "允许改动 touches gate/runner files (命中保留词: %s)" % ", ".join(forbidden_hits)
    conf = float(v.get("confidence", 0) or 0)
    if not reason and conf < conf_min:
        reason = "confidence %.2f < %.2f" % (conf, conf_min)

    report = os.path.join(report_dir, "state", PLAN_REPORT)
    os.makedirs(os.path.dirname(report), exist_ok=True)
    v["_raw"] = card
    v["_phase"] = phase
    v["_reason"] = reason
    v["_forbidden_hits"] = forbidden_hits
    tmp = report + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(v, f, ensure_ascii=False, indent=1)
    os.replace(tmp, report)

    # 被拒卡回灌账本(与 omp_plan_next.py 同一口径):下一轮规划把「上一轮被拒原因」
    # 附进提示词,避免连提两次踩同一个坑。
    if reason:
        try:
            rej_path = os.path.join(report_dir, "state", "plan-rejected.json")
            rj_list = json.load(open(rej_path, encoding="utf-8")) if os.path.exists(rej_path) else []
            if not isinstance(rj_list, list):
                rj_list = []
            rj_list.append({"ts": datetime.datetime.now().isoformat(timespec="seconds"),
                            "phase": phase, "why": reason, "card": (card or "")[:4000]})
            rj_list = rj_list[-10:]
            tmp2 = rej_path + ".tmp"
            with open(tmp2, "w", encoding="utf-8") as f:
                json.dump(rj_list, f, ensure_ascii=False, indent=1)
            os.replace(tmp2, rej_path)
        except Exception as e:
            print("PLANNER-WARN cannot record rejection: %s" % e)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", phase)[:40] or "unnamed"
    if reason:
        pdir = os.path.join(control_dir, "inbox", "pending")
        path = os.path.join(pdir, "%s-REJECTED-%s.md" % (stamp, name))
        note = "<!-- planner output rejected: %s -->\n\n" % reason
        text = card if card else json.dumps(v, ensure_ascii=False, indent=1)
    else:
        pdir = os.path.join(report_dir, "state", "drafts")
        path = os.path.join(pdir, "%s-%s.md" % (stamp, name))
        note = "<!-- planner draft via :8317 (%s, conf %.2f); approve via action.json card_md or omp_plan.py --ingest -->\n\n" % (used_model, conf)
        text = card
    os.makedirs(pdir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(note + text)
    if not reason and fail_count(report_dir, phase) >= max_fails:
        with open(os.path.join(report_dir, "state", ".stalled"), "w", encoding="utf-8") as f:
            f.write("%s failed %d times, planner halted until .stalled is removed\n" % (phase, fail_count(report_dir, phase)))
        print("PLANNER-STALLED %s (fails=%d)" % (phase, fail_count(report_dir, phase)))
        return
    print("PLANNER-%s %s -> %s" % ("REJECTED" if reason else "DRAFT", phase, path))


if __name__ == "__main__":
    main()