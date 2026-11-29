#!/usr/bin/env python3
"""
OMP self-heal: card-defect auto-widener (v1).

After a phase card fails, the runner has already reset the worktree to base,
so the actual violated files are NOT recoverable from git. They ARE recorded
in report/state/<id>.failed.json -> "errors" (lines of form "<path>  (不在允许清单)").

When a card fails with a PURE scope violation (越权改动 only - no 门禁红 /
零改动 / 证据 lines) on files that are not in the card's 允许改动, the CARD is
the defect (GA forgot a companion file), not the OMP execution. This tool:

  1. reads each .failed, parses the violated paths from failed.json
  2. if ALL violated paths are BENIGN (not tests/, run_tests.py, .gitignore,
     docs/, control/, report/, nor a 禁止 item) -> auto-widen the card's
     允许改动 section (phases + tracked backlog copy), commit, clear markers
     so the next runner cycle re-runs OMP on the corrected card
  3. if any violated path is PROTECTED -> leave it .failed (real guardrail
     trip; OMP-Diag will STOP + phone alert)
  4. per-card self-heal attempts capped at MAX_SELFHEAL; over -> leave for
     the stall alert

Bounded + idempotent. Usage:
  omp_selfheal.py <config.env> [--dry]
"""
import fnmatch, json, os, re, subprocess, sys

PROTECTED = {"run_tests.py", ".gitignore"}
PROTECTED_PREFIX = ("tests/", "control/", "report/", "docs/", "run-phases.sh")
MAX_SELFHEAL = 2


def max_autoresolve(env):
    """Read MAX_AUTO_RESOLVE from the project config. It IS sourced by bash into
    the config namespace, so an UNSET value would leak a *shell* MAX_AUTO_RESOLVE
    into the config; pass a plain dict with an explicit default instead."""
    n = {"MAX_AUTO_RESOLVE": "3"}
    n.update(env)
    try:
        return max(1, int(n["MAX_AUTO_RESOLVE"]))
    except (TypeError, ValueError):
        return 3

# a line in failed.json "errors" that names a violated path, as written by the
# runner: "<path>  (在禁止清单)" / "<path>  (不在允许清单)"
VIOL_RE = re.compile(r'^(\S+)\s*\(?(?:在禁止清单|不在允许清单)\)?$')
# error types that make a failure NON-pure-scope (don't self-heal these)
NON_PURE = ("门禁红", "零改动", "证据缺失", "证据非", "非本轮", "纯门禁")
TRANSIENT = ("HTTP Error 429", "Too Many Requests", "HTTP Error 50", "Service Unavailable",
             "Bad Gateway", "Gateway Timeout", "三方请求失败", "ECONNRESET")


def load_env(path):
    env, var = {}, {}
    for raw in open(path, encoding="utf-8").read().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        env[k.strip()] = v
        var[k.strip()] = var.get(k.strip(), "") + v
    def exp(s):
        return re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
            lambda m: var.get(m.group(1) or m.group(2), os.environ.get(m.group(1) or m.group(2), "")),
            s,
        )
    return {k: exp(v) for k, v in env.items()}


def git(repo, *a):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True).stdout


def allow_parse(card_path):
    """mirror the runner's allow parser -> (allow_set, globs, protect_set)."""
    text = open(card_path, encoding="utf-8").read()
    m = re.search(r"^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)", text, re.S | re.M)
    sec = m.group(1) if m else ""
    allow, globs, protect = set(), [], set()
    for raw in sec.splitlines():
        line = raw.strip().lstrip("-*").strip()
        if not line:
            continue
        forbid = line.startswith("禁止")
        line = re.sub(r"^#+ ?禁止[ \t]*", "", line)
        for t in re.findall(r"[\w][\w./-]*", line):
            if not ("." in t or "/" in t):
                continue
            t = t.rstrip("/")
            if t in (".", "..") or t.startswith(("../", "/")) or "/../" in t:
                continue
            if any(c in t for c in "*?["):
                (protect.add(t) if forbid else globs.append(t))
            elif forbid:
                protect.add(t)
            else:
                allow.add(t)
    return allow, globs, protect


def is_protected(p, card_protect):
    if p in PROTECTED or p in card_protect:
        return True
    for pref in PROTECTED_PREFIX:
        if p == pref.rstrip("/") or p.startswith(pref):
            return True
    return False


def parse_violated(error_lines):
    return [VIOL_RE.match(l.strip()).group(1) for l in error_lines
            if VIOL_RE.match(l.strip())]


def is_transient(error_lines):
    """OMP 自己报出瞬时故障（网关 429/5xx、超时）时，失败根因不是卡面，扩卡只会
    制造噪声——留给 dispatch 的 Tier-1 RETRY。08-deploy-mode-ab 的 .failed.json
    尾行就是这类错误，selfheal 当年照样把 backend/app/db.py 并进了允许清单。"""
    joined = " ".join(error_lines)
    return any(p in joined for p in TRANSIENT) or re.search(
        r"omp rc=12[47]|timed out|ReadTimeout|连接被重置|Connection reset", joined) is not None


def is_pure_scope(error_lines):
    if is_transient(error_lines):
        return False
    joined = " ".join(error_lines)
    return "越权改动" in joined and not any(n in joined for n in NON_PURE)


