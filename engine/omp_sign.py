#!/usr/bin/env python3
"""Human approval for a planned card (action.json card_md signature).

card_md is the one path into an executable phase card, so the runner only accepts
it when the approver is signed with a key OMP cannot read. This is the only tool
that holds the key; the HTTP approve endpoint (orchestra face) does not — an
endpoint-signed approval would be worthless, since whatever process can write
action.json can also write the key.

Usage:
  omp_sign.py <config.env> approve <draft.md>   draft -> control/action.json (signed retry)
  omp_sign.py <config.env> sign <json-file>     add/replace sig in an existing
                                                action.json holding card_md
  omp_sign.py <config.env> rearm <phase-id>     signed retry of an EXISTING card:
                                                runs it again; no new card
  omp_sign.py <config.env> verify <draft.md>    check the key works and show sig

Key: $OMP_APPROVE_KEY_FILE (default ~/.omp-approve.key), mode 600, ASCII hex of
32 random bytes (64 chars), created on first use. Text, not raw binary: a raw key
may contain 0x00/0x0a, which shell and env vars cannot carry intact. peanut/orchestra
must never be able to read it.
"""
import datetime, hashlib, hmac, json, os, re, secrets, sys

DEFAULT_KEY = os.path.expanduser('~/.omp-approve.key')


def load_cfg(path):
    env = {}
    for line in open(path, encoding='utf-8'):
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        env[k.strip()] = re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)',
                                lambda m: env.get(m.group(1) or m.group(2),
                                                  os.environ.get(m.group(1) or m.group(2), '')), v)
    return env


def key_bytes(cfg):
    path = cfg.get('OMP_APPROVE_KEY_FILE') or DEFAULT_KEY
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as f:
            f.write(secrets.token_hex(32))
        print('created approval key %s (mode 600)' % path, file=sys.stderr)
    raw = open(path, 'rb').read().strip()
    try:
        k = bytes.fromhex(raw.decode('ascii'))
    except (UnicodeDecodeError, ValueError):
        sys.exit('approval key %s is not hex: regenerate it with '
                 'python3 -c "import secrets;print(secrets.token_hex(32))" > %s'
                 % (path, path))
    if len(k) != 32:
        sys.exit('approval key %s must be 64 hex chars (32 bytes)' % path)
    return k


# kind is the leading field of every payload, so a signature made for one verb
# can never verify as another: a cleared "re-run this card" cannot be replayed
# as a "roll this card back".
KIND_CARD = 'card'    # approve: a new card, bound to the card text itself
KIND_REARM = 'rearm'  # retry: re-run the card as it stands on disk
KIND_REVERT = 'revert'  # revert: roll back marked 'auto: <id>' commits
KIND_STOP = 'stop'    # stop: halt the cycle, bound to the human's own timestamp


def sig_of(key, ts, phase, card_md, kind=KIND_CARD):
    """ts/phase are bound too, so an approval cannot be replayed onto another card."""
    return hmac.new(key, ('%s\n%s\n%s\n%s' % (kind, ts, phase, hashlib.sha256(
        card_md.encode('utf-8')).hexdigest())).encode('utf-8'), hashlib.sha256).hexdigest()


def write_atomic(path, payload):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def write_revert(control, key, phase):
    """A revert names only the card: it rolls back whatever the runner itself
    landed for it, so there is no card text to bind — kind + ts + phase is the
    whole payload, and the ts comes from the human, not the card."""
    action = os.path.join(control, 'action.json')
    if os.path.exists(action):
        sys.exit('control/action.json already pending; runner consumes one at a time')
    ts = datetime.datetime.now().isoformat(timespec='seconds')
    write_atomic(action, {'action': 'revert', 'phase': phase, 'ts': ts,
                          'sig': sig_of(key, ts, phase, '', kind=KIND_REVERT)})
    print('REVERT %s -> action.json (signed)' % phase)
    return 0


def write_stop(control, key):
    """A stop names no card: it halts whatever the next cycle would do. The ts is
    the human's, so a stop signed for one moment cannot be replayed later."""
    action = os.path.join(control, 'action.json')
    if os.path.exists(action):
        sys.exit('control/action.json already pending; runner consumes one at a time')
    ts = datetime.datetime.now().isoformat(timespec='seconds')
    write_atomic(action, {'action': 'stop', 'phase': 'stop', 'ts': ts,
                          'sig': sig_of(key, ts, 'stop', '', kind=KIND_STOP)})
    print('STOP -> action.json (signed at %s)' % ts)
    return 0


def card_of(path):
    text = open(path, encoding='utf-8').read()
    return re.sub(r'\A<!--.*?-->\s*', '', text, flags=re.S)


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    cfg = load_cfg(sys.argv[1])
    verb, arg = sys.argv[2], sys.argv[3]
    control = cfg.get('CONTROL_DIR') or os.path.join(cfg['REPO_DIR'], 'control')
    key = key_bytes(cfg)
    action = os.path.join(control, 'action.json')

    if verb == 'approve':
        phase = re.sub(r'^\d{8}-\d{6}-', '', os.path.basename(arg))
        phase = re.sub(r'\.md$', '', phase)
        if not re.match(r'^[0-9]{2}[a-z]?-.+', phase):
            sys.exit('draft name does not carry a phase id: %s' % arg)
        if os.path.exists(action):
            sys.exit('control/action.json already pending; runner consumes one at a time')
        card = card_of(arg)
        ts = datetime.datetime.now().isoformat(timespec='seconds')
        write_atomic(action, {'action': 'retry', 'phase': phase, 'card_md': card,
                              'ts': ts, 'sig': sig_of(key, ts, phase, card)})
        print('APPROVED %s -> action.json (signed)' % phase)
        return 0

    if verb == 'sign':
        a = json.load(open(arg, encoding='utf-8-sig'))
        if not a.get('card_md'):
            sys.exit('%s has no card_md to sign' % arg)
        a.setdefault('action', 'retry')
        if not a.get('ts'):
            a['ts'] = datetime.datetime.now().isoformat(timespec='seconds')
        a['sig'] = sig_of(key, a['ts'], a['phase'], a['card_md'])
        write_atomic(action if os.path.abspath(arg) == os.path.abspath(action) else arg, a)
        print('SIGNED %s (%s)' % (a['phase'], arg))
        return 0

    if verb == 'rearm':
        # re-running an existing card: signature binds the LIVE card on disk
        phase = arg
        cardf = os.path.join(control, 'phases', phase + '.md')
        if not os.path.isfile(cardf):
            sys.exit('no such card: %s' % cardf)
        if os.path.exists(action):
            sys.exit('control/action.json already pending; runner consumes one at a time')
        live = open(cardf, encoding='utf-8').read()
        ts = datetime.datetime.now().isoformat(timespec='seconds')
        write_atomic(action, {'action': 'retry', 'phase': phase, 'ts': ts,
                              'sig': sig_of(key, ts, phase, live, kind=KIND_REARM)})
        print('REARM %s -> action.json (signed; card text as on disk)' % phase)
        return 0

    if verb == 'revert':
        return write_revert(control, key, arg)

    if verb == 'stop':
        # argv[3] is accepted for symmetry ("stop <why>") and only logged
        if arg not in ('now', '-', '--'):
            print('note: %r is not a state the runner uses; stopping now' % arg)
        return write_stop(control, key)

    if verb == 'verify':
        card = card_of(arg)
        print('key ok; a signature for this draft would be %s' %
              sig_of(key, 'ts', 'id', card)[:16] + '…')
        return 0

    sys.exit('unknown verb %r' % verb)


if __name__ == '__main__':
    sys.exit(main())
