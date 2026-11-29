#!/usr/bin/env python3
# OMP alerting: push key events to an optional webhook endpoint.
# Configure via .env, environment variables, or project config:
#   OMP_ALERT_WEBHOOK_URL=https://example.com/webhook
#   OMP_ALERT_WEBHOOK_SECRET=optional-secret
#   # Or multiple fallback endpoints (comma-separated url or url|secret):
#   OMP_ALERT_ENDPOINTS=http://127.0.0.1:7860/hook|sec1,https://backup.example.com/hook|sec2
# When unconfigured, alerting is a quiet no-op (exit 0).
# Usage:
#   omp_alert.py <config.env>                               # scan for un-alerted events and push
#   omp_alert.py <config.env> --pass <pid> [sha] [changed]  # push stage PASS alert (deduped)
#   omp_alert.py <config.env> --factory <total> [first_id]  # push factory bootstrap alert
#   omp_alert.py --test                                     # send one test push
# Importable: main(cfg, verdict, phase)  # called by omp_dispatch.py after verdict
from __future__ import annotations
import json, os, re, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _read_root_dotenv() -> dict[str, str]:
    path = os.path.join(ROOT, '.env')
    if not os.path.isfile(path):
        return {}
    out: dict[str, str] = {}
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                if line.startswith('export '):
                    line = line[7:].strip()
                k, v = line.split('=', 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                    v = v[1:-1]
                out[k.strip()] = v
    except OSError:
        return {}
    return out


def resolve_endpoints(cfg: dict | None = None) -> list[tuple[str, str]]:
    """Resolve alert webhook endpoints from project cfg -> process env -> repo .env."""
    dotenv = _read_root_dotenv()

    def _get(key: str) -> str:
        if cfg and cfg.get(key):
            return str(cfg[key]).strip()
        if os.environ.get(key, '').strip():
            return os.environ[key].strip()
        return dotenv.get(key, '').strip()

    endpoints: list[tuple[str, str]] = []
    raw_multi = _get('OMP_ALERT_ENDPOINTS')
    if raw_multi:
        for item in raw_multi.split(','):
            part = item.strip()
            if not part:
                continue
            if '|' in part:
                url, secret = part.split('|', 1)
                if url.strip():
                    endpoints.append((url.strip(), secret.strip()))
            else:
                endpoints.append((part, ''))
    single_url = _get('OMP_ALERT_WEBHOOK_URL')
    if single_url:
        endpoints.append((single_url, _get('OMP_ALERT_WEBHOOK_SECRET')))
    return endpoints


def emit(title, body, tags='', cfg=None):
    endpoints = resolve_endpoints(cfg)
    if not endpoints:
        return False, 'disabled'
    payload = json.dumps({
        'event': 'reminder',
        'title': title,
        'body': body,
        'tags': tags,
        'ts': int(time.time()),
        'data': {'title': title, 'body': body, 'priority': 3,
                 'tags': tags, 'click': '', 'ts': int(time.time())},
    }, ensure_ascii=False).encode('utf-8')
    last = ''
    for base, secret in endpoints:
        try:
            headers = {
                'Content-Type': 'application/json',
                'User-Agent': 'omp-studio/1.0',
            }
            if secret:
                headers['X-Internal-Secret'] = secret
            req = urllib.request.Request(base, data=payload, method='POST', headers=headers)
            r = urllib.request.urlopen(req, timeout=15)
            if 200 <= r.status < 300:
                return True, base
        except Exception as e:
            last = str(e)[:120]
    return False, last


def load_cfg_env(cfg, key, default=''):
    return cfg.get(key, default)


def _proj(cfg):
    return cfg.get('PROJECT_ID', 'omp')


def _sdir(cfg):
    return os.path.join(cfg.get('REPORT_DIR', cfg['REPO_DIR'] + '/report'), 'state')


def _progress_counts(cfg):
    repo = cfg.get('REPO_DIR', '')
    sdir = _sdir(cfg)
    done = 0
    if os.path.isdir(sdir):
        done = sum(1 for fn in os.listdir(sdir) if fn.endswith('.done'))
    total = 0
    backlog = os.path.join(repo, 'docs', 'omp-backlog.json') if repo else ''
    if backlog and os.path.exists(backlog):
        try:
            total = len(json.load(open(backlog, encoding='utf-8')).get('items', []))
        except Exception:
            total = 0
    if total == 0 and repo:
        pdir = os.path.join(cfg.get('CONTROL_DIR', repo + '/control'), 'phases')
        if os.path.isdir(pdir):
            total = sum(1 for fn in os.listdir(pdir) if fn.endswith('.md'))
    return done, max(total, done)


def push_pass(cfg, pid, commit_sha='', changed_count=0):
    sdir = _sdir(cfg)
    os.makedirs(sdir, exist_ok=True)
    done_file = os.path.join(sdir, pid + '.done')
    marker = os.path.join(sdir, pid + '.alert-pass')
    if os.path.exists(marker) and os.path.exists(done_file):
        if os.path.getmtime(marker) >= os.path.getmtime(done_file):
            return False
    done, total = _progress_counts(cfg)
    proj = _proj(cfg)
    title = '[OMP][%s] %s PASS (%d/%d)' % (proj, pid, done, total)
    sha_txt = commit_sha or 'no-code'
    body = '提交: %s | 改动文件: %s | 进度: %d/%d' % (sha_txt, changed_count, done, total)
    ok, _ = emit(title, body, 'omp-pass', cfg=cfg)
    if ok:
        with open(marker, 'w', encoding='utf-8') as f:
            f.write('%s\t%s\n' % (sha_txt, int(time.time())))
    return ok


def push_factory(cfg, total_cards, first_phase=''):
    sdir = _sdir(cfg)
    os.makedirs(sdir, exist_ok=True)
    marker = os.path.join(sdir, '.alert-factory')
    if os.path.exists(marker):
        return False
    proj = _proj(cfg)
    title = '[FACTORY][%s] 初始化完成 (%s 张卡已入队)' % (proj, total_cards)
    body = '仓库: %s\n首卡: %s' % (cfg.get('REPO_DIR', ''), first_phase or '(自动挑选)')
    ok, _ = emit(title, body, 'omp-factory', cfg=cfg)
    if ok:
        open(marker, 'w', encoding='utf-8').close()
    return ok


def push_failed(cfg, pid, fj, reason_tag):
    sdir = _sdir(cfg)
    marker = os.path.join(sdir, pid + '.alert-failed')
    if os.path.exists(marker):
        return False
    errs = ''
    if os.path.exists(os.path.join(sdir, pid + '.failed.json')):
        try:
            fj = json.load(open(os.path.join(sdir, pid + '.failed.json'), encoding='utf-8'))
            errs = '; '.join(fj.get('errors', []))[:300]
        except Exception:
            pass
    title = '[OMP][%s] %s 阶段失败' % (_proj(cfg), pid)
    body = '原因: %s\n%s' % (reason_tag, errs or '(无摘要, 见 report/logs/%s.log)' % pid)
    ok, _ = emit(title, body, 'omp-failed', cfg=cfg)
    if ok:
        open(marker, 'w').close()
    return ok


def push_stop(cfg, pid, verdict):
    sdir = _sdir(cfg)
    marker = os.path.join(sdir, pid + '.alert-stop')
    if os.path.exists(marker):
        return False
    title = '[OMP][%s] %s 裁决 STOP, 需人工介入' % (_proj(cfg), pid)
    body = 'root_cause: %s\nevidence: %s' % (
        str(verdict.get('root_cause', ''))[:240],
        str(verdict.get('evidence', ''))[:160],
    )
    ok, _ = emit(title, body, 'omp-stop', cfg=cfg)
    if ok:
        open(marker, 'w').close()
    return ok


def push_stall(cfg, pid, n, max_fails):
    sdir = _sdir(cfg)
    marker = os.path.join(sdir, pid + '.alert-stall')
    if os.path.exists(marker):
        return False
    title = '[OMP][%s] %s 连续失败 %d 次, 停滞告警' % (_proj(cfg), pid, n)
    body = '已达连败上限 %d, planner 转草案模式, 待人工批准' % max_fails
    ok, _ = emit(title, body, 'omp-stall', cfg=cfg)
    if ok:
        open(marker, 'w').close()
    return ok


def push_dirty(cfg, repo_dir, report_dir):
    """Watch for preflight's dirty-worktree refusal."""
    sdir = os.path.join(report_dir, 'state')
    try:
        r = subprocess.run(['git', '-C', repo_dir, 'status', '--porcelain'],
                           capture_output=True, text=True, timeout=30)
        dirty = [l for l in r.stdout.splitlines() if l.strip()]
    except Exception:
        return False
    marker = os.path.join(sdir, '.alert-dirty')
    if not dirty:
        if os.path.exists(marker):
            os.remove(marker)
        return False
    sig = ';'.join(sorted(l.strip() for l in dirty))[:400]
    if os.path.exists(marker):
        try:
            if open(marker).read().strip() == sig:
                return False
        except Exception:
            pass
    title = '[OMP][%s] 工作树脏, runner 每轮拒跑 (%d 文件)' % (_proj(cfg), len(dirty))
    body = '残留脏文件: %s。处理: commit 或 git reset --hard 收口' % ' | '.join(l.strip() for l in dirty[:4])
    ok, _ = emit(title, body, 'omp-dirty', cfg=cfg)
    if ok:
        open(marker + '.tmp', 'w').write(sig)
        os.replace(marker + '.tmp', marker)
    return ok


def push_gate_red(cfg, sdir):
    gate_red = os.path.join(sdir, '.gate-red')
    marker = os.path.join(sdir, '.alert-gate-red')
    if not os.path.exists(gate_red):
        if os.path.exists(marker):
            os.remove(marker)
        return False
    sig = ''
    try:
        sig = open(gate_red, encoding='utf-8', errors='replace').read().strip()[:300]
    except Exception:
        sig = 'gate-red'
    if os.path.exists(marker):
        try:
            if open(marker, encoding='utf-8', errors='replace').read().strip() == sig:
                return False
        except Exception:
            pass
    report_dir = os.path.dirname(sdir)
    glog = os.path.join(report_dir, 'logs', 'gate-baseline.log')
    summary = ''
    if os.path.exists(glog):
        try:
            lines = open(glog, encoding='utf-8', errors='replace').read().splitlines()
            bad = [l.strip() for l in lines if any(k in l for k in ('[FAIL]', 'AssertionError', 'Error', 'RESULT: FAIL'))]
            summary = ' | '.join((bad[-3:] if bad else lines[-3:]))[:260]
        except Exception:
            pass
    title = '[OMP][%s] 基线门禁变红，队列已挂起' % _proj(cfg)
    body = '%s\n%s' % (sig, summary or '(详见 report/logs/gate-baseline.log)')
    ok, _ = emit(title, body, 'omp-gate-red', cfg=cfg)
    if ok:
        with open(marker + '.tmp', 'w', encoding='utf-8') as f:
            f.write(sig)
        os.replace(marker + '.tmp', marker)
    return ok


def push_complete(cfg):
    sdir = _sdir(cfg)
    marker = os.path.join(sdir, '.alert-complete')
    if os.path.exists(marker):
        return False
    done, fail = 0, 0
    for fn in os.listdir(sdir):
        if fn.endswith('.done'):
            done += 1
        elif fn.endswith('.failed'):
            fail += 1
    title = '[OMP][%s] 全量进度: %d 张卡完成, %d 失败' % (_proj(cfg), done, fail)
    body = 'planner 判定全部验收项达成 (.complete)'
    ok, _ = emit(title, body, 'omp-complete', cfg=cfg)
    if ok:
        open(marker, 'w').close()
    return ok


def push_verdict(cfg, verdict, pid):
    """Called by omp_dispatch.py right after a verdict is applied."""
    vname = verdict.get('verdict')
    if vname == 'STOP':
        return push_stop(cfg, pid, verdict)
    title = '[OMP][%s] %s 自动排障恢复 (%s)' % (_proj(cfg), pid, vname)
    body = '动作: %s\n原因: %s' % (vname, str(verdict.get('root_cause', ''))[:280])
    ok, _ = emit(title, body, 'omp-verdict', cfg=cfg)
    return ok


def main(cfg, verdict, phase=None):
    """Verdict mode: called by omp_dispatch.py right after a verdict is applied."""
    return push_verdict(cfg, verdict, phase)


def _load_env(path):
    env = {}
    for line in open(path, encoding='utf-8').readlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        v = re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)',
                   lambda m: env.get(m.group(1) or m.group(2),
                                      os.environ.get(m.group(1) or m.group(2), '')), v)
        env[k.strip()] = v
    return env


