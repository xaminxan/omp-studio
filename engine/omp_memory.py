#!/usr/bin/env python3
# OMP long-term memory: card outcomes -> Hindsight bank (per-project, isolated).
#
# usage:
#   python3 omp_memory.py <config.env> write          record NEW .done/.failed into Hindsight
#   python3 omp_memory.py <config.env> recall "q"     print top-k relevant past outcomes
#
# Verified Hindsight v1.2.3 API (host-mapped :18888):
#   GET  /v1/default/banks                              -> {"banks":[{bank_id,name,...}]}
#   PUT  /v1/default/banks/{bank}  {"name":bank}        -> create (idempotent-ish)
#   POST /v1/default/banks/{bank}/memories
#        body {"items":[{"content":"...","tags":["..."]}]}  -> {"success":true,...}
#   POST /v1/default/banks/{bank}/memories/recall {"query":"..."} -> {"results":[...]}
#
# Design:
# - One bank per project (HINDSIGHT_BANK, default omp-<project>); banks never cross.
# - "write" is cursor-based + idempotent (state/.memlog-cursor): only posts outcomes
#   newer than the last successful run; a transient outage does NOT advance the cursor.
#   Best-effort: Hindsight down must never block the runner.
# - "recall" feeds the diagnosis/planner prompts so the LLM does not re-derive the
#   same failure it already diagnosed last time.
import datetime, json, os, re, sys, urllib.request, urllib.error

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

        def _sub(m):
            name = m.group(1) or m.group(2)
            return env.get(name, os.environ.get(name, ""))
        v = re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)', _sub, v)
        env[k.strip()] = v
    return env

def _base(cfg):
    return cfg["HINDSIGHT_API"].rstrip("/") + "/v1/default/banks"

def _http(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode() or "null")

def ensure_bank(cfg):
    bank = cfg.get("HINDSIGHT_BANK") or "omp-" + cfg.get("PROJECT_ID", "default")
    base = _base(cfg)
    try:
        lst = _http("GET", base)
        names = [b.get("bank_id") or b.get("name") for b in lst.get("banks", [])] \
            if isinstance(lst, dict) else []
        if bank in names:
            return bank
    except Exception as e:
        print("bank list check failed (%s), will try create" % e)
    try:
        _http("PUT", base + "/" + bank, {"name": bank})
    except urllib.error.HTTPError as e:
        if e.code not in (409, 400, 422, 405):
            raise
    return bank

def outcome_text(pid, state_dir, evidence_dir, repo_log):
    """One compact, structured memory line per card outcome."""
    done = os.path.join(state_dir, pid + ".done")
    failed = os.path.join(state_dir, pid + ".failed")
    is_done = os.path.exists(done)
    kind = "SUCCESS" if is_done else "FAILED"
    st = done if is_done else failed
    ts = datetime.datetime.fromtimestamp(os.path.getmtime(st)).strftime("%F %R") if st else "?"

    lines = ["[OMP %s] card=%s result=%s" % (cfg_ts(ts), pid, kind)]
    # goal from the card file if present
    card = os.path.join(repo_log, pid + ".md")
    if os.path.exists(card):
        try:
            head = open(card, encoding="utf-8", errors="replace").read()
            m = re.search(r"^#+ 目标\s*$\n+(.*?)(?=^#+ |\Z)", head, re.S | re.M)
            if m:
                lines.append("goal=" + " ".join(m.group(1).split())[:200])
        except Exception:
            pass
    # verdict
    vj = os.path.join(state_dir, pid + ".last-verdict.json")
    if os.path.exists(vj):
        try:
            v = json.load(open(vj, encoding="utf-8"))
            lines.append("verdict=%s" % v.get("verdict", "?"))
            rc = str(v.get("root_cause", "")).strip()
            if rc:
                lines.append("root_cause=" + rc[:300])
        except Exception:
            pass
    # gate status
    stf = os.path.join(evidence_dir, pid + ".failed.status")
    if os.path.exists(stf):
        try:
            txt = open(stf, encoding="utf-8", errors="replace").read().strip()
            if txt:
                lines.append("gate=" + txt.splitlines()[0][:200])
        except Exception:
            pass
    # commit subject for successes
    return " | ".join(lines)

