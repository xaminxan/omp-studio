#!/usr/bin/env python3
# OMP status dashboard (plan A): scan existing dirs, render a real-time panel.
# Usage:
#   omp_status.py <config.env>                 # refresh report/STATUS.md + report/STATUS.html
#   omp_status.py <config.env> --json          # dump machine-readable state to stdout
# The HTML panel is static; open it in a browser on the NAS and refresh,
# or point an auto-refresh meta tag at a local http server.
from __future__ import annotations
import json, os, sys, datetime, html

def load_env(path):
    import re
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

def read_tail(path, n=6):
    if not os.path.exists(path):
        return []
    try:
        lines = open(path, encoding='utf-8', errors='replace').read().splitlines()
        return lines[-n:]
    except Exception:
        return []

def git_lines(cmd, cwd):
    import subprocess
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, cwd=cwd, timeout=30)
    return r.stdout.splitlines() if r.returncode == 0 else []

def collect(cfg):
    repo = cfg['REPO_DIR']
    control = cfg.get('CONTROL_DIR', repo + '/control')
    report = cfg.get('REPORT_DIR', repo + '/report')
    sdir = os.path.join(report, 'state')
    phases_dir = os.path.join(control, 'phases')
    pending_dir = os.path.join(control, 'inbox', 'pending')

    cards = []
    if os.path.isdir(phases_dir):
        for fn in sorted(os.listdir(phases_dir)):
            if not fn.endswith('.md'):
                continue
            pid = fn[:-3]
            st = os.path.join(sdir, pid + '.done')
            sf = os.path.join(sdir, pid + '.failed')
            n = 0
            cfp = os.path.join(sdir, pid + '.failed.count')
            if os.path.exists(cfp):
                try:
                    n = int(open(cfp).read() or 0)
                except Exception:
                    n = 0
            status = ('done' if os.path.exists(st)
                      else 'failed' if os.path.exists(sf)
                      else 'pending')
            cards.append({
                'id': pid, 'status': status, 'fails': n,
                'log_tail': read_tail(os.path.join(report, 'logs', pid + '.log'), 3),
                'last_verdict': json.load(open(os.path.join(sdir, pid + '.last-verdict.json'),
                                               encoding='utf-8'))
                if os.path.exists(os.path.join(sdir, pid + '.last-verdict.json')) else None,
            })
    drafts = sorted(os.listdir(pending_dir)) if os.path.isdir(pending_dir) else []

    action = None
    aj = os.path.join(control, 'action.json')
    if os.path.exists(aj):
        action = json.load(open(aj, encoding='utf-8'))

    archive_dir = os.path.join(control, 'actions')
    archive = sorted(os.listdir(archive_dir))[-10:] if os.path.isdir(archive_dir) else []

    commits = git_lines('git log --oneline -10', repo)
    runner_tail = read_tail(os.path.join(report, 'logs', 'runner.log'), 12)
    stop = os.path.exists(os.path.join(sdir, '.stop'))
    complete = os.path.exists(os.path.join(sdir, '.complete'))
    dirty = [l for l in git_lines('git status --porcelain', repo) if l]

    done = sum(1 for c in cards if c['status'] == 'done')
    failed = sum(1 for c in cards if c['status'] == 'failed')
    pending = sum(1 for c in cards if c['status'] == 'pending')

    # un-diagnosed queue: .failed without .diagnosed marker newer than it
    undiagnosed = []
    for c in cards:
        if c['status'] != 'failed':
            continue
        m = os.path.join(sdir, c['id'] + '.diagnosed')
        f = os.path.join(sdir, c['id'] + '.failed')
        if not os.path.exists(m) or os.path.getmtime(m) < os.path.getmtime(f):
            undiagnosed.append(c['id'])

    # Dead-man switch: a runner cycle over a clean worktree takes minutes. A cycle
    # marker older than OMP_STALE_CYCLE_MIN (default 45) over a dirty worktree means
    # the cycle (or an omp child) died mid-run; the next flock acquisition only
    # clears it, and "stale lock from dead pid" returns 4 without resetting, so
    # nothing in the engine repairs it — surfacing it here is what makes it visible.
    current = os.path.join(sdir, '.runner-current')
    stale = []
    try:
        stale_min = int(cfg.get('OMP_STALE_CYCLE_MIN') or 45)
    except ValueError:
        stale_min = 45
    if os.path.exists(current) and dirty:
        age_min = (datetime.datetime.now().timestamp() - os.path.getmtime(current)) / 60.0
        if age_min > stale_min and 'cycle-start' in open(current, encoding='utf-8', errors='replace').read() \
                and 'cycle-end' not in open(current, encoding='utf-8', errors='replace').read():
            stale.append('cycle started %.0f min ago with a dirty worktree and no cycle-end '
                         '(runner died mid-run or omp child hung)' % age_min)

    return {'cfg': cfg, 'cards': cards, 'drafts': drafts, 'action': action, 'stale': stale,
            'archive': archive, 'commits': commits, 'runner_tail': runner_tail,
            'stop': stop, 'complete': complete, 'dirty': dirty,
            'done': done, 'failed': failed, 'pending': pending,
            'undiagnosed': undiagnosed,
            'ts': datetime.datetime.now().isoformat(timespec='seconds')}

