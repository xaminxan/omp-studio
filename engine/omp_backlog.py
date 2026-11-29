#!/usr/bin/env python3
# OMP backlog planner: architecture doc -> the next five-section card, no LLM.
# Usage: omp_backlog.py <config.env> [--status]
#
# Why this exists next to omp_plan.py (which stays untouched): the MaxKB planner
# re-derives one card per invocation and its output drifts between runs; a whole
# architecture needs an ordered, human-reviewed backlog instead. This planner
# consumes a fixed data file and emits exactly one card per call.
#
# Backlog format (<REPO_DIR>/docs/omp-backlog.json):
#   {"items": [{"phase": "NN-name", "title": ..., "depends": ["NN-other", ...],
#               "notes": "...", "card": "...markdown with the five sections..."}]}
# Rules:
#   - first item whose depends[] are all .done and which has no .done/.failed
#   - omp_plan.py still writes report/state/.plan-last.json (same contract the
#     runner greps for `"done": true`); on success the runner sees the new draft
#     in report/state/drafts/ and ingests it as usual
#   - never writes control/ ; drafts wait for the runner's ingest step
#   - a card whose 允许改动 grants control/, report/, tests/ or run_tests.py is
#     rejected before it can reach the runner
import datetime, json, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def load_env(path):
    env = {}
    for line in open(path, encoding='utf-8').readlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]

        def _sub(m):
            name = m.group(1) or m.group(2)
            return env.get(name, os.environ.get(name, ''))
        v = re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)', _sub, v)
        env[k.strip()] = v
    return env

def backlog_path(cfg, repo_dir):
    return cfg.get('BACKLOG_FILE') or os.path.join(repo_dir, 'docs', 'omp-backlog.json')

def load_items(path):
    data = json.load(open(path, encoding='utf-8'))
    items = data['items']
    seen = set()
    for it in items:
        ph = it.get('phase', '')
        if not re.match(r'^[0-9]{2}[a-z]?-.+', ph):
            sys.exit('BAD backlog: phase %r must match NN[x]-name' % ph[:60])
        if ph in seen:
            sys.exit('BAD backlog: duplicate phase %s' % ph)
        seen.add(ph)
        for sec in ('目标', '允许改动', '必须遵守', '完成证据', '禁止'):
            if not re.search(r'^#+ ?' + sec + r'[ \t]*$', it.get('card', ''), re.M):
                sys.exit('BAD backlog: %s card missing section %s' % (ph, sec))
    for it in items:
        for d in it.get('depends', []):
            if d not in seen:
                sys.exit('BAD backlog: %s depends on unknown %s' % (it['phase'], d))
    return items

def card_rejection(card):
    m = re.search(r'^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)', card, re.S | re.M)
    sec = (m.group(1) if m else '').strip()
    if not sec:
        return '允许改动 empty'
    # 只放行与规划器/runner 同一口径的那一行证据落点(report/evidence/<id>.md),其余 read-only 照旧拒绝
    import omp_plan_next as pn
    rest = '\n'.join(l for l in sec.splitlines() if not pn.EVIDENCE_LINE_RE.match(l.strip()))
    if re.search(r'tests[/.]|run_tests\.py|^\s*[-*]?\s*(control|report)/', rest, re.M):
        return '允许改动 grants control/, report/ or the gate'
    return ''

def card_ok(card):
    """True when the five sections are present and the card grants no gate files."""
    for sec in ('目标', '允许改动', '必须遵守', '完成证据', '禁止'):
        if not re.search(r'^#+ ?' + sec + r'[ \t]*$', card or '', re.M):
            return False
    return not card_rejection(card)


def is_done(state_dir, ph):
    return os.path.exists(os.path.join(state_dir, ph + '.done'))

def complete(items, state_dir):
    """Completion predicate next to the picker, not a re-implementation in bash.
    被拆掉的父卡永远不会 .done（SPLIT_CARD 把 .failed 留在原地，子卡接手它的
    依赖）：父卡有 sibling 子卡时，该子卡全 .done 就算父卡完成。依赖解析用同一口径，
    否则 waiting 永远非空、后续卡永远发不出来。"""
    subs = {it['phase']: [x['phase'] for x in items
                          if x['phase'] != it['phase'] and x['phase'].startswith(it['phase'])]
            for it in items}
    def done(ph):
        if is_done(state_dir, ph):
            return True
        return bool(subs.get(ph)) and all(is_done(state_dir, s) for s in subs[ph])
    return done, subs

def pick(items, state_dir):
    done, subs = complete(items, state_dir)
    for it in items:
        ph = it['phase']
        if done(ph):
            continue
        if os.path.exists(os.path.join(state_dir, ph + '.failed')):
            return None, 'BLOCKED %s has .failed, awaiting diagnosis' % ph
        waiting = [d for d in it.get('depends', []) if not done(d)]
        if waiting:
            return None, 'BLOCKED %s waits on %s' % (ph, ','.join(waiting))
        return it, ''
    return None, 'DONE every backlog item is .done'