def scan(cfg_path):
    """CLI entry: omp_alert <config.env>
    Pushes: new .failed (dedup marker), consecutive-fail stall, spec-complete."""
    env = _load_env(cfg_path)
    sdir = os.path.join(env.get('REPORT_DIR', env['REPO_DIR'] + '/report'), 'state')
    max_fails = int(env.get('PLAN_MAX_FAILS', '3'))
    pushed = 0
    if os.path.isdir(sdir):
        for fn in sorted(os.listdir(sdir)):
            if not fn.endswith('.failed'):
                continue
            pid = fn[:-7]
            if os.path.exists(os.path.join(sdir, pid + '.done')):
                continue
            n = 0
            cfp = os.path.join(sdir, pid + '.failed.count')
            if os.path.exists(cfp):
                try:
                    n = int(open(cfp).read() or 0)
                except Exception:
                    n = 0
            if n >= max_fails:
                pushed += 1 if push_stall(env, pid, n, max_fails) else 0
            else:
                pushed += 1 if push_failed(env, pid, None, '新失败待诊断') else 0
        pushed += 1 if push_gate_red(env, sdir) else 0
        if os.path.exists(os.path.join(sdir, '.complete')):
            pushed += 1 if push_complete(env) else 0
    repo_dir = env.get('REPO_DIR', '')
    report_dir = env.get('REPORT_DIR', repo_dir + '/report')
    if repo_dir:
        pushed += 1 if push_dirty(env, repo_dir, report_dir) else 0
    print('OMP-ALERT scan: %d events pushed' % pushed)


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--test':
        print(emit('[OMP] 测试推送', 'OMP 告警链路自检, 收到即正常'))
        sys.exit(0)
    if len(sys.argv) < 2:
        sys.exit('usage: omp_alert.py <config.env> [--pass <pid> [sha] [changed] | --factory <total> [first_id]]')
    cfg_path = sys.argv[1]
    if '--pass' in sys.argv[2:]:
        idx = sys.argv.index('--pass')
        pid = sys.argv[idx + 1]
        sha = sys.argv[idx + 2] if len(sys.argv) > idx + 2 else ''
        chg = sys.argv[idx + 3] if len(sys.argv) > idx + 3 else '0'
        ok = push_pass(_load_env(cfg_path), pid, sha, chg)
        print('OMP-ALERT pass %s: %s' % (pid, 'pushed' if ok else 'skipped/failed'))
    elif '--factory' in sys.argv[2:]:
        idx = sys.argv.index('--factory')
        tot = sys.argv[idx + 1]
        first = sys.argv[idx + 2] if len(sys.argv) > idx + 2 else ''
        ok = push_factory(_load_env(cfg_path), tot, first)
        print('OMP-ALERT factory: %s' % ('pushed' if ok else 'skipped/failed'))
    else:
        scan(cfg_path)
