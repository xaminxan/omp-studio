#!/usr/bin/env python3
"""OMP watchdog: keeps an unattended project moving when the engine itself is the
thing that stalled. Everything else (retry, widen, split, hints) is deliberate;
this file only exists for the failure classes where no engine component would
ever act again. Every repair is logged to report/logs/watchdog.log with the
evidence that triggered it, and says which human guarantee it overrides.

Usage: omp_watchdog.py <config.env> [--dry] [--once]

Repairs, in order, at most one per invocation:
  R1 dead cycle   `.runner-current` says cycle-start with no cycle-end, its mtime
                  is older than STALE_CYCLE_MIN (default 45), the lock holder pid
                  is gone and the worktree is dirty. Reset to HEAD (report/ and
                  control/ are gitignored, state survives) and drop the stale lock.
                  -> overrides "a dead cycle waits for the next tick" because the
                     next tick returns 4 (stale lock) without resetting.
  R2 driver lost  no cycle since last cycle-end + STALE_CYCLE_MIN and no lock held,
                  but cards are still runnable (or a .failed is undiagnosed).
                  Fires a DETACHED run-phases.sh cycle; the runner's own flock
                  makes a duplicate harmless.
                  -> overrides "reboot is the user's action" only in the sense
                     that the missing timer is replaced by a self-restarting pulse.
  R3 dispatch lost a .failed sits undiagnosed (or diagnosed+rearmed) with no
                  cycle running for STALE_CYCLE_MIN. Runs omp_dispatch.py --once.
                  dispatch only writes a signed action.json; the runner consumes it.
"""
from __future__ import annotations
import datetime
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ORCH = os.path.dirname(HERE)
sys.path.insert(0, HERE)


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
        v = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                   lambda m: env.get(m.group(1) or m.group(2), os.environ.get(m.group(1) or m.group(2), "")),
                   v)
        env[k.strip()] = v
    return env


def git(repo: str, *a: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True)


def lock_path(repo: str) -> str:
    real = os.path.realpath(repo)
    import hashlib
    return "/tmp/omp-orchestrator-%s.lock" % hashlib.md5(real.encode()).hexdigest()


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def cycle_state(state_dir: str) -> tuple[str, float]:
    """('running'|'idle'|'none', age_minutes of the last cycle-start)."""
    p = os.path.join(state_dir, ".runner-current")
    if not os.path.exists(p):
        return "none", 1e9
    txt = open(p, encoding="utf-8", errors="replace").read()
    age = (time.time() - os.path.getmtime(p)) / 60.0
    if "cycle-start" in txt and "cycle-end" not in txt:
        return "running", age
    return "idle", age


def lock_holder(repo: str) -> int:
    p = lock_path(repo) + ".pid"
    try:
        return int(open(p, encoding="ascii").read().strip() or 0)
    except (OSError, ValueError):
        return 0


def runnable_work(cfg_path: str) -> str:
    """Non-empty when the runner would actually do something this cycle."""
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "omp_backlog.py"), cfg_path],
                           capture_output=True, text=True, timeout=120)
    except Exception as e:  # noqa: BLE001 - any planner failure is "unknown, don't fire"
        return ""
    out = (r.stdout or "").strip()
    # BACKLOG-DRAFT: a ready card.  BACKLOG-DRAINED: every written card is done
    # but the spec is not verified delivered yet — the runner still has work
    # (continuation planner), so losing that pulse must not go unnoticed.
    if out.startswith(("BACKLOG-DRAFT", "BACKLOG-DRAINED")):
        return out.splitlines()[0]
    return ""


def undiagnosed(cfg: dict) -> list[str]:
    report = cfg.get("REPORT_DIR") or os.path.join(cfg["REPO_DIR"], "report")
    sdir = os.path.join(report, "state")
    out = []
    for fn in sorted(os.listdir(sdir)) if os.path.isdir(sdir) else []:
        if not fn.endswith(".failed"):
            continue
        pid = fn[: -len(".failed")]
        f = os.path.join(sdir, fn)
        if os.path.exists(os.path.join(sdir, pid + ".done")):
            continue
        d = os.path.join(sdir, pid + ".diagnosed")
        if os.path.exists(d) and os.path.getmtime(d) >= os.path.getmtime(f):
            continue
        out.append(pid)
    return out


