"""OMP Studio orchestration service — standalone multi-project control plane."""
from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from core_types import Ctx

log = logging.getLogger("omp_studio.service")

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("OMP_STUDIO_DATA") or (ROOT / "data"))
HIDDEN_FILE = DATA_DIR / "hidden-projects.json"
DEFAULT_ENGINE = ROOT
ENGINE_ENV = "OMP_HOME"

CARD_RE = re.compile(r"^[0-9]{2}[a-z]?-.+")
DRAFT_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-([0-9]{2}[a-z]?-.+)\.md$")
PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PHASE_NUM_RE = re.compile(r"^([0-9]{2})[a-z]?-")


def _resolve_omp_bin() -> str:
    env_bin = os.environ.get("OMP_BIN", "").strip()
    if env_bin:
        return env_bin
    found = shutil.which("omp")
    if found:
        return found
    for cand in (
        ROOT.parent / "oh-my-pi" / "bin" / "omp",
        Path.home() / ".local" / "bin" / "omp",
    ):
        if cand.is_file():
            return str(cand)
    return "omp"


def _build_unit_path(omp_bin: str) -> str:
    dirs: list[str] = []
    if omp_bin and omp_bin.startswith("/"):
        dirs.append(omp_bin.rsplit("/", 1)[0] or "/")
    elif omp_bin and os.path.isabs(omp_bin):
        dirs.append(str(Path(omp_bin).parent))
    extra = os.environ.get("OMP_EXTRA_PATH", "").strip()
    if extra:
        dirs.extend(p for p in extra.split(os.pathsep) if p)
    home_local = str(Path.home() / ".local" / "bin")
    if home_local.startswith("/"):
        dirs.append(home_local)
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if p and p.startswith("/"):
            dirs.append(p)
    dirs.extend(["/usr/local/bin", "/usr/bin", "/bin"])
    seen: set[str] = set()
    out: list[str] = []
    for d in dirs:
        if d and d not in seen:
            seen.add(d)
            out.append(d)
    return ":".join(out)


OMP_BIN_DEFAULT = _resolve_omp_bin()
SECTIONS = ("目标", "允许改动", "必须遵守", "完成证据", "禁止")
_HEADING = r"^#+ ?%s[ \t]*$"
_ALLOW = re.compile(r"^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)", re.S | re.M)
HEARTBEAT_SECONDS = 900
DIRECTIVE_TIMEOUT = 900
FACTORY_TIMEOUT = 600
FACTORY_ASYNC_TIMEOUT = 1500
BACKLOG_FILE = "docs/omp-backlog.json"

CONTROLS = {
    "stop": (".stop", "create"),
    "resume": (".stop", "remove"),
    "halt": (".stalled", "create"),
    "resume-halt": (".stalled", "remove"),
    "enable": ("both", "remove"),
}


class OrchestraError(RuntimeError):
    def __init__(self, error_code: str, message: str, status: int = 502):
        super().__init__(message)
        self.error_code = error_code
        self.status = status


class EngineMissing(OrchestraError):
    def __init__(self, message: str = "编排引擎缺失或不是编排引擎目录"):
        super().__init__("engine_missing", message, 503)


def engine_home() -> Path:
    want = os.environ.get(ENGINE_ENV, "").strip()
    cands = [Path(want)] if want else []
    cands += [ROOT, DEFAULT_ENGINE, ROOT.parent / "omp-orchestrator"]
    for home in cands:
        if (home / "run-phases.sh").is_file():
            cfg_dir = home / "configs"
            if not cfg_dir.is_dir() and (home / "engine").is_dir():
                try:
                    cfg_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            if cfg_dir.is_dir():
                return home
    raise EngineMissing(f"找不到编排引擎（候选：{[str(c) for c in cands]}）")


def _load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}

    def sub(m: re.Match) -> str:
        name = m.group(1) or m.group(2)
        return out.get(name) or os.environ.get(name, "")

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        v = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", sub, v)
        out[k.strip()] = v
    return out


def _hidden_file() -> Path:
    env_dir = os.environ.get("OMP_STUDIO_DATA", "").strip()
    if env_dir:
        return Path(env_dir) / "hidden-projects.json"
    return HIDDEN_FILE