def cfg_ts(ts):
    return ts[:10]

def cmd_write(cfg):
    repo = cfg["REPO_DIR"]
    report = cfg.get("REPORT_DIR") or os.path.join(repo, "report")
    state_dir = os.path.join(report, "state")
    evidence_dir = os.path.join(report, "evidence")
    card_dir = os.path.join(repo, "control", "phases")
    bank = ensure_bank(cfg)
    cursor = os.path.join(state_dir, ".memlog-cursor")
    last = 0.0
    if os.path.exists(cursor):
        try:
            last = float(open(cursor).read().strip() or 0)
        except Exception:
            last = 0.0

    posted, failed_seen = 0, False
    for pid in sorted(os.listdir(state_dir)):
        if not (pid.endswith(".done") or pid.endswith(".failed")):
            continue
        p = os.path.join(state_dir, pid)
        m = os.path.getmtime(p)
        if m <= last:
            continue
        if pid.endswith(".done"):
            name = pid[: -len(".done")]
        else:
            name = pid[: -len(".failed")]
        # skip a .done that has been re-failed afterwards (the newer .failed wins)
        if pid.endswith(".done"):
            rf = os.path.join(state_dir, name + ".failed")
            if os.path.exists(rf) and os.path.getmtime(rf) > m:
                continue
        text = outcome_text(name, state_dir, evidence_dir, card_dir)
        try:
            _http("POST", _base(cfg) + "/" + bank + "/memories",
                  {"items": [{"content": text,
                              "tags": ["omp", cfg.get("PROJECT_ID", ""), name, "omp-card"]}]}
                  )
            posted += 1
        except Exception as e:
            print("memory write failed for %s: %s" % (name, e))
            failed_seen = True
            break
    if not failed_seen and posted:
        with open(cursor + ".tmp", "w") as f:
            f.write(str(datetime.datetime.now().timestamp()))
        os.replace(cursor + ".tmp", cursor)
    print("MEM-WRITE bank=%s posted=%d%s" % (bank, posted, " (cursor held, will retry)" if failed_seen else ""))

def cmd_recall(cfg, query, k=6):
    bank = ensure_bank(cfg)
    try:
        res = _http("POST", _base(cfg) + "/" + bank + "/memories/recall", {"query": query})
    except Exception as e:
        print("MEM-RECALL-EMPTY (hindsight unavailable: %s)" % e.__class__.__name__)
        return
    results = res.get("results") if isinstance(res, dict) else res
    results = results or []
    lines = []
    for it in results[:k]:
        if isinstance(it, dict):
            c = it.get("text") or it.get("content") or json.dumps(it, ensure_ascii=False)
        else:
            c = str(it)
        lines.append("- " + " ".join(c.split())[:400])
    print("MEM-RECALL bank=%s (%d hits):\n%s" % (bank, len(lines), "\n".join(lines) if lines else "(no memories yet)"))

def main():
    if len(sys.argv) < 3:
        sys.exit("usage: omp_memory.py <config.env> write|recall [query]")
    cfg = load_env(sys.argv[1])
    if not cfg.get("HINDSIGHT_API") and os.environ.get("HINDSIGHT_API", "").strip():
        cfg["HINDSIGHT_API"] = os.environ["HINDSIGHT_API"].strip()
    cmd = sys.argv[2]
    if not cfg.get("HINDSIGHT_API"):
        if cmd == "recall":
            print("MEM-RECALL-EMPTY (HINDSIGHT_API not configured)")
        else:
            print("MEM-WRITE skipped (HINDSIGHT_API not configured)")
        return
    if cmd == "write":
        cmd_write(cfg)
    elif cmd == "recall":
        q = " ".join(sys.argv[3:]) or "card outcomes failures verdicts root causes"
        cmd_recall(cfg, q)
    else:
        sys.exit("unknown cmd: " + cmd)

if __name__ == "__main__":
    main()