def widen_card(card_text, add_lines, phase):
    m = re.search(r"(^#+ ?允许改动[ \t]*\n)(.*?)(?=^#+ |\Z)", card_text, re.S | re.M)
    if not m:
        return card_text, False
    body = m.group(2)
    existing = set(re.findall(r"[.\w/*][\w./*?\[\]-]*", body))
    to_add = [l.strip() for l in add_lines if l.strip() and l.strip() not in existing]
    if not to_add:
        return card_text, False
    add = "".join("%s（自愈器自动补入：%s 门禁越权拦下的本卡伴生改动）\n" % (l, phase)
                  for l in to_add)
    new_body = body.rstrip("\n") + "\n" + add
    return card_text[:m.start(2)] + new_body + card_text[m.end(2):], True


def main():
    argv = [a for a in sys.argv[1:]]
    dry = "--dry" in argv
    cfg = next((a for a in argv if not a.startswith("--")), None)
    if not cfg:
        print("usage: omp_selfheal.py <config.env> [--dry]"); return 2
    env = load_env(cfg)
    repo, control, report = env["REPO_DIR"], env["CONTROL_DIR"], env["REPORT_DIR"]
    state = os.path.join(report, "state")
    backlog = os.path.join(repo, "docs", "omp-backlog.json")
    healed = 0

    if not os.path.exists(os.path.join(state, ".planner-done")):
        # 任务书没发完就修卡: 后面还没发出来的卡更可能是根因本身（说明书某段没拆对），
        # 在错的卡上扩允许清单只会把歧义固化成"合法的越权"。等 planner 说 DONE 再修。
        print("self-heal skipped: backlog not drained yet (.planner-done absent)"
              + (" (dry)" if dry else ""))
        return 0

    for f in (sorted(os.listdir(state)) if os.path.isdir(state) else []):
        if not f.endswith(".failed"):
            continue
        pid = f[:-len(".failed")]
        fj = os.path.join(state, pid + ".failed.json")
        if not os.path.exists(fj):
            continue
        data = json.load(open(fj, encoding="utf-8"))
        errors = [e for e in data.get("errors", []) if e.strip()]
        if not is_pure_scope(errors):
            continue
        viol = parse_violated(errors)
        if not viol:
            continue
        card = os.path.join(control, "phases", pid + ".md")
        if not os.path.exists(card):
            continue
        _, _, protect = allow_parse(card)
        prot = [p for p in viol if is_protected(p, protect)]
        if prot:
            print("HEAL-SKIP %s: protected violation %s (real guardrail trip, "
                  "leaving for OMP-Diag STOP + alert)" % (pid, prot))
            continue
        cnt = os.path.join(state, pid + ".selfheal.count")
        n = int(open(cnt).read().strip() or 0) if os.path.exists(cnt) else 0
        if n >= MAX_SELFHEAL:
            print("HEAL-SKIP %s: self-heal cap %d reached, leaving for stall alert" % (pid, MAX_SELFHEAL))
            continue
        ar = os.path.join(state, pid + ".autoresolve.count")
        if os.path.exists(ar):
            print("HEAL-SKIP %s: dispatch already used the auto-resolver, not re-widening "
                  "over it (un-diagnose: rm %s)" % (pid, ar))
            continue
        if dry:
            print("WOULD-HEAL %s += %s (attempt %d/%d)" % (pid, sorted(set(viol)), n + 1, MAX_SELFHEAL))
            healed += 1
            continue
        add_lines = sorted(set(viol))
        ctext, _ = open(card, encoding="utf-8").read(), True
        ctext, ok1 = widen_card(ctext, add_lines, pid)
        if ok1:
            open(card, "w", encoding="utf-8").write(ctext)
        if os.path.exists(backlog):
            d = json.load(open(backlog, encoding="utf-8"))
            for it in d.get("items", []):
                if it.get("phase") == pid and "card" in it:
                    it["card"], ok2 = widen_card(it["card"], add_lines, pid)
            json.dump(d, open(backlog, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        n += 1
        open(cnt, "w").write(str(n))
        git(repo, "add", "docs/omp-backlog.json")
        git(repo, "commit", "-q", "-o", "docs/omp-backlog.json", "-m",
            "auto-selfheal: widen %s 允许改动 += %s" % (pid, ",".join(add_lines)))
        open(os.path.join(state, pid + ".selfheal-verdict"), "w", encoding="utf-8").write(
            "WIDEN %s (%d/%d)\n" % (",".join(add_lines), n, MAX_SELFHEAL))
        for suf in (".failed", ".diagnosed", ".alert-failed", ".alert-stop", ".failed.count",
                    ".last-verdict.json", ".hint"):
            mp = os.path.join(state, pid + suf)
            if os.path.exists(mp):
                os.remove(mp)
        aj = os.path.join(control, "action.json")
        if os.path.exists(aj):
            try:
                if json.load(open(aj)).get("phase") == pid:
                    os.remove(aj)
            except Exception:
                pass
        print("HEAL-OK %s += %s (attempt %d/%d); re-armed for next cycle" %
              (pid, add_lines, n, MAX_SELFHEAL))
        healed += 1
    print("self-heal done: %d handled%s" % (healed, " (dry)" if dry else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