def main() -> int:
    argv = sys.argv[1:]
    dry = "--dry" in argv
    pos = [a for a in argv if not a.startswith("--")]
    if not pos:
        sys.exit("usage: omp_watchdog.py <config.env> [--dry]")
    cfg_path = pos[0]
    cfg = load_env(cfg_path)
    repo = cfg["REPO_DIR"]
    report = cfg.get("REPORT_DIR") or os.path.join(repo, "report")
    control = cfg.get("CONTROL_DIR") or os.path.join(repo, "control")
    sdir = os.path.join(report, "state")
    logp = os.path.join(report, "logs", "watchdog.log")
    try:
        stale_min = float(cfg.get("OMP_STALE_CYCLE_MIN") or 45)
    except ValueError:
        stale_min = 45.0

    def say(msg: str) -> None:
        line = "[%s] [%s] %s" % (datetime.datetime.now().strftime("%F %T"), cfg.get("PROJECT_ID", "?"), msg)
        print(line)
        if not dry:
            os.makedirs(os.path.dirname(logp), exist_ok=True)
            with open(logp, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    if os.path.exists(os.path.join(sdir, ".stop")):
        say("stop token present, watchdog stands down (rm state/.stop to re-arm)")
        return 0

    cstate, age = cycle_state(sdir)
    holder = lock_holder(repo)
    alive = pid_alive(holder)

    # R1: the cycle process (or its omp child) died mid-run.
    if cstate == "running" and age > stale_min and not alive:
        dirty = [l for l in git(repo, "status", "--porcelain").stdout.splitlines() if l.strip()]
        say("R1 dead cycle: cycle-start %.0f min ago, holder pid %s dead, dirty=%s"
            % (age, holder or "?", dirty[:6]))
        if dry:
            return 0
        head = git(repo, "rev-parse", "HEAD").stdout.strip()
        git(repo, "reset", "-q", "--hard", head)
        git(repo, "clean", "-fdq", "-e", "control", "-e", "report")
        for p_ in (lock_path(repo), lock_path(repo) + ".pid"):
            try:
                os.remove(p_)
            except OSError:
                pass
        if git(repo, "status", "--porcelain").stdout.strip():
            say("R1 reset left the worktree dirty, refusing to fire the next cycle")
            return 5
        say("R1 repaired: worktree reset to %s, stale lock dropped" % head[:8])
        try:
            os.remove(os.path.join(sdir, ".runner-current"))
        except OSError:
            pass

    # R2: nothing is driving the cycle.
    cstate, age = cycle_state(sdir)
    if cstate != "running" and age > stale_min and not alive:
        work = runnable_work(cfg_path)
        und = undiagnosed(cfg)
        if work or und:
            say("R2 driver lost: last cycle-end %.0f min ago, nothing running, work=%s undiagnosed=%s"
                % (age, work or "-", ",".join(und) or "-"))
            if not dry:
                audit = os.path.join(control, "actions", "%s-watchdog-fire.log" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
                os.makedirs(os.path.dirname(audit), exist_ok=True)
                pid = os.fork()
                if pid == 0:  # detached: survives this oneshot's exit
                    os.setsid()
                    fd = os.open(os.path.join(report, "logs", "runner.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                    os.dup2(fd, 1)
                    os.dup2(fd, 2)
                    open(audit, "w", encoding="utf-8").write("watchdog fired cycle at %s\n" % datetime.datetime.now().isoformat())
                    os.execv("/bin/bash", ["/bin/bash", os.path.join(ORCH, "run-phases.sh"), cfg_path])
                say("R2 repaired: detached cycle fired (pid %d, audit %s)" % (pid, os.path.basename(audit)))
            return 0

    # R3: failures nobody is diagnosing (dispatch timer missing or died).
    if cstate != "running" and age > stale_min and not alive:
        und = undiagnosed(cfg)
        if und:
            say("R3 dispatch lost: undiagnosed %s" % ",".join(und))
            if not dry:
                subprocess.run([sys.executable, os.path.join(HERE, "omp_dispatch.py"), cfg_path, "--once"],
                               timeout=1800, check=False)
            return 0

    say("healthy: cycle=%s last-start %.0f min ago holder=%s alive=%s"
        % (cstate, age, holder or "?", alive))
    return 0


if __name__ == "__main__":
    sys.exit(main())