def main():
    if len(sys.argv) < 2:
        sys.exit('usage: omp_backlog.py <config.env> [--status] [--waiting PHASE] [--gap]')
    cfg = load_env(sys.argv[1])
    repo_dir = cfg.get('REPO_DIR', '')
    report_dir = cfg.get('REPORT_DIR') or os.path.join(repo_dir, 'report')
    state_dir = os.path.join(report_dir, 'state')
    path = backlog_path(cfg, repo_dir)
    # --waiting PHASE: the runner's dependency gate. Prints the unmet depends
    # (comma separated) and exits 0 when the card must wait, prints nothing and
    # exits 1 when it may run. A phase absent from the backlog, or a missing
    # backlog, never blocks a hand-placed card.
    # --gap: 说明书里"已 done 卡覆盖的条目"中，仍有未 done 卡主动声明要交付（完成证据
    # 提到该条目)的——说明上一批卡实际没兑现。打印该条目；无则输出空并 exit 1。
    if '--gap' in sys.argv[1:]:
        spec = cfg.get('SPEC_FILE', '')
        if not spec or not os.path.exists(spec):
            sys.exit(1)
        items = load_items(path)
        done, _ = complete(items, state_dir)
        live = [(x['phase'], x.get('card') or '') for x in items if not done(x['phase'])]
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import omp_plan_next as pn
        done_cards = [(x['phase'], x.get('card') or '') for x in items if done(x['phase'])]
        cov = pn.coverage(open(spec, encoding='utf-8', errors='replace').read(), done_cards)
        for it_ in cov['items']:
            if not it_['cards']:
                continue
            want = [ph for ph, ct in live if it_['section'] in ct]
            if want:
                print('%s | 由 %s 声称交付，但仍有 %s 未完成' % (it_['section'][:80],
                                                          ','.join(it_['cards']), ','.join(want)))
                sys.exit(0)
        sys.exit(1)
    if '--waiting' in sys.argv[1:]:
        try:
            phase = sys.argv[sys.argv.index('--waiting') + 1]
        except IndexError:
            sys.exit('--waiting requires a phase id')
        if not os.path.exists(path):
            sys.exit(1)
        items = load_items(path)
        done, subs = complete(items, state_dir)
        item = next((x for x in items if x['phase'] == phase), None)
        if item is None:
            sys.exit(1)
        waiting = [d for d in item.get('depends', []) if not done(d)]
        if not waiting:
            sys.exit(1)
        print(','.join(waiting))
        sys.exit(0)
    if not os.path.exists(path):
        # 没有兜底：run-phases.sh 只跑 $PLAN_CMD（本脚本），从不调用
        # MAXKB_PLAN_CMD；那条「runner falls back to omp_plan.py」是
        # legacy/run-phases.sh.v1 时代的说法，现在不存在。exit 1 会让 runner
        # 记 "planner invocation failed, backoff 30min"，于是永远无卡。
        print('BACKLOG-MISSING %s' % path)
        sys.exit(1)
    items = load_items(path)
    it, msg = pick(items, state_dir)
    if '--status' in sys.argv[1:]:
        done, _ = complete(items, state_dir)
        for x in items:
            mark = 'done' if done(x['phase']) else (
                'failed' if os.path.exists(os.path.join(state_dir, x['phase'] + '.failed')) else 'todo')
            print('%-34s %-6s %s' % (x['phase'], mark, x.get('title', '')))
        print(msg)
        return
    last = os.path.join(state_dir, '.plan-last.json')
    os.makedirs(state_dir, exist_ok=True)
    if it is None:
        if msg.startswith('DONE'):
            # 卡写完 ≠ 说明书交付完：这里只说明"写下来的卡都过了"。
            # 说明书是否交付完成由 --check-coverage (确定性) 与续建规划器裁决，
            # .complete 归 runner 写。'done': true 让 runner 转去续建规划器。
            with open(last + '.tmp', 'w', encoding='utf-8') as f:
                json.dump({'done': True, 'next_phase': '', 'card_md': '',
                           'confidence': 1.0, 'root_cause': 'every backlog card has .done; '
                           'spec coverage is decided by omp_plan_next.py'}, f, ensure_ascii=False, indent=1)
            os.replace(last + '.tmp', last)
            print('BACKLOG-DRAINED')
            return
        with open(last + '.tmp', 'w', encoding='utf-8') as f:
            json.dump({'done': False, 'next_phase': '', 'card_md': '',
                       'confidence': 0.0, 'root_cause': msg}, f, ensure_ascii=False, indent=1)
        os.replace(last + '.tmp', last)
        print('BACKLOG-' + msg.split()[0] + ' ' + msg)
        return
    why = card_rejection(it['card'])
    if why:
        with open(last + '.tmp', 'w', encoding='utf-8') as f:
            json.dump({'done': False, 'next_phase': it['phase'], 'card_md': '',
                       'confidence': 0.0, 'root_cause': why}, f, ensure_ascii=False, indent=1)
        os.replace(last + '.tmp', last)
        print('BACKLOG-REJECTED %s: %s' % (it['phase'], why))
        return
    card = it['card'].rstrip('\n') + '\n'
    with open(last + '.tmp', 'w', encoding='utf-8') as f:
        json.dump({'done': False, 'next_phase': it['phase'], 'card_md': card,
                   'confidence': 1.0, 'root_cause': it.get('notes', ''),
                   '_raw': card, '_phase': it['phase']},
                  f, ensure_ascii=False, indent=1)
    os.replace(last + '.tmp', last)
    ddir = os.path.join(state_dir, 'drafts')
    os.makedirs(ddir, exist_ok=True)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    dst = os.path.join(ddir, '%s-%s.md' % (stamp, re.sub(r'[^A-Za-z0-9_.-]', '_', it['phase'])))
    with open(dst, 'w', encoding='utf-8') as f:
        f.write('<!-- backlog draft %s; ingest promotes it to control/phases/ -->\n\n' % it['phase'])
        f.write(card)
    print('BACKLOG-DRAFT %s -> %s' % (it['phase'], dst))

if __name__ == '__main__':
    main()