def _load_hidden() -> dict[str, dict]:
    p = _hidden_file()
    try:
        if not p.is_file():
            return {}
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_hidden(data: dict[str, dict]) -> None:
    _atomic_write(_hidden_file(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def project_configs(home: Path) -> list[Path]:
    return sorted(p for p in (home / "configs").glob("*.env") if p.is_file())


def _visible_configs(home: Path) -> list[Path]:
    hidden = _load_hidden()
    out: list[Path] = []
    for p in project_configs(home):
        pid = _load_env(p).get("PROJECT_ID") or p.stem
        if pid not in hidden:
            out.append(p)
    return out


def default_project_id(home: Path) -> str:
    hidden = _load_hidden()
    want = os.environ.get("OMP_DEFAULT_PROJECT", "").strip()
    if want and want not in hidden and (home / "configs" / f"{want}.env").is_file():
        return want
    found = _visible_configs(home)
    if not found:
        return ""
    env = _load_env(found[0])
    return env.get("PROJECT_ID") or found[0].stem


def project_config(home: Path, project: str | None = None) -> Path:
    proj = (project or "").strip()
    if proj:
        direct = home / "configs" / f"{proj}.env"
        if direct.is_file():
            return direct
        for p in project_configs(home):
            env = _load_env(p)
            if env.get("PROJECT_ID") == proj or p.stem == proj:
                return p
        raise OrchestraError("not_found", f"未知编排项目：{proj}", 404)
    want = os.environ.get("OMP_CONFIG", "").strip()
    if want and Path(want).is_file():
        return Path(want)
    def_id = default_project_id(home)
    if def_id:
        cfg = home / "configs" / f"{def_id}.env"
        if cfg.is_file():
            return cfg
    found = _visible_configs(home)
    if found:
        return found[0]
    if project_configs(home):
        raise OrchestraError("no_projects", "当前没有在页面展示的编排项目，请通过「＋ 添加项目目录」重新接入", 404)
    raise OrchestraError("no_projects", "当前还没有接入任何编排项目，请点击「＋ 添加项目目录」接入已有仓库或一键建仓", 404)


def _allowed_roots() -> list[Path]:
    raw = os.environ.get("OMP_FACTORY_ROOT", "").strip()
    if not raw:
        return [ROOT.parent.resolve()]
    sep = ";" if (os.name == "nt" and ";" in raw) else ":"
    roots = [Path(p.strip()).expanduser().resolve() for p in raw.split(sep) if p.strip()]
    return roots or [ROOT.parent.resolve()]


def _allowed_root() -> Path:
    return _allowed_roots()[0]


def _resolve_under_root(raw: str) -> Path:
    roots = _allowed_roots()
    path = Path(str(raw or "")).expanduser().resolve()
    for root in roots:
        if path != root and path.is_relative_to(root):
            return path
    roots_txt = ", ".join(str(r) for r in roots)
    raise OrchestraError("bad_input", f"路径必须位于允许工作区 {roots_txt} 的子目录下：{raw}", 400)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _restore_backlog(path: Path, original: bytes | None) -> None:
    if original is None:
        path.unlink(missing_ok=True)
    else:
        _atomic_write_bytes(path, original)


def _proc(cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 127, "", f"{type(e).__name__}: {e}")


def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OrchestraError("git_error", f"git {' '.join(args)} 失败：{e}", 502)


def _ensure_git_safe_directory(repo: Path) -> None:
    repo_str = str(repo.resolve())
    chk = _proc(["git", "config", "--global", "--get-all", "safe.directory"], timeout=10)
    existing = {ln.strip() for ln in (chk.stdout or "").splitlines() if ln.strip()}
    if repo_str in existing or "*" in existing:
        return
    need = False
    try:
        if repo.stat().st_uid != os.getuid():
            need = True
    except OSError:
        pass
    if not need and (repo / ".git").exists():
        st = _proc(["git", "-C", repo_str, "status", "--porcelain"], timeout=10)
        if "dubious ownership" in (st.stderr or ""):
            need = True
    if need:
        _proc(["git", "config", "--global", "--add", "safe.directory", repo_str], timeout=10)


def _ensure_gitignore(repo: Path) -> bool:
    gi = repo / ".gitignore"
    required = ["/control/", "/report/"]
    lines = gi.read_text(encoding="utf-8", errors="replace").splitlines() if gi.is_file() else []
    existing = set(lines)
    missing = [r for r in required if r not in existing]
    if not missing and gi.is_file():
        return False
    new_lines = list(lines)
    if new_lines and new_lines[-1].strip():
        new_lines.append("")
    if not any("OMP" in ln for ln in new_lines):
        new_lines.append("# OMP Orchestrator runtime state")
    new_lines.extend(missing)
    _atomic_write(gi, "\n".join(new_lines).rstrip("\n") + "\n")
    return True


def _git_dirty(repo: Path, ignore: str = "") -> list[str]:
    _ensure_git_safe_directory(repo)
    proc = _git(repo, "status", "--porcelain", "-z")
    if proc.returncode != 0:
        raise OrchestraError("git_error", f"git status 失败：{(proc.stderr or proc.stdout).strip()[:400]}", 502)
    dirty: list[str] = []
    fields = (proc.stdout or "").split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        if status and status[0] in "RC" and i < len(fields):
            i += 1
        if ignore and path == ignore:
            continue
        dirty.append(entry)
    return dirty


def _git_worktree_summary(repo: Path) -> dict:
    if not (repo / ".git").exists():
        return {"is_git": False, "dirty": False, "count": 0, "files": []}
    try:
        dirty = _git_dirty(repo)
    except OrchestraError:
        return {"is_git": True, "dirty": False, "count": 0, "files": []}
    return {"is_git": True, "dirty": bool(dirty), "count": len(dirty), "files": dirty[:40]}


def _enqueue_lock(layout: "_Layout") -> Path:
    digest = hashlib.md5(str(layout.repo.resolve()).encode("utf-8")).hexdigest()
    return Path(f"/tmp/omp-studio-enqueue-{digest}.lock")


def _runner_units(pid: str, repo: Path, cfg: Path, home: Path) -> dict[str, str]:
    bash = "/bin/bash" if Path("/bin/bash").is_file() else "/usr/bin/bash"
    omp_bin = _resolve_omp_bin()
    env_block = (
        f"Environment=HOME={Path.home()}\n"
        f"Environment=PATH={_build_unit_path(omp_bin)}\n"
    )
    log_dir = repo / "report" / "logs"
    return {
        f"omp-runner-{pid}.service": f"""[Unit]
Description=OMP orchestrator runner ({pid}) - one 15-min cycle
After=network-online.target

[Service]
{env_block}Type=oneshot
WorkingDirectory={home}
ExecStart={bash} {home}/run-phases.sh {cfg}
StandardOutput=append:{log_dir}/runner.log
StandardError=append:{log_dir}/runner.log
TimeoutStartSec=150min
Nice=5
IOSchedulingClass=best-effort
IOSchedulingPriority=7
""",
        f"omp-runner-{pid}.timer": f"""[Unit]
Description=Trigger OMP {pid} runner every 15 min

[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
""",
    }



_OMP_ROLES = ("runner", "selfheal", "dispatch", "alert", "memory", "status", "watchdog")
_UNIT_NAME_RE = re.compile(
    r"^omp-(runner|selfheal|dispatch|alert|memory|status|watchdog)-([a-z0-9-]+)\.(timer|service)$"
)
_EXCLUDED_UNITS = {"omp-studio.service", "omp-runner.service", "omp-runner.timer"}


def _project_env_optional(pid: str) -> dict[str, str]:
    try:
        home = engine_home()
        cfg = project_config(home, pid)
        return _load_env(cfg)
    except (OrchestraError, OSError):
        return {}


def _project_unit_aliases(pid: str, env: dict[str, str] | None = None) -> set[str]:
    aliases = {pid}
    cfg_env = env if env is not None else _project_env_optional(pid)
    raw = str(cfg_env.get("SYSTEMD_ALIASES") or "").strip()
    if raw:
        for item in raw.split(","):
            s = item.strip()
            if s:
                aliases.add(s)
    return aliases


def _special_project_units(pid: str, env: dict[str, str] | None = None) -> dict[str, tuple[str, str]]:
    cfg_env = env if env is not None else _project_env_optional(pid)
    raw = str(cfg_env.get("EXTRA_SYSTEMD_UNITS") or "").strip()
    if not raw:
        return {}
    out: dict[str, tuple[str, str]] = {}
    for item in raw.split(","):
        unit = item.strip()
        if not unit:
            continue
        if unit.endswith(".timer"):
            kind, stem = "timer", unit[:-6]
        elif unit.endswith(".service"):
            kind, stem = "service", unit[:-8]
        else:
            continue
        role = stem[4:] if stem.startswith("omp-") else stem
        out[unit] = (kind, role or stem)
    return out


def _parse_unit_files(output: str) -> dict[str, str]:
    files: dict[str, str] = {}
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and (parts[0].endswith(".timer") or parts[0].endswith(".service")):
            files[parts[0]] = parts[1]
    return files


def _parse_units(output: str) -> dict[str, dict[str, str]]:
    units: dict[str, dict[str, str]] = {}
    for raw in (output or "").splitlines():
        line = raw.strip().lstrip("?").strip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) >= 4 and (parts[0].endswith(".timer") or parts[0].endswith(".service")):
            units[parts[0]] = {
                "load": parts[1],
                "active": parts[2],
                "sub": parts[3],
                "description": parts[4] if len(parts) > 4 else "",
            }
    return units


def _collect_systemd_snapshot() -> dict[str, dict]:
    snap: dict[str, dict] = {}
    for scope, prefix in (("user", ["systemctl", "--user"]), ("system", ["systemctl"])):
        p_files = _proc([*prefix, "list-unit-files", "omp-*", "--no-legend", "--no-pager"], timeout=10)
        p_units = _proc([*prefix, "list-units", "omp-*", "--all", "--no-legend", "--no-pager", "--plain"], timeout=10)
        available = (p_files.returncode == 0) or (p_units.returncode == 0)
        snap[scope] = {
            "available": available,
            "files": _parse_unit_files(p_files.stdout) if p_files.returncode == 0 else {},
            "units": _parse_units(p_units.stdout) if p_units.returncode == 0 else {},
        }
    return snap


def _match_project_unit(unit: str, pid: str, env: dict[str, str] | None = None) -> tuple[str, str] | None:
    if unit in _EXCLUDED_UNITS:
        return None
    special = _special_project_units(pid, env)
    if unit in special:
        return special[unit]
    m = _UNIT_NAME_RE.match(unit)
    if not m:
        return None
    role, suffix, kind = m.group(1), m.group(2), m.group(3)
    if suffix in _project_unit_aliases(pid, env):
        return (kind, role)
    return None


def _project_systemd_summary(pid: str, snapshot: dict[str, dict] | None = None) -> dict:
    snap = snapshot if snapshot is not None else _collect_systemd_snapshot()
    env = _project_env_optional(pid)
    rows: list[dict] = []
    for scope in ("user", "system"):
        sc = snap.get(scope) or {}
        files = sc.get("files") or {}
        loaded = sc.get("units") or {}
        names = sorted(set(files.keys()) | set(loaded.keys()))
        for unit in names:
            matched = _match_project_unit(unit, pid, env)
            if not matched:
                continue
            kind, role = matched
            uinfo = loaded.get(unit) or {}
            uf_state = files.get(unit, "")
            active_state = uinfo.get("active", "inactive")
            sub_state = uinfo.get("sub", "dead")
            is_active = active_state in ("active", "activating", "reloading")
            is_enabled = uf_state in ("enabled", "enabled-runtime", "linked", "linked-runtime")
            rows.append({
                "unit": unit,
                "scope": scope,
                "kind": kind,
                "role": role,
                "active_state": active_state,
                "sub_state": sub_state,
                "unit_file_state": uf_state,
                "active": is_active,
                "enabled": is_enabled,
            })

    timers = [r for r in rows if r["kind"] == "timer"]
    services = [r for r in rows if r["kind"] == "service"]
    timers_active = sum(1 for r in timers if r["active"])
    timers_enabled = sum(1 for r in timers if r["enabled"])
    services_active = sum(1 for r in services if r["active"])
    user_active = sum(1 for r in rows if r["scope"] == "user" and r["active"])
    system_active = sum(1 for r in rows if r["scope"] == "system" and r["active"])
    user_enabled = sum(1 for r in timers if r["scope"] == "user" and r["enabled"])
    system_enabled = sum(1 for r in timers if r["scope"] == "system" and r["enabled"])

    if not rows:
        state = "none"
    elif timers_active > 0 or services_active > 0:
        state = "running"
    elif timers_enabled > 0:
        state = "enabled_idle"
    else:
        state = "stopped"

    return {
        "state": state,
        "timers_active": timers_active,
        "timers_enabled": timers_enabled,
        "timers_total": len(timers),
        "services_active": services_active,
        "services_total": len(services),
        "user_active": user_active,
        "system_active": system_active,
        "user_enabled": user_enabled,
        "system_enabled": system_enabled,
        "units": rows,
    }


class _Layout:
    def __init__(self, project: str | None = None) -> None:
        self.home = engine_home()
        self.config = project_config(self.home, project)
        self.env = _load_env(self.config)
        self.repo = Path(self.env.get("REPO_DIR") or str(ROOT))
        self.project_id = self.env.get("PROJECT_ID") or self.config.stem
        self.control = Path(self.env.get("CONTROL_DIR") or self.repo / "control")
        self.report = Path(self.env.get("REPORT_DIR") or self.repo / "report")
        self.state = self.report / "state"
        self.pending = self.control / "inbox" / "pending"
        self.phases = self.control / "phases"
        self.action = self.control / "action.json"
        self.audit_log = self.state / "orchestra-audit.jsonl"
        self.backlog_file = self.repo / BACKLOG_FILE


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _tail(path: Path, n: int) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


def _planner_source(home: Path) -> str:
    try:
        return (home / "engine" / "omp_plan.py").read_text(encoding="utf-8")
    except OSError:
        return ""


_LITERAL = r"([rbuf]{0,2}'[^'\\]*(?:\\.[^'\\]*)*'|[rbuf]{0,2}\"[^\"\\]*(?:\\.[^\"\\]*)*\")"


def _engine_literal(home: Path, pattern: str, default: str | None = None) -> str:
    m = re.search(pattern, _planner_source(home), re.S)
    if not m:
        if default is not None:
            return default
        raise EngineMissing(f"引擎源码里找不到 {pattern!r}：版本与编排面不匹配")
    return ast.literal_eval(m.group(1))


def _card_rejection(home: Path, card: str) -> str:
    if not card:
        return "空卡"
    head = _engine_literal(home, r"re\.search\(" + _LITERAL + r" \+ sec", default=r"^#+ ?")
    tail = _engine_literal(home, r"sec\.lstrip\(['\"]# ['\"]\) \+ " + _LITERAL, default=r"[ \t]*$")
    allow = re.compile(
        _engine_literal(home, r"m2 = re\.search\(" + _LITERAL, default=r"^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)"),
        re.S | re.M,
    )
    forbidden = re.compile(
        _engine_literal(
            home,
            r"re\.(?:search|findall)\(" + _LITERAL + r",\s*allow_section",
            default=r"run_tests\.py|tests/|control/|report/|chmod|git config",
        )
    )
    why = [f"缺一节 {sec}" for sec in SECTIONS if not re.search(head + sec + tail, card, re.M)]
    m2 = allow.search(card)
    if not m2 or not m2.group(1).strip():
        why.append("允许改动为空")
    elif forbidden.search(m2.group(1)):
        why.append("允许改动 碰门禁/编排状态")
    return "; ".join(why)


EVIDENCE_LINE_RE = re.compile(r"^-?\s*`?report/evidence/[\w.-]+\.md`?\s*$")
_BACKLOG_FORBIDDEN = re.compile(r"tests[/.]|run_tests\.py|^\s*[-*]?\s*(control|report)/", re.M)


def _backlog_card_rejection(card: str) -> str:
    why = [f"缺一节 {sec}" for sec in SECTIONS if not re.search(_HEADING % re.escape(sec), card, re.M)]
    m = _ALLOW.search(card)
    sec = (m.group(1) if m else "").strip()
    if not sec:
        why.append("允许改动为空")
    else:
        rest = "\n".join(line for line in sec.splitlines() if not EVIDENCE_LINE_RE.match(line.strip()))
        if _BACKLOG_FORBIDDEN.search(rest):
            why.append("允许改动 碰门禁/编排状态")
    return "; ".join(why)


def _activity(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    except OSError:
        return ""


def _token(state: Path, name: str) -> dict | None:
    p = state / name
    if not p.exists():
        return None
    return {"path": name, "ts": _activity(p), "text": "\n".join(_tail(p, 3))[:300]}


def _read_json_file(path: Path) -> dict | None:
    try:
        if not path.is_file():
            return None
        obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _read_int_file(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8", errors="replace").strip() or 0)
    except (OSError, ValueError):
        return 0


def _action_pending(layout: _Layout) -> dict | None:
    obj = _read_json_file(layout.action)
    if not obj:
        return None
    return {
        "phase": str(obj.get("phase") or ""),
        "action": str(obj.get("action") or ""),
        "ts": str(obj.get("ts") or _activity(layout.action)),
    }


RECOVER_ACTIONS = ("retry", "retry_with_hint", "rediagnose", "mark_done")

_TRANSIENT_HINTS = (
    "timeout", "timed out", "502", "503", "504", "429",
    "rate limit", "connection", "econn", "temporarily", "lock",
)


def _recommend_card_action(
    *,
    diagnosis_state: str,
    verdict: str | None,
    errors: list[str],
    root_cause: str,
    existing_hint: str,
    log_tail: list[str],
    autoresolve_count: int,
) -> dict:
    err_blob = (" ".join(errors) + "\n" + root_cause).lower()
    log_blob = "\n".join(log_tail)
    is_transient = any(k in err_blob for k in _TRANSIENT_HINTS) and not any(
        b in err_blob for b in ("零改动", "越权", "禁改", "门禁", "证据缺失")
    )

    if diagnosis_state == "action_pending":
        return {
            "action": "wait",
            "title": "建议：先不用点，等系统自动跑一轮",
            "reason": "系统已经生成了恢复动作，等待下一轮 runner 自动执行即可；如果想立刻跑，可以点上方的「立即触发一轮」。",
            "suggested_hint": "",
        }
    if diagnosis_state == "waiting_llm":
        if is_transient:
            return {
                "action": "retry",
                "title": "建议点：「🔄 重置并重试」",
                "reason": "报错看起来像网络或上游服务临时超时抖动，直接重置后重试通常就能过，不必干等 10 分钟诊断。",
                "suggested_hint": "",
            }
        return {
            "action": "rediagnose",
            "title": "建议：稍等自动诊断（想立刻出结果点「🩺 重新诊断」）",
            "reason": "后台 omp-dispatch 会自动分析根因并给出修复方案；如果等不及或担心卡住，可以直接点「🩺 重新诊断」。",
            "suggested_hint": "",
        }
    if diagnosis_state == "diagnosed":
        return {
            "action": "retry",
            "title": "建议：等下轮自动跑（长时间没动点「🔄 重置并重试」）",
            "reason": f"LLM 已给出裁决（{verdict or '完成'}），正在等待下轮 runner 执行；若长时间没有恢复，可点「🔄 重置并重试」重新触发。",
            "suggested_hint": existing_hint[:500] if existing_hint else "",
        }

    # stopped_by_llm（LLM 裁决 STOP 或自动修复达 3/3 上限熔断）
    if "RESULT: PASS" in log_blob and ("证据缺失" in err_blob or "evidence_ok" in err_blob) and "零改动" not in err_blob:
        return {
            "action": "mark_done",
            "title": "建议点：「✅ 人工标为完成」",
            "reason": "日志显示单测已经通过（RESULT: PASS），只是静态证据检查未命中或自动修卡已达上限；确认功能已完成即可直接标为完成放行。",
            "suggested_hint": "",
        }
    if "零改动" in err_blob or "未产生任何工作区变化" in err_blob or ".gitignore" in err_blob:
        return {
            "action": "retry_with_hint",
            "title": "建议点：「✍️ 带提示重跑」（已帮你预填提示）",
            "reason": "OMP 自报做完了但 git 没检测到工作区变化（常见原因是文件写进了被 .gitignore 忽略的 report/ 目录）。带上预填提示让它 git add -f 后就能提交。",
            "suggested_hint": existing_hint[:600] or "若产物位于被 .gitignore 忽略的目录（如 report/），请执行 git add -f <文件路径> 让 git 可见，并确认 git status --porcelain 非空。",
        }
    if is_transient:
        return {
            "action": "retry",
            "title": "建议点：「🔄 重置并重试」",
            "reason": "失败特征属于外部服务超时或网络抖动，清零失败计数后重试一轮通常即可通过。",
            "suggested_hint": "",
        }
    if existing_hint:
        return {
            "action": "retry_with_hint",
            "title": "建议点：「✍️ 带提示重跑」（已带入诊断建议）",
            "reason": (
                f"自动修复已达到上限（{autoresolve_count}/3），但上一轮诊断已经给出了具体修正方向；确认或微调下方提示后重跑一轮最稳。"
                if autoresolve_count >= 3
                else "诊断里已有明确的修正提示，确认或补充后带提示重跑一轮最稳。"
            ),
            "suggested_hint": existing_hint[:600],
        }
    if any(k in root_cause for k in ("输出不合法", "护栏", "未能写入", "未触发")):
        return {
            "action": "rediagnose",
            "title": "建议点：「🩺 重新诊断」",
            "reason": "上一次 LLM 诊断输出格式异常或被护栏拦截，清零诊断标记后让模型重新分析一遍。",
            "suggested_hint": "",
        }
    return {
        "action": "retry_with_hint",
        "title": "建议点：「✍️ 带提示重跑」（告诉它该怎么改，或确认后点「✅ 人工标为完成」）",
        "reason": "根据上方报错，用一句人话告诉 OMP 下一轮只改哪几个文件、避开什么限制；如果你已经核实代码和测试都已完成，也可以直接标为完成。",
        "suggested_hint": root_cause[:300] if root_cause else "",
    }


def _active_phase_from_logs(layout: _Layout, phase_ids: list[str]) -> str:
    """When a cycle lock is held, infer which phase is currently executing."""
    logs_dir = layout.report / "logs"
    cur_file = layout.state / ".runner-current"
    start_ts = 0.0
    if cur_file.is_file():
        try:
            start_ts = cur_file.stat().st_mtime - 2.0
        except OSError:
            pass
    best_pid = ""
    best_mtime = 0.0
    if logs_dir.is_dir():
        for pid in phase_ids:
            if (layout.state / f"{pid}.done").exists() or (layout.state / f"{pid}.failed").exists():
                continue
            lf = logs_dir / f"{pid}.log"
            if lf.is_file():
                try:
                    mt = lf.stat().st_mtime
                except OSError:
                    continue
                if mt >= start_ts and mt > best_mtime:
                    best_mtime = mt
                    best_pid = pid
    if best_pid:
        return best_pid
    for pid in phase_ids:
        if not (layout.state / f"{pid}.done").exists() and not (layout.state / f"{pid}.failed").exists():
            return pid
    return ""


def _cards(layout: _Layout) -> list[dict]:
    out = []
    phase_files = sorted(layout.phases.glob("*.md")) if layout.phases.is_dir() else []
    phase_entries: list[tuple[str, str, str]] = [(f.stem, "phases", "") for f in phase_files]
    seen_ids = {pid for pid, _, _ in phase_entries}

    if layout.backlog_file.is_file():
        try:
            bl_items = json.loads(layout.backlog_file.read_text(encoding="utf-8")).get("items") or []
            for it in bl_items:
                if not isinstance(it, dict):
                    continue
                pid = str(it.get("phase") or "").strip()
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                phase_entries.append((pid, "backlog", str(it.get("title") or "").strip()))
        except (OSError, ValueError):
            pass

    if not phase_entries:
        return out

    cycle_active = _cycle_running(layout)
    running_pid = _active_phase_from_logs(layout, [pid for pid, src, _ in phase_entries if src == "phases"]) if cycle_active else ""
    pending_action = _action_pending(layout)
    for pid, source, bl_title in phase_entries:
        done = layout.state / f"{pid}.done"
        failed = layout.state / f"{pid}.failed"
        fails = layout.state / f"{pid}.failed.count"
        n = _read_int_file(fails)
        if done.exists():
            status = "done"
        elif failed.exists():
            status = "failed"
        elif cycle_active and pid == running_pid:
            status = "running"
        else:
            status = "queued"
        row: dict = {"phase": pid, "status": status, "fails": n, "source": source}
        if bl_title:
            row["title"] = bl_title

        failed_json = _read_json_file(layout.state / f"{pid}.failed.json") if (status == "failed" or n > 0) else None
        diag_json = _read_json_file(layout.state / f"{pid}.diagnosed")
        verdict_json = diag_json or _read_json_file(layout.state / f"{pid}.last-verdict.json")

        if status == "failed":
            errors = [str(e).strip() for e in (failed_json or {}).get("errors") or [] if str(e).strip()]
            raw_tail = [str(x).rstrip() for x in (failed_json or {}).get("log_tail") or [] if str(x).strip()]
            filtered_tail = [
                ln for ln in raw_tail
                if not ln.startswith("Failed to load extension ")
            ] or raw_tail
            row["errors"] = errors[:8]
            row["failed_ts"] = str((failed_json or {}).get("ts") or _activity(failed))
            row["log_tail"] = filtered_tail[-6:]
            auto_cnt = _read_int_file(layout.state / f"{pid}.autoresolve.count")
            row["autoresolve_count"] = auto_cnt

            verdict = str((verdict_json or {}).get("verdict") or "").strip() or None
            root_cause = str((verdict_json or {}).get("root_cause") or "").strip()
            diag_model = str((verdict_json or {}).get("_model") or "").strip()

            if diag_json:
                row["verdict"] = verdict
                row["root_cause"] = root_cause
                row["diagnosis_model"] = diag_model
                if verdict == "STOP":
                    row["diagnosis_state"] = "stopped_by_llm"
                    row["diagnosis_summary"] = root_cause or "LLM 诊断已达上限/停止，需人工介入"
                else:
                    row["diagnosis_state"] = "diagnosed"
                    row["diagnosis_summary"] = f"LLM 已诊断（{verdict or '完成'}）：{root_cause}" if root_cause else f"LLM 已诊断（{verdict or '完成'}），等待下一轮处理"
            elif pending_action and pending_action.get("phase") == pid:
                row["diagnosis_state"] = "action_pending"
                row["diagnosis_summary"] = f"已生成恢复动作（{pending_action.get('action') or 'retry'}），等待 runner 执行"
            else:
                row["diagnosis_state"] = "waiting_llm"
                row["diagnosis_summary"] = "等待 LLM 诊断中（omp-dispatch 定时器每 10 分钟自动分析）"
                if verdict_json and root_cause:
                    row["verdict"] = verdict
                    row["root_cause"] = root_cause
                    row["diagnosis_model"] = diag_model
            row["recommendation"] = _recommend_card_action(
                diagnosis_state=row["diagnosis_state"],
                verdict=verdict,
                errors=errors,
                root_cause=root_cause,
                existing_hint=str((verdict_json or {}).get("hint") or "").strip(),
                log_tail=raw_tail,
                autoresolve_count=auto_cnt,
            )
        elif verdict_json and n > 0:
            row["verdict"] = str(verdict_json.get("verdict") or "").strip() or None
            row["root_cause"] = str(verdict_json.get("root_cause") or "").strip()
        out.append(row)
    return out


def _draft_row(f: Path) -> dict:
    m = DRAFT_RE.match(f.name)
    return {"draft": f.name, "phase": m.group(1) if m else "",
            "ts": _activity(f), "rejected": "REJECTED" in f.name, "approvable": bool(m)}


def _drafts(layout: _Layout) -> list[dict]:
    if not layout.pending.is_dir():
        return []
    return [
        _draft_row(f)
        for f in sorted(layout.pending.glob("*.md"), reverse=True)
        if not f.name.startswith("growth-")
    ]


def _lock_candidates(layout: _Layout) -> list[Path]:
    cands: list[Path] = []
    try:
        resolved = str(layout.repo.resolve())
    except OSError:
        resolved = str(layout.repo)
    digest = hashlib.md5(resolved.encode("utf-8")).hexdigest()
    cands.append(Path(f"/tmp/omp-orchestrator-{digest}.lock"))
    explicit = layout.env.get("LOCK_FILE")
    if explicit:
        cands.append(Path(explicit))
    return cands


def _cycle_running(layout: _Layout) -> bool:
    for lock in _lock_candidates(layout):
        if not lock.exists():
            continue
        try:
            with open(lock, "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            return True
    return False


def _runner(layout: _Layout) -> dict:
    logf = layout.report / "logs" / "runner.log"
    logs_dir = layout.report / "logs"
    candidates: list[Path] = []
    if logf.is_file():
        candidates.append(logf)
    if logs_dir.is_dir():
        for lf in logs_dir.glob("*.log"):
            if lf.name in ("gateway.log", "httpd.log"):
                continue
            candidates.append(lf)
    cur_f = layout.state / ".runner-current"
    if cur_f.is_file():
        candidates.append(cur_f)

    latest_mtime = None
    latest_ts = None
    for p in candidates:
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if latest_mtime is None or mt > latest_mtime:
            latest_mtime = mt
            latest_ts = _activity(p)

    t = _activity(logf) or latest_ts
    age = round(time.time() - latest_mtime) if latest_mtime is not None else None
    running = _cycle_running(layout)
    tail = _tail(logf, 5)
    ended_cleanly = any("--- cycle end:" in ln for ln in tail)
    if not ended_cleanly and cur_f.is_file():
        try:
            ended_cleanly = "cycle-end " in cur_f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    complete = (layout.state / ".complete").exists()
    if running:
        alive = True
        state = "running"
    elif complete or ended_cleanly:
        alive = True
        state = "idle"
    elif age is None:
        alive = None
        state = "unknown"
    else:
        alive = age <= HEARTBEAT_SECONDS * 2
        state = "idle" if alive else "offline"

    return {"log": "report/logs/runner.log", "last": t, "age_seconds": age,
            "alive": alive, "state": state, "tail": tail}


def _audit(layout: _Layout, ctx: Ctx, verb: str, **kw) -> None:
    row = {"ts": _now(), "actor": ctx.user_id, "admin": bool(ctx.is_admin), "verb": verb, **kw}
    try:
        layout.state.mkdir(parents=True, exist_ok=True)
        with open(layout.audit_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("编排审计写入失败")


def _studio_audit(ctx: Ctx, verb: str, **kw) -> None:
    row = {"ts": _now(), "actor": ctx.user_id, "admin": bool(ctx.is_admin), "verb": verb, **kw}
    try:
        p = ROOT / "data" / "studio-audit.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        log.debug("studio 审计写入失败", exc_info=True)


def _parse_json_tail(text: str) -> dict | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    idx = text.rfind("{")
    while idx != -1:
        try:
            obj = json.loads(text[idx:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        idx = text.rfind("{", 0, idx)
    return None


class Orchestra:
    """独立多项目编排服务。"""

    def projects(self, ctx: Ctx, *, include_hidden: bool = False) -> dict:
        try:
            home = engine_home()
        except OrchestraError as e:
            return {"ok": False, "error": str(e), "error_code": e.error_code, "default": "", "projects": []}
        hidden = _load_hidden()
        sd_snapshot = _collect_systemd_snapshot()
        rows = []
        for cfg in project_configs(home):
            env = _load_env(cfg)
            pid = env.get("PROJECT_ID") or cfg.stem
            if not include_hidden and pid in hidden:
                continue
            try:
                layout = _Layout(pid)
            except OrchestraError:
                continue
            cards = _cards(layout)
            drafts = _drafts(layout)
            counts = {
                "total": len(cards),
                "done": sum(c["status"] == "done" for c in cards),
                "running": sum(c["status"] == "running" for c in cards),
                "failed": sum(c["status"] == "failed" for c in cards),
                "queued": sum(c["status"] == "queued" for c in cards),
                "drafts_pending": sum(not d["rejected"] for d in drafts),
            }
            if layout.backlog_file.is_file():
                try:
                    bl_items = json.loads(layout.backlog_file.read_text(encoding="utf-8")).get("items") or []
                    if bl_items:
                        bl_done = sum(1 for it in bl_items if (layout.state / f"{it.get('phase')}.done").exists())
                        bl_fail = sum(1 for it in bl_items if (layout.state / f"{it.get('phase')}.failed").exists())
                        counts["backlog_total"] = len(bl_items)
                        counts["backlog_done"] = bl_done
                        counts["backlog_failed"] = bl_fail
                except (OSError, ValueError):
                    pass
            runner = _runner(layout)
            running = _cycle_running(layout)
            failed_card = next((c for c in cards if c["status"] == "failed"), None)
            failure_summary = (
                {
                    "phase": failed_card["phase"],
                    "errors": failed_card.get("errors") or [],
                    "diagnosis_state": failed_card.get("diagnosis_state"),
                    "diagnosis_summary": failed_card.get("diagnosis_summary") or "",
                }
                if failed_card
                else None
            )
            rows.append({
                "project": pid,
                "config": cfg.name,
                "repo": str(layout.repo),
                "spec": env.get("SPEC_FILE", ""),
                "stopped": (layout.state / ".stop").exists(),
                "halted": (layout.state / ".stalled").exists(),
                "complete": (layout.state / ".complete").exists(),
                "cycle": {"running": running},
                "cycle_running": running,
                "counts": counts,
                "runner_alive": runner.get("alive"),
                "runner_last": runner.get("last"),
                "failure_summary": failure_summary,
                "systemd": _project_systemd_summary(pid, sd_snapshot),
            })
        return {
            "ok": True,
            "default": default_project_id(home),
            "hidden_count": len(hidden),
            "workspace_root": str(_allowed_root()),
            "projects": rows,
        }

    def status(self, ctx: Ctx, *, project: str | None = None) -> dict:
        try:
            return self._status(ctx, project=project)
        except OrchestraError as e:
            return {"ok": False, "error": str(e), "error_code": e.error_code}

    def directive(self, ctx: Ctx, text: str, *, project: str | None = None) -> dict:
        return self._directive(ctx, text, project=project)

    def _status(self, ctx: Ctx, *, project: str | None = None) -> dict:
        layout = _Layout(project)
        cards = _cards(layout)
        drafts = _drafts(layout)
        counts = {"total": len(cards), "done": sum(c["status"] == "done" for c in cards),
                  "running": sum(c["status"] == "running" for c in cards),
                  "failed": sum(c["status"] == "failed" for c in cards),
                  "queued": sum(c["status"] == "queued" for c in cards),
                  "drafts_pending": sum(not d["rejected"] for d in drafts)}
        stop = _token(layout.state, ".stop")
        stalled = _token(layout.state, ".stalled")
        dispatch_log = layout.report / "logs" / "dispatch.log"
        dispatch_info = (
            {"last": _activity(dispatch_log), "tail": _tail(dispatch_log, 3)}
            if dispatch_log.is_file()
            else None
        )
        return {"project": layout.project_id, "repo": str(layout.repo),
                "spec": layout.env.get("SPEC_FILE", ""), "engine": str(layout.home),
                "stopped": stop is not None, "stop": stop,
                "stalled": stalled, "halted": stalled is not None,
                "complete": (layout.state / ".complete").exists(),
                "cycle": {"running": _cycle_running(layout)},
                "gate_red": (
                    {
                        "text": (layout.state / ".gate-red").read_text(encoding="utf-8", errors="replace").strip(),
                        "log_tail": _tail(layout.report / "logs" / "gate-baseline.log", 8),
                    }
                    if (layout.state / ".gate-red").exists()
                    else None
                ),
                "counts": counts, "cards": cards, "drafts": drafts,
                "runner": _runner(layout),
                "action_pending": _action_pending(layout),
                "dispatch": dispatch_info,
                "systemd": _project_systemd_summary(layout.project_id),
                "worktree": _git_worktree_summary(layout.repo),
                "ts": _now()}

    def git_commit(self, ctx: Ctx, *, project: str | None = None, message: str = "") -> dict:
        layout = _Layout(project)
        if not (layout.repo / ".git").exists():
            raise OrchestraError("bad_input", f"项目目录 {layout.repo} 不是 Git 仓库", 400)
        if _cycle_running(layout):
            raise OrchestraError("conflict", "当前有编排周期正在运行中，请等本轮结束后再提交工作区改动", 409)

        msg = str(message or "").strip() or "chore: save workspace changes via OMP Studio"
        msg = " ".join(msg.splitlines()).strip()[:200] or "chore: save workspace changes via OMP Studio"

        lock = _enqueue_lock(layout)
        fh = open(lock, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            _ensure_git_safe_directory(layout.repo)
            _ensure_gitignore(layout.repo)
            dirty = _git_dirty(layout.repo)
            if not dirty:
                return {
                    "ok": True,
                    "committed": False,
                    "project": layout.project_id,
                    "sha": "",
                    "files_count": 0,
                    "worktree": _git_worktree_summary(layout.repo),
                    "detail": "工作区已是干净状态，无需提交",
                }
            if not (_git(layout.repo, "config", "user.name").stdout or "").strip():
                _git(layout.repo, "config", "user.name", "OMP Studio")
            if not (_git(layout.repo, "config", "user.email").stdout or "").strip():
                _git(layout.repo, "config", "user.email", "omp-studio@local")

            add = _git(layout.repo, "add", "-A")
            if add.returncode != 0:
                raise OrchestraError("git_error", f"git add 失败：{(add.stderr or add.stdout).strip()[:400]}", 502)
            cm = _git(layout.repo, "commit", "-m", msg)
            if cm.returncode != 0:
                raise OrchestraError("git_error", f"git commit 失败：{(cm.stderr or cm.stdout).strip()[:400]}", 502)
            sha = (_git(layout.repo, "rev-parse", "--short", "HEAD").stdout or "").strip()
        finally:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            finally:
                fh.close()

        _audit(
            layout,
            ctx,
            "git-commit",
            project=layout.project_id,
            sha=sha,
            files_count=len(dirty),
            message=msg,
            reason=str(ctx.trace_id or ""),
        )
        return {
            "ok": True,
            "committed": True,
            "project": layout.project_id,
            "sha": sha,
            "files_count": len(dirty),
            "worktree": _git_worktree_summary(layout.repo),
            "detail": f"已提交 {len(dirty)} 项工作区改动（{sha}），工作区已干净",
        }

    def draft(self, ctx: Ctx, name: str, *, project: str | None = None) -> dict:
        layout = _Layout(project)
        name = Path(str(name or "")).name
        # 正常草案要过 DRAFT_RE；被拒留档（*-REJECTED-*.md）是只读预览对象，
        # 放行但保留「pending 目录下真实文件」约束（Path.name 已剥掉任何目录成分）。
        if not (DRAFT_RE.match(name) or ("REJECTED" in name and name.endswith(".md"))):
            raise OrchestraError("bad_input", "draft 必须是 control/inbox/pending/ 下的文件名", 400)
        src = layout.pending / name
        if not src.is_file():
            raise OrchestraError("not_found", f"没有这份草案：{name}", 404)
        return {"ok": True, "project": layout.project_id, "draft": _draft_row(src),
                "content": src.read_text(encoding="utf-8")}

    def backlog(self, ctx: Ctx, *, project: str | None = None) -> dict:
        proj = (project or "").strip()
        layout = _Layout(proj or None)
        path, state, phases = layout.backlog_file, layout.state, layout.phases
        try:
            items = json.loads(path.read_text(encoding="utf-8")).get("items") or []
        except (OSError, ValueError) as e:
            return {"ok": False, "error": f"backlog 读取失败：{type(e).__name__}",
                    "error_code": "not_found", "total": 0, "items": []}
        rows = []
        for it in items:
            pid = str(it.get("phase") or "")
            status = "done" if pid and (state / f"{pid}.done").exists() else (
                "failed" if pid and (state / f"{pid}.failed").exists() else "queued")
            rows.append({"phase": pid, "status": status, "queued": (phases / f"{pid}.md").exists()})
        return {"ok": True, "project": layout.project_id, "total": len(rows),
                "done": sum(r["status"] == "done" for r in rows),
                "failed": sum(r["status"] == "failed" for r in rows), "items": rows}

    def audit(self, ctx: Ctx, *, limit: int = 20, project: str | None = None) -> dict:
        layout = _Layout(project)
        n = max(1, min(int(limit or 20), 200))
        rows = []
        for line in _tail(layout.audit_log, n):
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        rows.reverse()
        return {"ok": True, "project": layout.project_id, "events": rows}

    def _next_phase_num(self, layout: "_Layout") -> int:
        phases: set[str] = set()
        if layout.phases.is_dir():
            phases |= {p.stem for p in layout.phases.glob("*.md")}
        if layout.backlog_file.is_file():
            try:
                bl = json.loads(layout.backlog_file.read_text(encoding="utf-8")).get("items") or []
                phases |= {str(it.get("phase") or "") for it in bl if isinstance(it, dict)}
            except (OSError, ValueError):
                pass
        if layout.pending.is_dir():
            for p in layout.pending.glob("*.md"):
                m = DRAFT_RE.match(p.name)
                if m:
                    phases.add(m.group(1))
        n = 0
        for existing in phases:
            m = PHASE_NUM_RE.match(existing)
            if m:
                n = max(n, int(m.group(1)))
        return min(n + 1, 99)

    def _direct_phase_card(self, layout: "_Layout", text: str) -> tuple[str, str] | None:
        """If the user directly pasted a complete valid 5-section phase card, accept it without LLM roundtrip."""
        if not all(re.search(_HEADING % sec, text, re.M) for sec in SECTIONS):
            return None
        if _card_rejection(layout.home, text) or _backlog_card_rejection(text):
            return None
        # Try extracting explicit phase id from evidence path or first heading
        phase = ""
        ev_m = re.search(r"report/evidence/([0-9]{2}[a-z]?-[A-Za-z0-9][A-Za-z0-9._-]*)\.md", text)
        if ev_m and CARD_RE.match(ev_m.group(1)):
            phase = ev_m.group(1)
        if not phase:
            first_line = text.splitlines()[0].strip().lstrip("#").strip()
            m_head = re.search(r"\b([0-9]{2}[a-z]?-[a-z0-9][a-z0-9-]{1,40})\b", first_line)
            if m_head and CARD_RE.match(m_head.group(1)):
                phase = m_head.group(1)
        if not phase:
            next_num = self._next_phase_num(layout)
            phase = f"{next_num:02d}-custom-task"
        return phase, text.rstrip("\n") + "\n"

    def _directive(self, ctx: Ctx, text: str, *, project: str | None = None) -> dict:
        text = (text or "").strip()
        if not text:
            raise OrchestraError("bad_input", "directive 不能为空", 400)
        layout = _Layout(project)

        direct = self._direct_phase_card(layout, text)
        if direct is not None:
            phase, card = direct
            layout.pending.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", phase)[:40] or "unnamed"
            dst = layout.pending / f"{stamp}-{safe}.md"
            note = re.sub(r"-{2,}", "-", text.splitlines()[0][:120])
            dst.write_text(f"<!-- orchestra directive（直接任务卡）：{note} -->\n\n" + card, encoding="utf-8")
            _audit(layout, ctx, "directive", phase=phase, draft=dst.name, chars=len(card), project=layout.project_id)
            return {"ok": True, "approved": False, "project": layout.project_id,
                    "phase": phase, "draft": dst.name, "card": dst.name, "path": str(dst),
                    "confidence": 1.0,
                    "detail": "任务卡校验通过，已直接落入待批准草案（inbox/pending）"}

        planner = layout.env.get("MAXKB_PLAN_CMD", "").strip()
        if not planner:
            raise OrchestraError("engine_missing", "引擎 config 没有 MAXKB_PLAN_CMD", 503)

        next_num = self._next_phase_num(layout)
        with tempfile.TemporaryDirectory(prefix="omp-studio-") as tmp:
            base = Path(tmp)
            for name in ("control/inbox/pending", "control/actions",
                         "report/state", "report/logs", "report/evidence"):
                (base / name).mkdir(parents=True, exist_ok=True)
            spec = base / "directive.md"
            spec.write_text(text + "\n", encoding="utf-8")
            cfg = base / "project.env"
            env = dict(layout.env)
            env.update({"REPO_DIR": str(layout.repo), "SPEC_FILE": str(spec),
                        "CONTROL_DIR": str(base / "control"), "REPORT_DIR": str(base / "report"),
                        "PLAN_CONF_MIN": "0", "PLAN_CMD": "", "HINDSIGHT_API": "",
                        "LOCK_FILE": str(base / "lock"),
                        "OMP_DIRECTIVE_MODE": "1",
                        "OMP_NEXT_PHASE_NUM": f"{next_num:02d}",
                        "PLAN_MAX_FAILS": layout.env.get("PLAN_MAX_FAILS", "3")})
            env["CARDS_FROM_BACKLOG"] = "0"
            cfg.write_text("".join(f"{k}={json.dumps(v, ensure_ascii=False)}\n" for k, v in env.items()),
                           encoding="utf-8")
            # 上一轮被静态校验拒绝的卡（规划器回灌账本，口径与 omp_plan_next.py 一致）：
            # 复制进临时树，planner 把它附进提示词，避免同一坑连踩两次。
            plan_rejected = layout.state / "plan-rejected.json"
            if plan_rejected.is_file():
                try:
                    (base / "report" / "state").mkdir(parents=True, exist_ok=True)
                    (base / "report" / "state" / "plan-rejected.json").write_bytes(plan_rejected.read_bytes())
                except OSError:
                    pass
            cmd = [*_shell_words(planner), str(cfg)]
            timeout = min(int(layout.env.get("PLAN_TIMEOUT") or DIRECTIVE_TIMEOUT), DIRECTIVE_TIMEOUT)
            try:
                proc = subprocess.run(cmd, cwd=str(layout.repo), capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise OrchestraError("plan_timeout", f"OMP-Plan 在 {timeout}s 内没有出草案", 504)
            except OSError as e:
                raise OrchestraError("engine_missing", f"无法执行 planner：{e}", 503)
            out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            last = base / "report" / "state" / ".plan-last.json"
            try:
                plan = json.loads(last.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise OrchestraError("plan_failed", (out or "planner 无输出")[-800:])

            phase = str(plan.get("_phase") or plan.get("next_phase") or "").strip()
            card = str(plan.get("card_md") or "")
            why = str(plan.get("_reason") or "")
            if not why and plan.get("_raw"):
                why = _card_rejection(layout.home, card)
            if not why and not CARD_RE.match(phase):
                why = f"卡号不合法 {phase!r}"

            if why:
                pdir = base / "control" / "inbox" / "pending"
                rej = sorted(pdir.glob("*-REJECTED-*.md"))
                name = rej[-1].name if rej else ""
                # 被拒卡正文留在真实 pending（草稿页可预览、可对照改写），但不可批准：
                # DRAFT_RE 匹配不到 *-REJECTED-*，approve/enqueue 都会按「没有这份草案」拒绝。
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                safe = re.sub(r"[^A-Za-z0-9_.-]", "_", phase)[:40] or "unnamed"
                dst = layout.pending / f"{stamp}-REJECTED-{safe}.md"
                layout.pending.mkdir(parents=True, exist_ok=True)
                rej_note = re.sub(r"-{2,}", "-", text[:120])
                dst.write_text(
                    f"<!-- orchestra directive 被拒草案（{why}）：{rej_note} -->\n\n"
                    + (card.rstrip("\n") or json.dumps(plan, ensure_ascii=False, indent=1)) + "\n",
                    encoding="utf-8")
                _audit(layout, ctx, "directive-rejected", phase=phase, reason=why, draft=dst.name,
                       forbidden=plan.get("_forbidden_hits") or [], project=layout.project_id)
                # 回灌账本写进真实仓库（口径与 omp_plan_next.py 一致）：下一轮 directive 的
                # planner 提示词会附上最近三条被拒卡，避免同一坑连踩两次。
                rej_ledger = layout.state / "plan-rejected.json"
                try:
                    rj_list = json.loads(rej_ledger.read_text(encoding="utf-8")) if rej_ledger.is_file() else []
                    if not isinstance(rj_list, list):
                        rj_list = []
                    rj_list.append({"ts": _now(), "project": layout.project_id, "phase": phase,
                                    "why": why, "forbidden": plan.get("_forbidden_hits") or [],
                                    "card": card[:4000]})
                    _atomic_write(rej_ledger, json.dumps(rj_list[-10:], ensure_ascii=False, indent=1) + "\n")
                except OSError:
                    log.warning("被拒卡回灌账本写入失败 project=%s", layout.project_id, exc_info=True)
                return {"ok": False, "error": f"草案被拒：{why}", "error_code": "card_rejected",
                        "phase": phase, "card": dst.name, "approved": False,
                        "forbidden_hits": plan.get("_forbidden_hits") or [],
                        "rejected_card": dst.read_text(encoding="utf-8"),
                        "detail": f"被拒草案已留 {dst.name}（仅留档，不可批准/入队），改写需求措辞或稍后重试"}

            layout.pending.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", phase)[:40] or "unnamed"
            dst = layout.pending / f"{stamp}-{safe}.md"
            note = re.sub(r"-{2,}", "-", text[:120])
            dst.write_text(f"<!-- orchestra directive（OMP-Plan 分解）：{note} -->\n\n" + card.rstrip("\n") + "\n",
                           encoding="utf-8")
            _audit(layout, ctx, "directive", phase=phase, draft=dst.name, chars=len(card), project=layout.project_id)
            return {"ok": True, "approved": False, "project": layout.project_id,
                    "phase": phase, "draft": dst.name, "card": dst.name, "path": str(dst),
                    "confidence": plan.get("confidence"),
                    "detail": "草案已落 inbox/pending，等人批准（approve）后才进 phases"}

    def approve(self, ctx: Ctx, draft: str, *, project: str | None = None) -> dict:
        layout = _Layout(project)
        draft = Path(str(draft or "")).name
        if "REJECTED" in draft:
            # 被拒留档草案（*-REJECTED-*.md）只留档对照，永远不可批准。放在 DRAFT_RE 之前，
            # 即使未来放宽 DRAFT_RE 也拦得住。
            raise OrchestraError(
                "bad_input", "这是被拒留档草案，不可批准：改写需求重新生成，或手动改写卡体后去掉 REJECTED 标记", 400)
        if not DRAFT_RE.match(draft):
            raise OrchestraError("bad_input", "draft 必须是 control/inbox/pending/ 下的文件名", 400)
        src = layout.pending / draft
        if not src.is_file():
            raise OrchestraError("not_found", f"没有这份草案：{draft}", 404)
        if layout.action.exists():
            raise OrchestraError("conflict", "已有未消费的 control/action.json：等 runner 消费后再批准", 409)
        raw = src.read_text(encoding="utf-8")
        card = re.sub(r"\A<!--.*?-->\s*", "", raw, flags=re.S)
        phase = DRAFT_RE.match(draft).group(1)
        why = _card_rejection(layout.home, card)
        if why:
            raise OrchestraError("card_rejected", f"草案过不了引擎校验：{why}", 400)
        payload = {"action": "retry", "phase": phase, "card_md": card, "ts": _now(),
                   "approval": "unsigned (OMP Studio approve does not hold the human key; "
                               "run engine/omp_sign.py approve to sign)"}
        tmp = layout.action.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, layout.action)
        _audit(layout, ctx, "approve", phase=phase, draft=draft, action="retry", signed=False,
               project=layout.project_id, reason=str(ctx.trace_id or "") + " | unsigned")
        return {"ok": True, "project": layout.project_id, "phase": phase, "draft": draft,
                "action": {"action": "retry", "phase": phase, "card_md": f"<{len(card)} chars>"},
                "signed": False,
                "detail": "草案已投引擎邮箱（未签名，正式批准需在引擎主机执行 engine/omp_sign.py approve）"}

    def control(self, ctx: Ctx, kind: str, *, project: str | None = None) -> dict:
        if kind not in CONTROLS:
            raise OrchestraError("bad_input", f"未知编排动作 {kind!r}（{sorted(CONTROLS)}）", 400)
        layout = _Layout(project)
        token, verb = CONTROLS[kind]
        layout.state.mkdir(parents=True, exist_ok=True)
        if token == "both":
            removed_tokens = []
            for tok in (".stop", ".stalled"):
                p = layout.state / tok
                if p.exists():
                    p.unlink()
                    removed_tokens.append(tok)
            out = {"ok": True, "project": layout.project_id, "kind": kind,
                   "token": ",".join(removed_tokens) or "none",
                   "removed": bool(removed_tokens), "stop": False, "stalled": False}
        elif verb == "create":
            path = layout.state / token
            created = not path.exists()
            if created:
                note = {"stop": "stop requested from OMP Studio", "halt": "halt requested from OMP Studio"}[kind]
                path.write_text(f"{note} {ctx.user_id} {_now()}\n", encoding="utf-8")
            out = {"ok": True, "project": layout.project_id, "kind": kind, "token": token,
                   "created": created, token.lstrip("."): True}
        else:
            path = layout.state / token
            removed = path.exists()
            if removed:
                path.unlink()
            out = {"ok": True, "project": layout.project_id, "kind": kind, "token": token,
                   "removed": removed, token.lstrip("."): False}
        _audit(layout, ctx, kind, token=out["token"], project=layout.project_id,
               reason=str(ctx.trace_id or ""), **{k: v for k, v in out.items() if k in ("created", "removed")})
        return out

    def register(
        self,
        ctx: Ctx,
        *,
        target_repo: str,
        project_id: str = "",
        description: str = "",
        evals_cmd: str = "",
    ) -> dict:
        repo_raw = str(target_repo or "").strip()
        if not repo_raw:
            raise OrchestraError("bad_input", "target_repo 不能为空", 400)
        repo = _resolve_under_root(repo_raw)
        if not repo.is_dir():
            raise OrchestraError("bad_input", f"target_repo 不存在或不是目录：{repo}", 400)
        if any(ch in str(repo) for ch in ('"', "\n", "\r")):
            raise OrchestraError("bad_input", f"target_repo 路径含不允许的字符：{repo}", 400)

        pid = str(project_id or "").strip().lower() or repo.name.lower()
        if not PROJECT_ID_RE.match(pid):
            raise OrchestraError("bad_input", f"project_id 不合法：{pid!r}（仅允许小写字母数字与连字符）", 400)

        home = engine_home()
        hidden = _load_hidden()
        for cfg in project_configs(home):
            env = _load_env(cfg)
            other = (env.get("REPO_DIR") or "").strip()
            if not other:
                continue
            try:
                same = Path(other).expanduser().resolve() == repo
            except OSError:
                same = False
            if same:
                existing_pid = env.get("PROJECT_ID") or cfg.stem
                if existing_pid in hidden:
                    if project_id and str(project_id).strip().lower() != existing_pid:
                        raise OrchestraError(
                            "conflict",
                            f"REPO_DIR {repo} 已被 {cfg.name} 占用（项目 ID 为 {existing_pid}）",
                            409,
                        )
                    hidden.pop(existing_pid, None)
                    _save_hidden(hidden)
                    desc = str(description or "").strip()
                    spec_path = repo / "docs" / "SPEC.md"
                    if desc and (not spec_path.is_file() or spec_path.stat().st_size == 0):
                        _atomic_write(spec_path, desc + "\n")
                    sd = _project_systemd_summary(existing_pid)
                    try:
                        _audit(_Layout(existing_pid), ctx, "restore-ui", project=existing_pid,
                               repo=str(repo), reason=str(ctx.trace_id or ""))
                    except Exception:
                        log.debug("restore-ui 审计跳过", exc_info=True)
                    _studio_audit(ctx, "restore-ui", project=existing_pid, repo=str(repo))
                    return {
                        "ok": True,
                        "restored": True,
                        "project": existing_pid,
                        "repo": str(repo),
                        "config": str(cfg),
                        "created": [],
                        "systemd": {
                            "installed": sd["timers_enabled"] > 0 or sd["timers_active"] > 0,
                            "mode": "existing",
                            "install_cmd": "",
                            "detail": "",
                        },
                        "systemd_install_cmd": "",
                        "detail": f"项目 {existing_pid} 已重新加入页面显示（沿用原有配置；如需后台定时执行请在项目卡片点「启用定时器」）",
                    }
                raise OrchestraError("conflict", f"REPO_DIR {repo} 已被 {cfg.name} 的 REPO_DIR 占用", 409)
        cfg_path = home / "configs" / f"{pid}.env"
        if cfg_path.exists():
            raise OrchestraError("conflict", f"项目 config 已存在：{cfg_path}", 409)

        evals = str(evals_cmd or "").strip() or f"cd {shlex.quote(str(repo))} && python3 run_tests.py"
        if "\n" in evals or "\r" in evals or "'" in evals:
            raise OrchestraError("bad_input", "evals_cmd 不支持换行或单引号", 400)
        omp_bin = _resolve_omp_bin().strip()
        if not omp_bin or '"' in omp_bin or "\n" in omp_bin:
            raise OrchestraError("bad_input", f"OMP_BIN 不合法：{omp_bin!r}", 400)
        desc = str(description or "").strip()

        content = "\n".join([
            f"# OMP Orchestrator - project config: {pid}",
            "# Auto-generated by OMP Studio /v1/orchestra/register",
            "",
            f'PROJECT_ID="{pid}"',
            f'REPO_DIR="{repo}"',
            'CONTROL_DIR="${REPO_DIR}/control"',
            'REPORT_DIR="${REPO_DIR}/report"',
            f'OMP_BIN="{omp_bin}"',
            "OMP_TIMEOUT=7200",
            "GATE_TIMEOUT=300",
            f"EVALS_CMD='{evals}'",
            'GATE_SUMMARY_LINE="RESULT: PASS"',
            f'PLAN_CMD="python3 {home}/engine/omp_backlog.py"',
            f'MAXKB_PLAN_CMD="python3 {home}/engine/omp_plan.py"',
            "CARDS_FROM_BACKLOG=1",
            "",
        ]) + "\n"
        try:
            _atomic_write(cfg_path, content)
        except OSError as e:
            raise OrchestraError("write_failed", f"写项目 config 失败：{e}", 500)

        created = [str(cfg_path)]
        git_initialized = False
        git_committed = False
        git_note = ""
        try:
            for sub in ("control/phases", "control/actions", "control/inbox/pending",
                        "report/state", "report/logs", "report/evidence"):
                d = repo / sub
                d.mkdir(parents=True, exist_ok=True)
                created.append(str(d))
            backlog = repo / BACKLOG_FILE
            if not backlog.is_file():
                _atomic_write(backlog, json.dumps({"items": []}, ensure_ascii=False, indent=2) + "\n")
                created.append(str(backlog))
            spec_path = repo / "docs" / "SPEC.md"
            if desc and (not spec_path.is_file() or spec_path.stat().st_size == 0):
                _atomic_write(spec_path, desc + "\n")
                created.append(str(spec_path))

            _ensure_git_safe_directory(repo)
            if not (repo / ".git").exists():
                init_p = _git(repo, "init")
                if init_p.returncode == 0:
                    git_initialized = True
                    _ensure_git_safe_directory(repo)
                else:
                    git_note = (init_p.stderr or init_p.stdout).strip()[:200]
            if (repo / ".git").exists():
                if not (_git(repo, "config", "user.name").stdout or "").strip():
                    _git(repo, "config", "user.name", "OMP Studio")
                if not (_git(repo, "config", "user.email").stdout or "").strip():
                    _git(repo, "config", "user.email", "omp-studio@local")
                if _ensure_gitignore(repo):
                    created.append(str(repo / ".gitignore"))
                head_p = _git(repo, "rev-parse", "--verify", "HEAD")
                if head_p.returncode != 0:
                    _git(repo, "add", "-A")
                    cm = _git(repo, "commit", "-m", f"chore(omp): init {pid} baseline")
                    if cm.returncode == 0:
                        git_committed = True
                    else:
                        git_note = (cm.stderr or cm.stdout).strip()[:200]
                else:
                    dirty_now = _git_dirty(repo)
                    git_note = "工作区干净" if not dirty_now else f"仓库已有提交且存在 {len(dirty_now)} 项未提交改动"

            units = _runner_units(pid, repo, cfg_path, home)
            user_sd = Path.home() / ".config" / "systemd" / "user"
            for name, body in units.items():
                dst = user_sd / name
                _atomic_write(dst, body)
                created.append(str(dst))
        except OSError as e:
            cfg_path.unlink(missing_ok=True)
            raise OrchestraError("write_failed", f"纳管目录/单元写入失败：{e}", 500)

        timer = f"omp-runner-{pid}.timer"
        install_cmd = f"systemctl --user daemon-reload && systemctl --user enable --now {timer}"
        systemd = {"installed": False, "mode": "unavailable", "install_cmd": install_cmd, "detail": ""}
        if _proc(["systemctl", "--user", "status"], timeout=15).returncode == 0:
            reload = _proc(["systemctl", "--user", "daemon-reload"], timeout=15)
            if reload.returncode == 0:
                enable = _proc(["systemctl", "--user", "enable", "--now", timer], timeout=30)
                if enable.returncode == 0:
                    systemd = {"installed": True, "mode": "user", "install_cmd": "", "detail": ""}
                else:
                    systemd["mode"] = "user-failed"
                    systemd["detail"] = (enable.stderr or enable.stdout).strip()[:400]
            else:
                systemd["mode"] = "daemon-reload-failed"
                systemd["detail"] = (reload.stderr or reload.stdout).strip()[:400]
        else:
            systemd["detail"] = "当前会话没有可用的 systemctl --user"

        try:
            _audit(_Layout(pid), ctx, "register", project=pid, repo=str(repo),
                   systemd=systemd["mode"], config=str(cfg_path),
                   git_initialized=git_initialized, git_committed=git_committed, reason=str(ctx.trace_id or ""))
        except Exception:
            log.debug("register 审计跳过", exc_info=True)

        parts = [f"项目 {pid} 已纳管"]
        if git_initialized:
            parts.append("已自动 git init")
        if git_committed:
            parts.append("已完成初始基线提交")
        elif git_note:
            parts.append(git_note)
        parts.append("runner 定时器已启用" if systemd["installed"] else f"请执行启用定时器：{install_cmd}")
        missing_gate = False
        try:
            _bl = json.loads((repo / BACKLOG_FILE).read_text(encoding="utf-8")).get("items") or []
        except Exception:
            _bl = []
        if not (repo / "run_tests.py").is_file() and len(_bl) == 0:
            missing_gate = True
            parts.append("注意：目录缺少 run_tests.py 且任务卡为空，若需从说明书自动建仓请使用「一键建仓」")

        return {"ok": True, "project": pid, "repo": str(repo), "config": str(cfg_path),
                "created": created, "git_initialized": git_initialized, "git_committed": git_committed,
                "missing_gate": missing_gate,
                "systemd": systemd, "systemd_install_cmd": systemd["install_cmd"], "detail": "；".join(parts)}

    def remove_project(self, ctx: Ctx, *, project: str) -> dict:
        proj = str(project or "").strip()
        if not proj:
            raise OrchestraError("bad_input", "project 不能为空", 400)
        layout = _Layout(proj)
        pid = layout.project_id
        running = _cycle_running(layout)
        sd = _project_systemd_summary(pid)
        if running or sd["timers_active"] > 0 or sd["timers_enabled"] > 0 or sd["services_active"] > 0:
            raise OrchestraError(
                "conflict",
                f"项目 {pid} 仍有后台运行中或未停用的 Timer/服务，请先点击「一键停止后台」后再移除",
                409,
            )
        hidden = _load_hidden()
        hidden[pid] = {
            "repo": str(layout.repo.resolve()),
            "config": layout.config.name,
            "removed_at": _now(),
            "actor": ctx.user_id,
        }
        _save_hidden(hidden)
        _audit(layout, ctx, "remove-ui", project=pid, repo=str(layout.repo), reason=str(ctx.trace_id or ""))
        _studio_audit(ctx, "remove-ui", project=pid, repo=str(layout.repo))
        return {
            "ok": True,
            "project": pid,
            "repo": str(layout.repo),
            "removed": True,
            "default": default_project_id(layout.home),
            "detail": f"已将项目 {pid} 从页面移除（仓库文件与配置均保留；如需继续，可通过「添加项目目录」重新加入）",
        }

    def enqueue(self, ctx: Ctx, draft: str, *, project: str | None = None) -> dict:
        layout = _Layout(project)
        name = Path(str(draft or "")).name
        if not DRAFT_RE.match(name):
            raise OrchestraError("bad_input", "draft 必须是 control/inbox/pending/ 下的文件名", 400)
        src = layout.pending / name
        if not src.is_file():
            raise OrchestraError("not_found", f"没有这份草案：{name}", 404)
        raw = src.read_text(encoding="utf-8")
        card = re.sub(r"\A<!--.*?-->\s*", "", raw, flags=re.S)
        why = _backlog_card_rejection(card)
        if why:
            raise OrchestraError("card_rejected", f"草案过不了引擎校验：{why}", 400)
        draft_phase = DRAFT_RE.match(name).group(1)
        suffix = re.sub(r"^[0-9]{2}[a-z]?-", "", draft_phase) or "card"

        backlog = layout.backlog_file
        git_committed = False
        phase = ""
        lock = _enqueue_lock(layout)
        fh = open(lock, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            original = backlog.read_bytes() if backlog.is_file() else None
            try:
                data = json.loads(original.decode("utf-8")) if original is not None else {"items": []}
            except (UnicodeDecodeError, ValueError):
                raise OrchestraError("bad_backlog", f"{BACKLOG_FILE} 不是合法 JSON", 409)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise OrchestraError("bad_backlog", f"{BACKLOG_FILE} 缺少 items 列表", 409)
            items = list(data["items"])
            phases = {str(it.get("phase") or "") for it in items if isinstance(it, dict)}
            if layout.phases.is_dir():
                phases |= {p.stem for p in layout.phases.glob("*.md")}
            n = 0
            for existing in phases:
                m = PHASE_NUM_RE.match(existing)
                if m:
                    n = max(n, int(m.group(1)))
            while True:
                n += 1
                if n > 99:
                    raise OrchestraError("phase_exhausted", "两段式阶段号 01..99 已用尽", 409)
                phase = f"{n:02d}-{suffix}"
                if phase not in phases and CARD_RE.match(phase):
                    break
            item = {"phase": phase, "title": suffix, "depends": [],
                    "notes": f"OMP Studio enqueue from {name}", "card": card.rstrip("\n") + "\n"}
            data["items"] = items + [item]
            _atomic_write(backlog, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

            try:
                if (layout.repo / ".git").exists():
                    dirty = _git_dirty(layout.repo, BACKLOG_FILE)
                    if dirty:
                        raise OrchestraError("dirty_worktree",
                                             "工作区除 docs/omp-backlog.json 外有未提交改动：" + "; ".join(dirty[:5]), 409)
                    add = _git(layout.repo, "add", "--", BACKLOG_FILE)
                    if add.returncode != 0:
                        raise OrchestraError("git_error", f"git add 失败：{(add.stderr or add.stdout).strip()[:400]}", 502)
                    commit = _git(layout.repo, "commit", "-m", f"chore(omp): enqueue {phase}", "--", BACKLOG_FILE)
                    if commit.returncode != 0:
                        _git(layout.repo, "reset", "-q", "--", BACKLOG_FILE)
                        raise OrchestraError("git_error", f"git commit 失败：{(commit.stderr or commit.stdout).strip()[:400]}", 502)
                    git_committed = True
            except OrchestraError:
                _restore_backlog(backlog, original)
                raise
        finally:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            finally:
                fh.close()

        try:
            src.unlink(missing_ok=True)
        except OSError:
            log.debug("enqueue 后草案移除失败：%s", src, exc_info=True)
        _audit(layout, ctx, "enqueue", phase=phase, draft=name,
               git_committed=git_committed, project=layout.project_id, reason=str(ctx.trace_id or ""))
        return {"ok": True, "project": layout.project_id, "draft": name, "phase": phase,
                "git_committed": git_committed, "backlog": str(backlog),
                "detail": f"{name} 已追加为 {phase}" + ("，并已提交 docs/omp-backlog.json" if git_committed else "，当前目录不是 git 仓库，仅写盘")}

    def run(self, ctx: Ctx, *, project: str | None = None) -> dict:
        layout = _Layout(project)
        pid = layout.project_id
        unit = f"omp-runner-{pid}.service"
        user_cmd = ["systemctl", "--user", "start", "--no-block", unit]
        sudo_cmd = ["sudo", "-n", "systemctl", "start", "--no-block", unit]
        notes: list[str] = []

        loaded = _proc(["systemctl", "--user", "cat", unit], timeout=10)
        if loaded.returncode == 0:
            proc = _proc(user_cmd, timeout=30)
            if proc.returncode == 0:
                _audit(layout, ctx, "run", project=pid, mode="user", reason=str(ctx.trace_id or ""))
                return {"ok": True, "triggered": True, "project": pid, "unit": unit,
                        "mode": "user", "command": " ".join(user_cmd)}
            notes.append(f"systemctl --user start 失败 rc={proc.returncode}：{(proc.stderr or proc.stdout).strip()[:300]}")
        else:
            notes.append(f"用户级单元未加载 rc={loaded.returncode}：{(loaded.stderr or loaded.stdout).strip()[:300]}")

        proc = _proc(sudo_cmd, timeout=30)
        if proc.returncode == 0:
            _audit(layout, ctx, "run", project=pid, mode="system", reason=str(ctx.trace_id or ""))
            return {"ok": True, "triggered": True, "project": pid, "unit": unit,
                    "mode": "system", "command": " ".join(sudo_cmd)}
        notes.append(f"sudo -n systemctl start 失败 rc={proc.returncode}：{(proc.stderr or proc.stdout).strip()[:300]}")

        command = f"sudo systemctl start --no-block {unit}"
        out = {"ok": False, "triggered": False, "needs_sudo": True, "project": pid,
               "unit": unit, "command": command, "detail": "；".join(notes)[-800:]}
        _audit(layout, ctx, "run", project=pid, triggered=False, needs_sudo=True, reason=str(ctx.trace_id or ""))
        return out

    def logs(self, ctx: Ctx, *, project: str | None = None, lines: int = 120) -> dict:
        layout = _Layout(project)
        try:
            n = max(1, min(int(lines), 400))
        except (TypeError, ValueError):
            n = 120
        rows = _tail(layout.report / "logs" / "runner.log", n)
        return {"ok": True, "project": layout.project_id, "log": "report/logs/runner.log",
                "lines": rows, "tail": rows, "cycle_running": _cycle_running(layout)}

    def timers(self, ctx: Ctx, *, project: str | None = None) -> dict:
        layout = _Layout(project)
        return {
            "ok": True,
            "project": layout.project_id,
            "systemd": _project_systemd_summary(layout.project_id),
        }

    def stop_timers(
        self,
        ctx: Ctx,
        *,
        project: str | None = None,
        disable: bool = True,
        stop_services: bool = True,
        include_runner_service: bool = False,
    ) -> dict:
        layout = _Layout(project)
        pid = layout.project_id
        before = _project_systemd_summary(pid)
        cycle_running = _cycle_running(layout)
        units = before.get("units") or []

        user_stopped: list[str] = []
        system_stopped: list[str] = []
        system_pending: list[str] = []
        notes: list[str] = []
        skipped_runner_service = False
        needs_sudo = False

        for scope in ("user", "system"):
            sc_units = [u for u in units if u["scope"] == scope]
            timers = [
                u["unit"]
                for u in sc_units
                if u["kind"] == "timer" and (u["active"] or (disable and u["enabled"]))
            ]
            services: list[str] = []
            failed_units = [u["unit"] for u in sc_units if u["active_state"] == "failed"]
            if stop_services:
                for u in sc_units:
                    if u["kind"] != "service":
                        continue
                    if not u["active"]:
                        continue
                    if u["role"] == "runner" and cycle_running and not include_runner_service:
                        skipped_runner_service = True
                        continue
                    services.append(u["unit"])

            if not timers and not services and not failed_units:
                continue

            prefix = ["systemctl", "--user"] if scope == "user" else ["sudo", "-n", "systemctl"]
            if scope == "user":
                if timers:
                    cmd = [*prefix, "disable", "--now", *timers] if disable else [*prefix, "stop", *timers]
                    p = _proc(cmd, timeout=30)
                    if p.returncode == 0:
                        user_stopped.extend(timers)
                    else:
                        notes.append(f"user timer 停止失败：{(p.stderr or p.stdout).strip()[:200]}")
                if services:
                    p = _proc([*prefix, "stop", *services], timeout=30)
                    if p.returncode == 0:
                        user_stopped.extend(services)
                    else:
                        notes.append(f"user service 停止失败：{(p.stderr or p.stdout).strip()[:200]}")
                if failed_units:
                    _proc([*prefix, "reset-failed", *failed_units], timeout=15)
            else:
                sudo_failed = False
                if timers:
                    cmd = [*prefix, "disable", "--now", *timers] if disable else [*prefix, "stop", *timers]
                    p = _proc(cmd, timeout=30)
                    if p.returncode == 0:
                        system_stopped.extend(timers)
                    else:
                        sudo_failed = True
                        system_pending.extend(timers)
                        notes.append(f"system timer 需 sudo：{(p.stderr or p.stdout).strip()[:200]}")
                if services:
                    p = _proc([*prefix, "stop", *services], timeout=30)
                    if p.returncode == 0:
                        system_stopped.extend(services)
                    else:
                        sudo_failed = True
                        system_pending.extend(services)
                        notes.append(f"system service 需 sudo：{(p.stderr or p.stdout).strip()[:200]}")
                if failed_units and not sudo_failed:
                    _proc([*prefix, "reset-failed", *failed_units], timeout=15)
                if sudo_failed:
                    needs_sudo = True

        cmd_parts: list[str] = []
        pending_timers = [u for u in system_pending if u.endswith(".timer")]
        pending_services = [u for u in system_pending if u.endswith(".service")]
        if pending_timers:
            verb = "disable --now" if disable else "stop"
            cmd_parts.append(f"sudo systemctl {verb} " + " ".join(pending_timers))
        if pending_services:
            cmd_parts.append("sudo systemctl stop " + " ".join(pending_services))
        command = " && ".join(cmd_parts)

        after = _project_systemd_summary(pid)
        _audit(
            layout,
            ctx,
            "timers-stop",
            project=pid,
            user_stopped=user_stopped,
            system_stopped=system_stopped,
            system_pending=system_pending,
            needs_sudo=needs_sudo,
            reason=str(ctx.trace_id or ""),
        )

        detail_parts: list[str] = []
        if user_stopped:
            detail_parts.append(f"已停止 {len(user_stopped)} 个用户级后台单元")
        if system_stopped:
            detail_parts.append(f"已停止 {len(system_stopped)} 个系统级后台单元")
        if skipped_runner_service:
            detail_parts.append("检测到当前周期正在运行，已保留 in-flight runner 进程（所有定时器已尝试停用）")
        if needs_sudo:
            detail_parts.append(f"有 {len(system_pending)} 个系统级单元需要 sudo 权限停止")
        if not detail_parts:
            detail_parts.append("该项目没有正在运行或已启用的定时器/后台单元")

        return {
            "ok": not needs_sudo,
            "project": pid,
            "needs_sudo": needs_sudo,
            "command": command,
            "user_stopped": user_stopped,
            "system_stopped": system_stopped,
            "system_pending": system_pending,
            "skipped_runner_service": skipped_runner_service,
            "systemd": after,
            "detail": "；".join(detail_parts) + (f"（{'；'.join(notes)}）" if notes and not needs_sudo else ""),
        }

    def start_timers(self, ctx: Ctx, *, project: str | None = None) -> dict:
        layout = _Layout(project)
        pid = layout.project_id
        before = _project_systemd_summary(pid)
        units = before.get("units") or []

        user_started: list[str] = []
        system_started: list[str] = []
        system_pending: list[str] = []
        needs_sudo = False

        for scope in ("user", "system"):
            sc_units = [u for u in units if u["scope"] == scope]
            timers = [
                u["unit"]
                for u in sc_units
                if u["kind"] == "timer" and (not u["active"] or not u["enabled"])
            ]
            bg_services = [
                u["unit"]
                for u in sc_units
                if u["role"] == "status-serve" and not u["active"]
            ]
            if not timers and not bg_services:
                continue
            prefix = ["systemctl", "--user"] if scope == "user" else ["sudo", "-n", "systemctl"]
            if scope == "user":
                if timers:
                    p = _proc([*prefix, "enable", "--now", *timers], timeout=30)
                    if p.returncode == 0:
                        user_started.extend(timers)
                if bg_services:
                    p = _proc([*prefix, "enable", "--now", *bg_services], timeout=30)
                    if p.returncode == 0:
                        user_started.extend(bg_services)
            else:
                targets = [*timers, *bg_services]
                p = _proc([*prefix, "enable", "--now", *targets], timeout=30)
                if p.returncode == 0:
                    system_started.extend(targets)
                else:
                    needs_sudo = True
                    system_pending.extend(targets)

        command = ("sudo systemctl enable --now " + " ".join(system_pending)) if system_pending else ""
        after = _project_systemd_summary(pid)
        _audit(
            layout,
            ctx,
            "timers-start",
            project=pid,
            user_started=user_started,
            system_started=system_started,
            system_pending=system_pending,
            needs_sudo=needs_sudo,
            reason=str(ctx.trace_id or ""),
        )
        detail_parts: list[str] = []
        if user_started:
            detail_parts.append(f"已启用 {len(user_started)} 个用户级单元")
        if system_started:
            detail_parts.append(f"已启用 {len(system_started)} 个系统级单元")
        if needs_sudo:
            detail_parts.append(f"有 {len(system_pending)} 个系统级单元需要 sudo 权限启用")
        if not detail_parts:
            detail_parts.append("所有定时器均已在运行")
        return {
            "ok": not needs_sudo,
            "project": pid,
            "needs_sudo": needs_sudo,
            "command": command,
            "user_started": user_started,
            "system_started": system_started,
            "system_pending": system_pending,
            "systemd": after,
            "detail": "；".join(detail_parts),
        }

    @staticmethod
    def _discover_spec_in_repo(repo_p: Path) -> Path | None:
        preferred = (
            "ARCHITECTURE.md",
            "docs/ARCHITECTURE.md",
            "SPEC.md",
            "docs/SPEC.md",
            "PLAN.md",
            "docs/PLAN.md",
            "DESIGN.md",
            "docs/DESIGN.md",
        )
        for rel in preferred:
            cand = (repo_p / rel).resolve()
            if cand.is_file() and cand.stat().st_size > 20:
                return cand
        ignored = {"readme.md", "changelog.md", "license.md", "api_contract.md"}
        cands: list[Path] = []
        for d in (repo_p, repo_p / "docs"):
            if not d.is_dir():
                continue
            for p in sorted(d.glob("*.md")):
                if p.is_file() and p.name.lower() not in ignored and p.stat().st_size > 20:
                    cands.append(p.resolve())
        if cands:
            cands.sort(key=lambda p: p.stat().st_size, reverse=True)
            return cands[0]
        readme = (repo_p / "README.md").resolve()
        if readme.is_file() and readme.stat().st_size > 200:
            return readme
        return None

    @staticmethod
    def _is_incomplete_stub(pid: str, repo_p: Path, home: Path) -> bool:
        cfg = home / "configs" / f"{pid}.env"
        if not cfg.is_file():
            return False
        if (repo_p / "run_tests.py").is_file():
            return False
        state_dir = repo_p / "report" / "state"
        if state_dir.is_dir() and any(state_dir.glob("*.done")):
            return False
        bp = repo_p / BACKLOG_FILE
        if bp.is_file():
            try:
                items = json.loads(bp.read_text(encoding="utf-8")).get("items") or []
                if len(items) > 0:
                    return False
            except Exception:
                pass
        return True

    @staticmethod
    def _jobs_dir() -> Path:
        d = DATA_DIR / "factory-jobs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _write_job(self, job_id: str, payload: dict) -> None:
        p = self._jobs_dir() / f"{job_id}.json"
        _atomic_write(p, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def factory_status(self, ctx: Ctx, *, job_id: str | None = None) -> dict:
        jdir = self._jobs_dir()
        target: Path | None = None
        if job_id and re.match(r"^[A-Za-z0-9_-]{4,64}$", job_id):
            cand = jdir / f"{job_id}.json"
            if cand.is_file():
                target = cand
        if target is None:
            files = sorted(jdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            files = [f for f in files if not f.name.endswith(".progress.json")]
            if not files:
                return {"ok": True, "has_job": False}
            target = files[0]
        try:
            job = json.loads(target.read_text(encoding="utf-8"))
        except Exception as e:
            return {"ok": False, "error": f"读取建仓任务失败: {e}", "error_code": "internal"}
        pfile = Path(job.get("progress_file") or "")
        if pfile.is_file():
            try:
                prog = json.loads(pfile.read_text(encoding="utf-8"))
                job["stage"] = prog.get("stage", job.get("stage", ""))
                job["label"] = prog.get("label", job.get("label", ""))
                job["percent"] = prog.get("percent", job.get("percent", 0))
            except Exception:
                pass
        return {"ok": True, "has_job": True, "job": job}

    def factory(
        self,
        ctx: Ctx,
        *,
        spec_path: str = "",
        target_repo: str = "",
        spec_text: str = "",
        project_id: str = "",
        port: int | None = None,
        db_name: str = "",
        dry_run: bool = False,
        force: bool = False,
        async_mode: bool = False,
    ) -> dict:
        spec_raw = (spec_path or "").strip()
        repo_raw = (target_repo or "").strip()
        if not isinstance(spec_text, str):
            raise OrchestraError("bad_input", "spec_text 必须是字符串", 400)
        text = spec_text.strip()
        if not repo_raw:
            raise OrchestraError("bad_input", "target_repo 不能为空", 400)

        pid = (project_id or "").strip().lower()
        if pid and not PROJECT_ID_RE.match(pid):
            raise OrchestraError("bad_input", f"project_id 不合法：{pid!r}（仅允许小写字母数字与连字符）", 400)

        if port is not None and port != "":
            try:
                port_i = int(port)
            except (TypeError, ValueError):
                raise OrchestraError("bad_input", f"port 必须是整数：{port!r}", 400)
            if not (1024 <= port_i <= 65535):
                raise OrchestraError("bad_input", f"port 超出允许范围 (1024~65535)：{port_i}", 400)
        else:
            port_i = None

        home = engine_home()
        factory_py = home / "engine" / "omp_factory.py"
        if not factory_py.is_file():
            raise EngineMissing("编排引擎缺少 engine/omp_factory.py")

        allowed_root = _allowed_root()
        repo_p = _resolve_under_root(repo_raw)
        resolved_hint = pid or re.sub(r"[^a-z0-9-]+", "-", repo_p.name.lower()).strip("-") or "project"

        spec_from_text = bool(text) and not spec_raw
        spec_auto_discovered = False
        if spec_from_text:
            fd, tmp_name = tempfile.mkstemp(prefix=".omp-spec-", suffix=".md", dir=str(allowed_root))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
            spec_p = Path(tmp_name).resolve()
        elif spec_raw:
            spec_p = Path(spec_raw).expanduser().resolve()
            if not spec_p.is_relative_to(allowed_root) or not spec_p.is_file():
                raise OrchestraError("bad_input", f"spec_path 必须是允许目录 {allowed_root} 下的可读文件：{spec_raw}", 400)
        else:
            if not repo_p.is_dir():
                raise OrchestraError("bad_input", f"未提供 Spec 且目标目录不存在：{repo_p}", 400)
            discovered = self._discover_spec_in_repo(repo_p)
            if not discovered:
                raise OrchestraError(
                    "bad_input",
                    f"目录 {repo_p} 中未找到 .md 需求说明书（如 ARCHITECTURE.md / SPEC.md），请放入 .md 文件或粘贴需求正文",
                    400,
                )
            spec_p = discovered
            spec_auto_discovered = True

        use_force = bool(force) or (not dry_run and self._is_incomplete_factory_stub_or_reg(resolved_hint, repo_p, home))

        def _build_cmd(progress_p: Path | None = None) -> list[str]:
            cmd = [sys.executable, str(factory_py), "--spec", str(spec_p), "--repo", str(repo_p), "--json"]
            if pid:
                cmd += ["--project-id", pid]
            if port_i is not None:
                cmd += ["--port", str(port_i)]
            if (db_name or "").strip():
                cmd += ["--db-name", db_name.strip()]
            if dry_run:
                cmd.append("--dry-run")
            if use_force:
                cmd.append("--force")
            if progress_p is not None:
                cmd += ["--progress-file", str(progress_p)]
            return cmd

        if async_mode:
            job_id = f"fj-{uuid.uuid4().hex[:10]}"
            prog_p = self._jobs_dir() / f"{job_id}.progress.json"
            job_rec = {
                "job_id": job_id,
                "status": "running",
                "project": resolved_hint,
                "repo": str(repo_p),
                "spec": str(spec_p),
                "spec_source": "spec_text" if spec_from_text else ("auto_discovered" if spec_auto_discovered else "spec_path"),
                "dry_run": bool(dry_run),
                "stage": "queued",
                "label": "正在启动自动建仓工厂…",
                "percent": 5,
                "started_at": _now(),
                "finished_at": "",
                "progress_file": str(prog_p),
                "result": None,
                "error": "",
            }
            self._write_job(job_id, job_rec)
            cmd = _build_cmd(prog_p)

            def _worker() -> None:
                try:
                    proc = subprocess.run(cmd, cwd=str(home), capture_output=True, text=True, timeout=FACTORY_ASYNC_TIMEOUT)
                    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                    parsed = _parse_json_tail(proc.stdout or "")
                    if proc.returncode != 0 or not parsed or not parsed.get("ok"):
                        detail = (parsed or {}).get("error") or combined[-800:] or f"rc={proc.returncode}"
                        job_rec["status"] = "failed"
                        job_rec["stage"] = "failed"
                        job_rec["label"] = f"建仓失败：{detail[:120]}"
                        job_rec["percent"] = 100
                        job_rec["error"] = f"自动建仓工厂失败：{detail}"
                        job_rec["finished_at"] = _now()
                        self._write_job(job_id, job_rec)
                        return

                    resolved_pid = str(parsed.get("project_id") or resolved_hint)
                    if not dry_run:
                        try:
                            _audit(_Layout(resolved_pid), ctx, "factory", project=resolved_pid,
                                   spec=str(spec_p), repo=str(repo_p), dry_run=False,
                                   total_cards=parsed.get("total_cards"), reason=str(ctx.trace_id or ""))
                        except Exception:
                            _studio_audit(ctx, "factory", project=resolved_pid, repo=str(repo_p))
                    else:
                        _studio_audit(ctx, "factory-dry-run", project=resolved_pid, repo=str(repo_p))

                    res_payload = {
                        "ok": True,
                        "project": resolved_pid,
                        "repo": str(repo_p),
                        "spec": str(spec_p),
                        "spec_source": job_rec["spec_source"],
                        "dry_run": bool(dry_run),
                        "total_cards": parsed.get("total_cards"),
                        "first_phase": parsed.get("first_phase"),
                        "config_path": parsed.get("config_path", ""),
                        "detail": (
                            f"dry-run 完成：预拆卡 {parsed.get('total_cards')} 张（首卡 {parsed.get('first_phase')}）"
                            if dry_run
                            else f"项目 {resolved_pid} 建仓完成：共 {parsed.get('total_cards')} 张卡，已注册定时器并触发首卡 {parsed.get('first_phase')}"
                        ),
                        "result": parsed,
                    }
                    job_rec["status"] = "succeeded"
                    job_rec["stage"] = "done"
                    job_rec["label"] = res_payload["detail"]
                    job_rec["percent"] = 100
                    job_rec["project"] = resolved_pid
                    job_rec["result"] = res_payload
                    job_rec["finished_at"] = _now()
                    self._write_job(job_id, job_rec)
                except subprocess.TimeoutExpired:
                    job_rec["status"] = "failed"
                    job_rec["stage"] = "failed"
                    job_rec["label"] = f"执行超时（超过 {FACTORY_ASYNC_TIMEOUT}s）"
                    job_rec["percent"] = 100
                    job_rec["error"] = f"omp_factory 执行超过 {FACTORY_ASYNC_TIMEOUT}s 超时"
                    job_rec["finished_at"] = _now()
                    self._write_job(job_id, job_rec)
                except Exception as exc:
                    job_rec["status"] = "failed"
                    job_rec["stage"] = "failed"
                    job_rec["label"] = f"内部错误：{exc}"
                    job_rec["percent"] = 100
                    job_rec["error"] = str(exc)
                    job_rec["finished_at"] = _now()
                    self._write_job(job_id, job_rec)
                finally:
                    if spec_from_text:
                        try:
                            spec_p.unlink(missing_ok=True)
                        except OSError:
                            pass

            t = threading.Thread(target=_worker, name=f"factory-{job_id}", daemon=True)
            t.start()
            return {
                "ok": True,
                "queued": True,
                "job_id": job_id,
                "project": resolved_hint,
                "repo": str(repo_p),
                "spec": str(spec_p),
                "spec_source": job_rec["spec_source"],
                "dry_run": bool(dry_run),
                "detail": f"已提交后台建仓任务 {job_id}（使用说明书：{spec_p.name}）",
            }

        cmd = _build_cmd(None)
        try:
            proc = subprocess.run(cmd, cwd=str(home), capture_output=True, text=True, timeout=FACTORY_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise OrchestraError("plan_timeout", f"omp_factory 执行超过 {FACTORY_TIMEOUT}s 超时", 504)
        except OSError as e:
            raise OrchestraError("engine_missing", f"无法执行 omp_factory.py：{e}", 503)
        finally:
            if spec_from_text:
                try:
                    spec_p.unlink(missing_ok=True)
                except OSError:
                    log.debug("临时 spec 清理失败：%s", spec_p, exc_info=True)

        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        parsed = _parse_json_tail(proc.stdout or "")
        if proc.returncode != 0 or not parsed or not parsed.get("ok"):
            detail = (parsed or {}).get("error") or combined[-800:] or f"rc={proc.returncode}"
            raise OrchestraError("plan_failed", f"自动建仓工厂失败：{detail}", 502)

        resolved_pid = str(parsed.get("project_id") or pid or repo_p.name)
        if not dry_run:
            try:
                _audit(_Layout(resolved_pid), ctx, "factory", project=resolved_pid,
                       spec=str(spec_p), repo=str(repo_p), dry_run=False,
                       total_cards=parsed.get("total_cards"), reason=str(ctx.trace_id or ""))
            except Exception:
                _studio_audit(ctx, "factory", project=resolved_pid, repo=str(repo_p))
        else:
            _studio_audit(ctx, "factory-dry-run", project=resolved_pid, repo=str(repo_p))

        return {
            "ok": True,
            "project": resolved_pid,
            "repo": str(repo_p),
            "spec": str(spec_p),
            "spec_source": "spec_text" if spec_from_text else ("auto_discovered" if spec_auto_discovered else "spec_path"),
            "dry_run": bool(dry_run),
            "total_cards": parsed.get("total_cards"),
            "first_phase": parsed.get("first_phase"),
            "config_path": parsed.get("config_path", ""),
            "detail": (
                f"dry-run 完成：预拆卡 {parsed.get('total_cards')} 张（首卡 {parsed.get('first_phase')}）"
                if dry_run
                else f"项目 {resolved_pid} 建仓完成：共 {parsed.get('total_cards')} 张卡，已注册定时器并触发首卡 {parsed.get('first_phase')}"
            ),
            "result": parsed,
        }

    def _is_incomplete_factory_stub_or_reg(self, pid: str, repo_p: Path, home: Path) -> bool:
        return self._is_incomplete_stub(pid, repo_p, home)

    def _run_dispatch_once(self, layout: _Layout, phase: str) -> dict:
        dispatch_py = layout.home / "engine" / "omp_dispatch.py"
        if not dispatch_py.is_file():
            return {"ran": False, "rc": None, "detail": "未找到 engine/omp_dispatch.py，已清除旧标记等待后台定时器"}
        try:
            proc = subprocess.run(
                [sys.executable, str(dispatch_py), str(layout.config), "--once", "--phase", phase],
                cwd=str(layout.home),
                capture_output=True,
                text=True,
                timeout=45,
            )
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            return {
                "ran": proc.returncode == 0,
                "rc": proc.returncode,
                "detail": out[-400:] if out else f"omp_dispatch rc={proc.returncode}",
            }
        except subprocess.TimeoutExpired:
            return {"ran": False, "rc": None, "detail": "单次诊断等待超过 45s，已清除旧标记并转由后台处理"}
        except OSError as e:
            return {"ran": False, "rc": None, "detail": f"无法执行 omp_dispatch.py：{e}"}

    def recover_card(
        self,
        ctx: Ctx,
        *,
        phase: str,
        action: str,
        hint: str = "",
        project: str | None = None,
        trigger_run: bool = False,
    ) -> dict:
        ph = str(phase or "").strip()
        if not ph or Path(ph).name != ph or "/" in ph or "\\" in ph or ".." in ph or not CARD_RE.match(ph):
            raise OrchestraError("bad_input", f"非法的 phase 卡号：{phase!r}", 400)
        act = str(action or "").strip()
        if act not in RECOVER_ACTIONS:
            raise OrchestraError("bad_input", f"未知恢复动作 {action!r}（{', '.join(RECOVER_ACTIONS)}）", 400)

        layout = _Layout(project)
        card_file = layout.phases / f"{ph}.md"
        if not card_file.is_file():
            raise OrchestraError("not_found", f"项目 {layout.project_id} 下没有卡 {ph}", 404)
        if _cycle_running(layout):
            raise OrchestraError("conflict", "当前周期正在运行中，请先等待本轮结束或暂停后再处置失败卡", 409)

        layout.state.mkdir(parents=True, exist_ok=True)
        done_file = layout.state / f"{ph}.done"
        failed_file = layout.state / f"{ph}.failed"

        def _clear_markers(*, keep_failed: bool) -> None:
            for suf in (".diagnosed", ".last-verdict.json", ".autoresolve.count", ".human", ".alert-failed"):
                (layout.state / f"{ph}{suf}").unlink(missing_ok=True)
            if not keep_failed:
                failed_file.unlink(missing_ok=True)
                (layout.state / f"{ph}.failed.count").unlink(missing_ok=True)
            pending = _action_pending(layout)
            if pending and pending.get("phase") == ph:
                layout.action.unlink(missing_ok=True)

        run_result: dict | None = None
        if act == "retry":
            _clear_markers(keep_failed=False)
            (layout.state / f"{ph}.hint").unlink(missing_ok=True)
            (layout.state / ".stalled").unlink(missing_ok=True)
            (layout.state / ".complete").unlink(missing_ok=True)
            _audit(layout, ctx, "card-retry", phase=ph, project=layout.project_id, reason=str(ctx.trace_id or ""))
            detail = f"卡 {ph} 已重置失败与熔断计数，等待下一轮执行"
            if trigger_run:
                run_result = self.run(ctx, project=layout.project_id)
                if run_result.get("triggered"):
                    detail = f"卡 {ph} 已重置，并已立即触发一轮运行（{run_result.get('unit')}）"
                elif run_result.get("needs_sudo"):
                    detail = f"卡 {ph} 已重置（立即触发需要 sudo，可等待定时器或手动执行：{run_result.get('command')}）"
            return {"ok": True, "project": layout.project_id, "phase": ph, "action": act, "detail": detail, "run_result": run_result}

        if act == "retry_with_hint":
            clean_hint = str(hint or "").strip()
            if not clean_hint:
                raise OrchestraError("bad_input", "带提示重跑需要填写一句给 OMP 的修正提示", 400)
            _clear_markers(keep_failed=False)
            (layout.state / ".stalled").unlink(missing_ok=True)
            (layout.state / ".complete").unlink(missing_ok=True)
            _atomic_write(layout.state / f"{ph}.hint", clean_hint + "\n")
            _audit(layout, ctx, "card-retry-hint", phase=ph, project=layout.project_id,
                   hint=clean_hint[:200], reason=str(ctx.trace_id or ""))
            detail = f"已写入人工提示并重置卡 {ph}，下一轮会把你的提示附在卡末尾执行"
            if trigger_run:
                run_result = self.run(ctx, project=layout.project_id)
                if run_result.get("triggered"):
                    detail = f"已写入人工提示并立即触发一轮运行（{run_result.get('unit')}）"
                elif run_result.get("needs_sudo"):
                    detail = f"已写入人工提示并重置卡 {ph}（立即触发需要 sudo，可等待定时器或手动执行：{run_result.get('command')}）"
            return {"ok": True, "project": layout.project_id, "phase": ph, "action": act, "detail": detail, "run_result": run_result}

        if act == "rediagnose":
            if done_file.exists():
                raise OrchestraError("conflict", f"卡 {ph} 已经是完成状态，无需重新诊断", 409)
            failed_file.touch(exist_ok=True)
            _clear_markers(keep_failed=True)
            disp = self._run_dispatch_once(layout, ph)
            _audit(layout, ctx, "card-rediagnose", phase=ph, project=layout.project_id,
                   ran=bool(disp.get("ran")), reason=str(ctx.trace_id or ""))
            detail = (
                f"已清除旧诊断并完成一次重新诊断：{disp.get('detail')}"
                if disp.get("ran")
                else f"已清除卡 {ph} 的旧诊断与熔断标记（{disp.get('detail')}）"
            )
            return {"ok": True, "project": layout.project_id, "phase": ph, "action": act,
                    "dispatch": disp, "detail": detail}

        # mark_done
        note = str(hint or "").strip() or "OMP Studio 人工确认为已完成"
        _clear_markers(keep_failed=False)
        (layout.state / f"{ph}.hint").unlink(missing_ok=True)
        (layout.state / ".stalled").unlink(missing_ok=True)
        _atomic_write(done_file, f"manual mark_done from OMP Studio by {ctx.user_id} at {_now()}: {note}\n")
        _audit(layout, ctx, "card-mark-done", phase=ph, project=layout.project_id,
               note=note[:200], reason=str(ctx.trace_id or ""))
        return {"ok": True, "project": layout.project_id, "phase": ph, "action": act,
                "detail": f"卡 {ph} 已人工标为完成并解除失败阻塞"}


def _shell_words(cmd: str) -> list[str]:
    return shlex.split(cmd)