def render_md(s):
    L = []
    L.append('# OMP 状态面板 — %s' % s['cfg']['PROJECT_ID'])
    L.append('生成时间: %s\n' % s['ts'])
    L.append('## 本轮统计')
    L.append('| 指标 | 值 |')
    L.append('|---|---|')
    L.append('| 卡片完成 | %d |' % s['done'])
    L.append('| 卡片失败 | %d |' % s['failed'])
    L.append('| 待执行 | %d |' % s['pending'])
    L.append('| 未诊断 .failed | %s |' % (', '.join(s['undiagnosed']) or '无'))
    L.append('| stop 令牌 | %s |' % ('是' if s['stop'] else '否'))
    L.append('| 说明书完成 | %s |' % ('是' if s['complete'] else '否'))
    L.append('| 脏工作树 | %s |' % ('; '.join(s['dirty']) or '干净'))
    L.append('| 守护告警 | %s |\n' % ('; '.join(s['stale']) or '无'))
    L.append('## 卡片总览')
    L.append('| 卡片 | 状态 | 连败 | 最近裁决 | 日志尾部 |')
    L.append('|---|---|---|---|---|')
    for c in s['cards']:
        lv = c['last_verdict']
        lvs = '%s / %s' % (lv.get('verdict'), str(lv.get('root_cause', ''))[:60]) if lv else '-'
        lt = ' / '.join(c['log_tail'][-1:]) or '-'
        L.append('| %s | %s | %d | %s | %s |' % (c['id'], c['status'], c['fails'], lvs, lt))
    if s['drafts']:
        L.append('\n## 待人工批准草案')
        for d in s['drafts']:
            L.append('- %s' % d)
    L.append('\n## 当前 action.json')
    L.append('```json\n%s\n```\n' % (json.dumps(s['action'], ensure_ascii=False, indent=1)
                                     if s['action'] else '(无)'))
    L.append('## 最近归档裁决')
    L.append('\n'.join('- %s' % a for a in s['archive']) or '无')
    L.append('\n## 最近 10 条 commit')
    L.append('```')
    L.append('\n'.join(s['commits']) or '(无)')
    L.append('```')
    L.append('\n## runner.log 尾部')
    L.append('```')
    L.append('\n'.join(s['runner_tail']) or '(空)')
    L.append('```')
    return '\n'.join(L)

def render_html(s):
    rows = ''
    for c in s['cards']:
        lv = c['last_verdict']
        lvs = html.escape('%s / %s' % (lv.get('verdict'), str(lv.get('root_cause', ''))[:80])) if lv else '-'
        badge = {'done': '✅', 'failed': '❌', 'pending': '⏳'}[c['status']]
        rows += ('<tr><td>%s</td><td>%s %s</td><td>%d</td><td>%s</td></tr>\n'
                 % (html.escape(c['id']), badge, c['status'], c['fails'], lvs))
    stats = [('完成', s['done']), ('失败', s['failed']), ('待执行', s['pending']),
             ('stop', '是' if s['stop'] else '否'),
             ('说明书完成', '是' if s['complete'] else '否'),
             ('脏树', html.escape('; '.join(s['dirty']) or '干净')),
             ('守护告警', html.escape('; '.join(s['stale']) or '无'))]
    srows = ''.join('<div class="stat"><div class="k">%s</div><div class="v">%s</div></div>'
                    % (html.escape(str(k)), html.escape(str(v))) for k, v in stats)
    page = '''<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="60">
<title>OMP 状态 - %s</title>
<style>
 body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:24px}
 h1{font-size:20px} .stats{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
 .stat{background:#1d1d1f;border-radius:10px;padding:12px 18px;min-width:90px}
 .stat .k{font-size:12px;color:#999}.stat .v{font-size:20px;font-weight:600}
 table{border-collapse:collapse;width:100%%;margin-top:12px}
 td,th{border-bottom:1px solid #333;padding:6px 10px;text-align:left;font-size:14px}
 th{color:#888;font-size:12px}
 code,pre{background:#1d1d1f;padding:8px;border-radius:8px;overflow:auto}
 .ts{color:#777;font-size:12px}
</style></head><body>
<h1>OMP 状态面板 — %s</h1>
<div class="ts">生成 %s (每 60s 自动刷新)</div>
<div class="stats">%s</div>
<h2>卡片总览</h2>
<table><tr><th>卡片</th><th>状态</th><th>连败</th><th>最近裁决</th></tr>%s</table>
<h2>当前 action.json</h2><pre>%s</pre>
<h2>最近 10 条 commit</h2><pre>%s</pre>
<h2>runner.log 尾部</h2><pre>%s</pre>
</body></html>''' % (html.escape(s['cfg']['PROJECT_ID']), html.escape(s['cfg']['PROJECT_ID']),
                   s['ts'], srows, rows,
                   html.escape(json.dumps(s['action'], ensure_ascii=False, indent=1)
                               if s['action'] else '(无)'),
                   html.escape('\n'.join(s['commits']) or '(无)'),
                   html.escape('\n'.join(s['runner_tail']) or '(空)'))
    return page

def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    want_json = '--json' in sys.argv
    if not args:
        sys.exit('usage: omp_status.py <config.env> [--json]')
    cfg = load_env(args[0])
    s = collect(cfg)
    if want_json:
        print(json.dumps(s, ensure_ascii=False, indent=1))
        return
    report = cfg.get('REPORT_DIR', cfg['REPO_DIR'] + '/report')
    md_path = os.path.join(report, 'STATUS.md')
    html_path = os.path.join(report, 'STATUS.html')
    md = render_md(s)
    htm = render_html(s)
    tmp1, tmp2 = md_path + '.tmp', html_path + '.tmp'
    open(tmp1, 'w', encoding='utf-8').write(md)
    open(tmp2, 'w', encoding='utf-8').write(htm)
    os.replace(tmp1, md_path)
    os.replace(tmp2, html_path)
    print('STATUS-REFRESHED %s %s' % (md_path, html_path))

if __name__ == '__main__':
    main()
