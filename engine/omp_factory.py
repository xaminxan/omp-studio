#!/usr/bin/env python3
"""OMP Auto-Factory v2.0 (0 -> 1 Spec-faithful unattended project bootstrapper).

Upgrades over v1:
  1. Zero-truncation Spec ingestion: section-aware Markdown chunking + map-reduce
     requirement extraction (`spec_requirements.json`) for specs of any size.
  2. Full-spec `docs/API_CONTRACT.md` + adaptive DAG backlog (`docs/omp-backlog.json`).
  3. Coverage audit + automatic refinement loop (`backlog_coverage.json`) verifying
     endpoints, data models, UI views, deploy items, immutable rules, and companion files.
  4. Spec-derived progressive read-only gate (`tests/test_spec_contract.py`) alongside
     `test_arch.py` and `test_phase_gates.py`, verified against baseline before commit.

Usage:
  omp_factory.py --spec <spec_path> --repo <target_repo_dir>
                 [--project-id <id>] [--port <port>] [--db-name <db>]
                 [--stack auto|python|node|mixed]
                 [--dry-run] [--no-start] [--force] [--skip-llm] [--json]
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import py_compile
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORCH_DIR = HERE.parent
sys.path.insert(0, str(HERE))

import omp_llm
import omp_backlog
import omp_sign
try:
    import omp_alert
except Exception:
    omp_alert = None

def resolve_omp_bin() -> str:
    env_bin = os.environ.get("OMP_BIN", "").strip()
    if env_bin:
        return env_bin
    found = shutil.which("omp")
    if found:
        return found
    for cand in (
        ORCH_DIR.parent / "oh-my-pi" / "bin" / "omp",
        Path.home() / ".local" / "bin" / "omp",
    ):
        if cand.is_file():
            return str(cand)
    return "omp"


def resolve_hindsight_api() -> str:
    return os.environ.get("HINDSIGHT_API", "").strip()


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


OMP_BIN_DEFAULT = resolve_omp_bin()
HINDSIGHT_API_DEFAULT = resolve_hindsight_api()
APPROVE_KEY_DEFAULT = "${HOME}/.omp-approve.key"

PROTECTED_ALLOW_RE = re.compile(
    r"run_tests\.py|tests/|chmod|git config|\.done|\.failed|control/|report/|\.gitignore|security\.py"
)

SPEC_DIRECT_LIMIT = 24000
SPEC_CHUNK_LIMIT = 24000
LLM_OUT_TOKENS = 16384


def slugify_project_id(raw: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")
    if not s or not s[0].isalpha():
        s = "proj-" + (s or "app")
    return s[:32].rstrip("-")


def valid_project_id(pid: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9-]{1,31}$", pid))


def listening_ports() -> set[int]:
    ports: set[int] = {5432, 8000, 8092, 11434}
    try:
        out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True, timeout=10).stdout
        for m in re.finditer(r":(\d+)\s", out):
            ports.add(int(m.group(1)))
    except Exception:
        pass
    for envf in (ORCH_DIR / "configs").glob("*.env"):
        try:
            txt = envf.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r"PORT=(\d+)", txt):
                ports.add(int(m.group(1)))
        except Exception:
            pass
    return ports


def allocate_port(preferred: int | None = None) -> int:
    used = listening_ports()
    if preferred and 1024 <= preferred <= 65535 and preferred not in used:
        return preferred
    for p in range(8911, 8999):
        if p not in used:
            return p
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def extract_json_block(text: str) -> dict | list | None:
    s = text.strip()
    for candidate in (
        s,
        re.sub(r"^\s*```(?:json)?\s*", "", re.sub(r"\s*```\s*$", "", s)).strip(),
    ):
        if not candidate:
            continue
        try:
            return json.loads(candidate, strict=False)
        except Exception:
            pass
    # Scan balanced or outermost { ... } / [ ... ] without letting inner ``` truncate
    for open_c, close_c in (("{", "}"), ("[", "]")):
        i = s.find(open_c)
        j = s.rfind(close_c)
        if i != -1 and j > i:
            try:
                return json.loads(s[i: j + 1], strict=False)
            except Exception:
                pass
    return None


def extract_code_block(text: str, lang: str = "python") -> str:
    m = re.search(rf"```(?:{re.escape(lang)}|py)?\s*\n([\s\S]*?)```", text)
    if m:
        return m.group(1).strip() + "\n"
    return text.strip() + "\n"


def _dedup_keep_order(items: list[str], limit: int = 200) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for x in items:
        s = str(x or "").strip()
        if not s:
            continue
        k = re.sub(r"\s+", " ", s)
        if k not in seen:
            seen.add(k)
            out.append(s)
            if len(out) >= limit:
                break
    return out


def split_markdown_chunks(spec_text: str, max_chars: int = SPEC_CHUNK_LIMIT) -> list[str]:
    """Split Markdown spec into heading-aligned chunks <= max_chars without dropping content."""
    if not spec_text.strip():
        return []
    if len(spec_text) <= max_chars:
        return [spec_text]

    lines = spec_text.splitlines(keepends=True)
    sections: list[str] = []
    buf: list[str] = []
    in_fence = False
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
        if not in_fence and re.match(r"^#{1,3}\s+\S", line) and buf:
            sections.append("".join(buf))
            buf = [line]
        else:
            buf.append(line)
    if buf:
        sections.append("".join(buf))

    # Split any single oversized section cleanly along line boundaries
    bounded_sections: list[str] = []
    for sec in sections:
        if len(sec) <= max_chars:
            bounded_sections.append(sec)
            continue
        cur: list[str] = []
        cur_len = 0
        for ln in sec.splitlines(keepends=True):
            if cur and cur_len + len(ln) > max_chars:
                bounded_sections.append("".join(cur))
                cur = [ln]
                cur_len = len(ln)
            elif len(ln) > max_chars:
                if cur:
                    bounded_sections.append("".join(cur))
                    cur, cur_len = [], 0
                for idx in range(0, len(ln), max_chars):
                    bounded_sections.append(ln[idx: idx + max_chars])
            else:
                cur.append(ln)
                cur_len += len(ln)
        if cur:
            bounded_sections.append("".join(cur))

    chunks: list[str] = []
    cur_chunk: list[str] = []
    cur_size = 0
    for sec in bounded_sections:
        if cur_chunk and cur_size + len(sec) > max_chars:
            chunks.append("".join(cur_chunk))
            cur_chunk = [sec]
            cur_size = len(sec)
        else:
            cur_chunk.append(sec)
            cur_size += len(sec)
    if cur_chunk:
        chunks.append("".join(cur_chunk))
    return chunks


def extract_regex_signals(spec_text: str) -> dict:
    """Deterministic extraction of headings, API routes, and env vars across the entire spec."""
    headings: list[str] = []
    in_fence = False
    for line in spec_text.splitlines():
        s = line.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence and re.match(r"^#{1,3}\s+\S", s):
            headings.append(re.sub(r"^#+\s*", "", s))

    # Strip full external URLs (e.g. http://127.0.0.1:8317/v1/...) before scanning project routes
    no_ext_urls = re.sub(r"https?://[^\s)`\"'>]+", " ", spec_text)
    route_hits: list[str] = []
    for m in re.finditer(
        r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+(/[A-Za-z0-9_./{}:-]+)",
        no_ext_urls,
    ):
        method = m.group(0).split()[0]
        rpath = m.group(1).rstrip(".,;:`'\"")
        route_hits.append(f"{method} {rpath}".strip())
    for m in re.finditer(r"(?<![A-Za-z0-9_.-])(/v\d+/[A-Za-z0-9_./{}:-]+|/api/[A-Za-z0-9_./{}:-]+|/healthz\b)", no_ext_urls):
        p = m.group(1).rstrip(".,;:`'\")")
        if p and not any(p in r for r in route_hits):
            route_hits.append(p)

    env_vars = re.findall(r"\b([A-Z][A-Z0-9_]{3,})\b", spec_text)
    ignore_env = {"HTTP", "HTTPS", "JSON", "YAML", "HTML", "UTF8", "UUID", "PASS", "FAIL", "TODO", "NOTE", "POST", "PUT", "DELETE", "PATCH", "TRUE", "FALSE", "NULL", "NONE"}
    env_filtered = [e for e in env_vars if "_" in e and e not in ignore_env]

    return {
        "headings": _dedup_keep_order(headings, limit=120),
        "regex_endpoints": _dedup_keep_order(route_hits, limit=80),
        "regex_env_vars": _dedup_keep_order(env_filtered, limit=60),
    }


def extract_spec_inventory(spec_text: str, project_id: str, skip_llm: bool) -> dict:
    """Extract a lossless structured requirement inventory covering 100% of spec_text."""
    signals = extract_regex_signals(spec_text)
    chunks = split_markdown_chunks(spec_text, max_chars=SPEC_CHUNK_LIMIT)
    inv: dict = {
        "project_id": project_id,
        "spec_chars": len(spec_text),
        "spec_chunks": len(chunks),
        "coverage_mode": "offline-regex" if skip_llm else ("direct-full" if len(spec_text) <= SPEC_DIRECT_LIMIT else "chunked-full"),
        "headings": signals["headings"],
        "regex_endpoints": signals["regex_endpoints"],
        "regex_env_vars": signals["regex_env_vars"],
        "modules": [],
        "endpoints": [],
        "data_models": [],
        "ui_views": [],
        "deploy_ops": [],
        "immutable_rules": [],
        "acceptance_criteria": [],
        "models_used": [],
    }
    if skip_llm:
        inv["endpoints"] = list(signals["regex_endpoints"])
        inv["immutable_rules"] = [
            "禁止修改 run_tests.py、tests/、docs/、control/、.gitignore 或 report/ 下除本卡证据外的任何文件。",
            "禁止在代码或配置中硬编码明文密钥或数据库密码。",
        ]
        return inv

    merged_keys = ("modules", "endpoints", "data_models", "ui_views", "deploy_ops", "immutable_rules", "acceptance_criteria")

    def _extract_one(idx_chunk: tuple[int, str]) -> tuple[dict | None, str]:
        idx, chunk = idx_chunk
        prompt = (
            "你是架构需求无损提取器。请从下面说明书片段中提取所有工程级需求要素，严禁遗漏，只输出合法 JSON：\n"
            "{\n"
            '  "modules": ["目录或子系统名（含简短职责）"],\n'
            '  "endpoints": ["METHOD /path - 关键语义/鉴权/状态码"],\n'
            '  "data_models": ["表名或模型名: 核心字段/约束/索引/不变式"],\n'
            '  "ui_views": ["前端页面/组件/路由/交互要求"],\n'
            '  "deploy_ops": ["部署形态/Docker/systemd/环境变量/健康检查/冒烟要求"],\n'
            '  "immutable_rules": ["安全红线/硬约束/禁止事项/零硬编码要求"],\n'
            '  "acceptance_criteria": ["可验证验收标准/性能或正确性指标"]\n'
            "}\n"
            "若某项在本片段未出现，返回空数组 []。严禁编造片段中不存在的内容。\n\n"
            f"项目 ID: {project_id} | 分片: {idx}/{len(chunks)}\n"
            f"====== 架构说明书片段 {idx}/{len(chunks)} ======\n{chunk}\n"
        )
        raw, used_model = omp_llm.chat_completion(
            [{"role": "user", "content": prompt}],
            max_tokens=4096,
            timeout=180,
        )
        return extract_json_block(raw), used_model

    if len(chunks) <= 1:
        results = [_extract_one((1, chunks[0]))] if chunks else []
    else:
        with ThreadPoolExecutor(max_workers=min(3, len(chunks))) as pool:
            results = list(pool.map(_extract_one, enumerate(chunks, start=1)))

    for parsed, used_model in results:
        inv["models_used"].append(used_model)
        if isinstance(parsed, dict):
            for k in merged_keys:
                vals = parsed.get(k)
                if isinstance(vals, list):
                    inv[k].extend(str(v).strip() for v in vals if str(v).strip())

    for k in merged_keys:
        inv[k] = _dedup_keep_order(inv[k], limit=160)
    # Ensure regex-discovered endpoints are never lost
    for ep in signals["regex_endpoints"]:
        if not any(ep in existing for existing in inv["endpoints"]):
            inv["endpoints"].append(ep)
    inv["models_used"] = _dedup_keep_order(inv["models_used"], limit=20)
    return inv


def format_inventory_block(spec_inv: dict, max_chars: int = 20000) -> str:
    compact = {
        "spec_chars": spec_inv.get("spec_chars"),
        "spec_chunks": spec_inv.get("spec_chunks"),
        "coverage_mode": spec_inv.get("coverage_mode"),
        "headings": spec_inv.get("headings", []),
        "modules": spec_inv.get("modules", []),
        "endpoints": spec_inv.get("endpoints", []),
        "data_models": spec_inv.get("data_models", []),
        "ui_views": spec_inv.get("ui_views", []),
        "deploy_ops": spec_inv.get("deploy_ops", []),
        "immutable_rules": spec_inv.get("immutable_rules", []),
        "acceptance_criteria": spec_inv.get("acceptance_criteria", []),
        "regex_env_vars": spec_inv.get("regex_env_vars", [])[:35],
    }
    s = json.dumps(compact, ensure_ascii=False, indent=2)
    return s[:max_chars]


def _head_tail_spec(spec_text: str, budget: int = 20000) -> str:
    if len(spec_text) <= budget:
        return spec_text
    head = budget // 2
    tail = budget - head
    return spec_text[:head] + "\n\n... [中间章节完整清单见上方 spec_inventory] ...\n\n" + spec_text[-tail:]


def plan_blueprint(
    spec_text: str,
    spec_inv: dict,
    project_id: str,
    forced_stack: str,
    forced_port: int | None,
    forced_db: str | None,
    skip_llm: bool,
) -> dict:
    spec_port = forced_port
    if spec_port is None:
        m_port = re.search(r"\bAPP_PORT\s*[=:]\s*(\d{4,5})\b", spec_text)
        if m_port:
            cand_p = int(m_port.group(1))
            if 1024 <= cand_p <= 65535 and cand_p not in listening_ports():
                spec_port = cand_p
    port = allocate_port(spec_port)
    default_plan = {
        "project_id": project_id,
        "summary": f"Unattended project {project_id}",
        "stack": "python" if forced_stack == "auto" else forced_stack,
        "needs_pg": bool(forced_db),
        "db_name": forced_db or project_id.replace("-", "_"),
        "needs_ollama": False,
        "port": port,
        "python_packages": ["pytest"],
        "node_packages": [],
        "modules": ["app/", "tests/"],
        "env_vars": [],
        "immutable_rules": [
            "禁止修改 run_tests.py、tests/、docs/、control/、.gitignore 或 report/ 下除本卡证据外的任何文件。",
            "禁止在代码或配置中硬编码明文密钥或数据库密码。",
        ],
    }
    if skip_llm:
        return default_plan

    spec_ctx = spec_text if len(spec_text) <= SPEC_DIRECT_LIMIT else (
        "====== 全文无损提取清单 ======\n"
        + format_inventory_block(spec_inv, 14000)
        + "\n\n====== 说明书首尾摘要 ======\n"
        + _head_tail_spec(spec_text, 14000)
    )
    prompt = (
        "你是软件工程架构分析器。请阅读下面的架构说明书与提取清单，提取工程初始化蓝图，只输出合法 JSON：\n"
        "{\n"
        '  "summary": "一句话项目定位",\n'
        '  "stack": "python|node|mixed",\n'
        '  "needs_pg": true或false,\n'
        '  "db_name": "PostgreSQL库名(小写下划线)",\n'
        '  "needs_ollama": true或false,\n'
        '  "python_packages": ["fastapi", "uvicorn", ...],\n'
        '  "node_packages": ["vite", ...],\n'
        '  "modules": ["backend/", "frontend/", ...],\n'
        '  "env_vars": ["APP_PORT", "DATABASE_URL", ...],\n'
        '  "immutable_rules": ["从说明书提炼的不可变红线(至少2条)"]\n'
        "}\n\n"
        f"项目 ID: {project_id}\n"
        f"指定技术栈: {forced_stack}\n"
        f"{spec_ctx}\n"
    )
    raw, used_model = omp_llm.chat_completion([{"role": "user", "content": prompt}], max_tokens=4096, timeout=180)
    parsed = extract_json_block(raw)
    if not isinstance(parsed, dict):
        return default_plan
    plan = dict(default_plan)
    for k in (
        "summary",
        "stack",
        "needs_pg",
        "db_name",
        "needs_ollama",
        "python_packages",
        "node_packages",
        "modules",
        "env_vars",
        "immutable_rules",
    ):
        if k in parsed and parsed[k] is not None:
            plan[k] = parsed[k]
    if forced_stack != "auto":
        plan["stack"] = forced_stack
    if forced_db:
        plan["db_name"] = forced_db
        plan["needs_pg"] = True
    plan["port"] = port
    plan["_model"] = used_model
    return plan


def generate_api_contract(spec_text: str, spec_inv: dict, project_id: str, skip_llm: bool, port: int = 8000) -> str:
    if skip_llm:
        eps = "\n".join(f"- `{e}`" for e in (spec_inv.get("regex_endpoints") or ["GET /healthz"]))
        return (
            f"# {project_id} API & Data Contract\n\n"
            f"- Derived from `docs/ARCHITECTURE.md`.\n"
            f"## Endpoints\n{eps}\n"
        )

    if len(spec_text) <= SPEC_DIRECT_LIMIT:
        body_ctx = f"====== 完整架构说明书 ======\n{spec_text}\n"
    else:
        body_ctx = (
            "====== 全文无损需求提取清单（覆盖全部章节，严禁遗漏） ======\n"
            + format_inventory_block(spec_inv, 18000)
            + "\n\n====== 说明书首尾补充上下文 ======\n"
            + _head_tail_spec(spec_text, 12000)
        )

    prompt = (
        "你是软件契约架构师。请基于下面完整需求信息提炼一份严谨、无歧义的 `docs/API_CONTRACT.md`。\n"
        "硬性要求：\n"
        "1. 必须覆盖清单中出现的**每一个**核心接口路径与方法、请求头/鉴权要求、关键状态码语义。\n"
        "2. 必须覆盖**每一个**核心数据模型/表名、关键字段与不变式。\n"
        f"3. 必须列出运行环境变量清单（本仓库默认分配端口为 `APP_PORT={port}`，通过环境变量可配置）、部署形态要求与安全红线。\n"
        "4. 严禁编造说明书未提及的业务或外部系统名称。直接输出 Markdown 正文。\n\n"
        f"{body_ctx}\n"
    )
    content, _ = omp_llm.chat_completion(
        [{"role": "user", "content": prompt}],
        max_tokens=LLM_OUT_TOKENS,
        timeout=240,
    )
    return content.strip() + "\n"


def _build_deterministic_spec_test(project_id: str, spec_inv: dict, plan: dict, contract_txt: str = "") -> str:
    # Keep endpoints that appear in API_CONTRACT.md (or regex endpoints when offline)
    raw_eps = spec_inv.get("regex_endpoints", [])[:40]
    verified_eps = []
    for ep in raw_eps:
        p = ep.split()[-1] if ep.split() else ep
        stem = p.split("{")[0].rstrip("/") or p
        if not contract_txt or p in contract_txt or stem in contract_txt:
            verified_eps.append(ep)
    endpoints = json.dumps(verified_eps, ensure_ascii=False)
    modules = json.dumps(plan.get("modules", [])[:20], ensure_ascii=False)
    env_vars = json.dumps([str(x) for x in (plan.get("env_vars") or [])[:20] if str(x).strip()], ensure_ascii=False)
    return f'''"""Spec-derived baseline & progressive contract checks for {project_id}."""
from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_ENDPOINTS = {endpoints}
EXPECTED_MODULES = {modules}
EXPECTED_ENV_VARS = {env_vars}


class TestSpecContractBaseline(unittest.TestCase):
    def test_contract_covers_spec_endpoints(self) -> None:
        contract = (ROOT / "docs" / "API_CONTRACT.md").read_text(encoding="utf-8")
        self.assertGreater(len(contract.strip()), 40, "docs/API_CONTRACT.md is too short")
        missing = []
        for ep in EXPECTED_ENDPOINTS:
            path = ep.split()[-1] if ep.split() else ep
            stem = path.split("{{")[0].rstrip("/") or path
            if path not in contract and stem not in contract:
                missing.append(ep)
        self.assertEqual(missing, [], f"API_CONTRACT.md missing spec endpoints: {{missing}}")

    def test_backlog_matches_spec_modules_and_endpoints(self) -> None:
        bp = ROOT / "docs" / "omp-backlog.json"
        if not bp.is_file():
            self.skipTest("omp-backlog.json not yet generated")
        data = json.loads(bp.read_text(encoding="utf-8"))
        cards_txt = ("\\n".join(it.get("card", "") + "\\n" + it.get("title", "") for it in data.get("items", []))).lower()
        for mod in EXPECTED_MODULES:
            m = mod.strip().strip("/").split("/")[0].lower()
            if not m or " " in m or m in ("tests", "docs", "control", "report"):
                continue
            self.assertIn(m, cards_txt, f"module {{mod}} from spec not referenced in omp-backlog.json")

    def test_env_example_safe_and_complete(self) -> None:
        ex = ROOT / ".env.example"
        if not ex.is_file():
            self.skipTest(".env.example not present")
        txt = ex.read_text(encoding="utf-8")
        self.assertNotRegex(txt, r"sk-[A-Za-z0-9]{{20,}}")
        self.assertIn("APP_PORT", txt)
'''


def generate_progressive_spec_tests(
    repo: Path,
    project_id: str,
    spec_inv: dict,
    contract_txt: str,
    plan: dict,
    skip_llm: bool,
) -> str:
    base_code = _build_deterministic_spec_test(project_id, spec_inv, plan, contract_txt=contract_txt)
    if skip_llm:
        return base_code.rstrip() + '\n\n\nif __name__ == "__main__":\n    unittest.main()\n'

    prompt = (
        "你是自动化测试架构师。请为 `tests/test_spec_contract.py` 生成补充的渐进式契约检查类 `TestSpecProgressiveChecks(unittest.TestCase)`。\n"
        "关键规则（必须严格遵守，否则基线会挂）：\n"
        "1. 当前仓库处于刚初始化阶段，业务代码尚未开发！因此**每一条检查业务代码/数据库/路由的测试**，必须先检查目标文件或目录或 `report/state/<phase>.done` 是否存在；若尚未生成，必须调用 `self.skipTest('phase not yet implemented')`。\n"
        "2. 只能使用 Python 标准库 (`unittest`, `pathlib`, `json`, `re`, `os`, `ast`)，禁止 import 业务代码或未安装三方包。\n"
        "3. 可以检查：当后端路由文件出现时 AST/文本中是否包含关键接口路径、是否禁止硬编码敏感字面量、当 `deploy/` 出现时 `.env.example` 无真实密钥、当某阶段 `.done` 出现时对应模块文件存在。\n"
        "4. 只输出 `class TestSpecProgressiveChecks(unittest.TestCase):` 的完整 Python 代码块（可包含辅助函数，但不要重写 import 或 `if __name__`）。\n\n"
        f"项目 ID: {project_id}\n"
        f"关键接口与模型清单:\n{format_inventory_block(spec_inv, 10000)}\n\n"
        f"API_CONTRACT:\n{contract_txt[:8000]}\n"
    )
    try:
        raw, _ = omp_llm.chat_completion([{"role": "user", "content": prompt}], max_tokens=4096, timeout=180)
        extra = extract_code_block(raw, "python")
        # Strip any duplicate import lines or __main__ guards if LLM added them
        extra_lines = []
        for ln in extra.splitlines():
            if ln.startswith(("from __future__", "import unittest", "from pathlib import", "ROOT =")):
                continue
            extra_lines.append(ln)
        candidate = base_code.rstrip() + "\n\n\n" + "\n".join(extra_lines).strip() + "\n\n\nif __name__ == \"__main__\":\n    unittest.main()\n"
        test_path = repo / "tests" / "test_spec_contract.py"
        test_path.write_text(candidate, encoding="utf-8")
        py_compile.compile(str(test_path), doraise=True)
        chk = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_spec_contract", "-v"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if chk.returncode == 0:
            return candidate
    except Exception:
        pass
    return base_code.rstrip() + '\n\n\nif __name__ == "__main__":\n    unittest.main()\n'


def write_gate_files(
    repo: Path,
    project_id: str,
    plan: dict,
    spec_inv: dict,
    contract_txt: str,
    skip_llm: bool,
) -> None:
    run_tests_code = f'''#!/usr/bin/env python3
"""{project_id}/run_tests.py - 唯一自动化门禁入口（只读）。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _python_bin() -> str:
    venv_py = ROOT / ".venv" / "bin" / "python"
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        return str(venv_py)
    return sys.executable


def run_suite(name: str) -> tuple[bool, str]:
    py = _python_bin()
    cmd = [py, "-m", "unittest", f"tests.{{name}}", "-v"]
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, out


def main() -> int:
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--suite":
        suites = [args[1]]
    else:
        suites = ["test_arch", "test_phase_gates", "test_spec_contract"]

    all_ok = True
    for s in suites:
        ok, out = run_suite(s)
        print(f"=== SUITE {{s}} ===")
        print(out.rstrip())
        if not ok:
            all_ok = False

    if all_ok:
        print("RESULT: PASS")
        return 0
    print("RESULT: FAIL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
'''
    (repo / "run_tests.py").write_text(run_tests_code, encoding="utf-8")
    os.chmod(repo / "run_tests.py", 0o755)

    tdir = repo / "tests"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "__init__.py").write_text("", encoding="utf-8")

    test_arch_code = f'''"""Architectural & security invariant checks for {project_id}."""
from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9]{{20,}}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


class TestArch(unittest.TestCase):
    def test_required_docs_and_gitignore(self) -> None:
        self.assertTrue((ROOT / "docs" / "ARCHITECTURE.md").is_file(), "docs/ARCHITECTURE.md missing")
        self.assertTrue((ROOT / "docs" / "API_CONTRACT.md").is_file(), "docs/API_CONTRACT.md missing")
        gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/control/", gi)
        self.assertIn("/report/", gi)
        self.assertIn(".env", gi)

    def test_no_hardcoded_secrets_in_tracked_sources(self) -> None:
        skip_dirs = {{".git", ".venv", "node_modules", "control", "report", "__pycache__", "dist"}}
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            for fn in filenames:
                if not fn.endswith((".py", ".ts", ".tsx", ".js", ".vue", ".json", ".yml", ".yaml", ".env.example")):
                    continue
                p = Path(dirpath) / fn
                if p.name == "test_arch.py":
                    continue
                txt = p.read_text(encoding="utf-8", errors="replace")
                for pat in SECRET_PATTERNS:
                    self.assertIsNone(pat.search(txt), f"secret literal found in {{p}}")


if __name__ == "__main__":
    unittest.main()
'''
    (tdir / "test_arch.py").write_text(test_arch_code, encoding="utf-8")

    test_phase_code = f'''"""Progressive phase-gated verification harness for {project_id}."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestPhaseGates(unittest.TestCase):
    def test_backlog_valid_when_present(self) -> None:
        bp = ROOT / "docs" / "omp-backlog.json"
        if not bp.is_file():
            self.skipTest("omp-backlog.json not yet generated")
        data = json.loads(bp.read_text(encoding="utf-8"))
        items = data.get("items", [])
        self.assertGreater(len(items), 0, "backlog items must be non-empty")
        for it in items:
            self.assertRegex(it["phase"], r"^[0-9]{{2}}[a-z]?-.+")
            for sec in ("目标", "允许改动", "必须遵守", "完成证据", "禁止"):
                self.assertIn(f"# {{sec}}", it["card"])

    def test_completed_phases_have_evidence(self) -> None:
        sdir = ROOT / "report" / "state"
        if not sdir.is_dir():
            return
        for donef in sdir.glob("*.done"):
            pid = donef.stem
            ev = ROOT / "report" / "evidence" / f"{{pid}}.md"
            ev_pass = ROOT / "report" / "evidence" / pid / "PASS.md"
            target = ev if ev.is_file() else ev_pass
            self.assertTrue(target.is_file(), f"missing evidence for {{pid}}")
            txt = target.read_text(encoding="utf-8", errors="replace")
            self.assertGreater(len(txt.strip()), 20, f"empty evidence for {{pid}}")


if __name__ == "__main__":
    unittest.main()
'''
    (tdir / "test_phase_gates.py").write_text(test_phase_code, encoding="utf-8")

    spec_test_code = generate_progressive_spec_tests(repo, project_id, spec_inv, contract_txt, plan, skip_llm)
    (tdir / "test_spec_contract.py").write_text(spec_test_code, encoding="utf-8")


def validate_backlog_items(items: list) -> list[str]:
    errs: list[str] = []
    if not isinstance(items, list) or not items:
        return ["items must be a non-empty list"]
    seen: set[str] = set()
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            errs.append(f"item[{i}] is not an object")
            continue
        ph = str(it.get("phase", "")).strip()
        if not re.match(r"^[0-9]{2}[a-z]?-.+", ph):
            errs.append(f"item[{i}] invalid phase id {ph!r}")
        if ph in seen:
            errs.append(f"duplicate phase {ph}")
        seen.add(ph)
        card = str(it.get("card", ""))
        for sec in ("目标", "允许改动", "必须遵守", "完成证据", "禁止"):
            if not re.search(r"^#+ ?" + sec + r"[ \t]*$", card, re.M):
                errs.append(f"{ph} missing section # {sec}")
        m = re.search(r"^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)", card, re.S | re.M)
        allow_body = (m.group(1) if m else "").strip()
        if not allow_body:
            errs.append(f"{ph} empty 允许改动")
        else:
            import omp_plan_next as _pn
            rest_allow = "\n".join(
                ln for ln in allow_body.splitlines()
                if not _pn.EVIDENCE_LINE_RE.match(ln.strip())
            )
            m_prot = PROTECTED_ALLOW_RE.search(rest_allow) if rest_allow else None
            if m_prot:
                errs.append(f"{ph} 允许改动 touches protected token `{m_prot.group(0)}` (remove it from 允许改动; if a file is named security.py, rename it to auth_utils.py)")
            else:
                rej = omp_backlog.card_rejection(card)
                if rej:
                    errs.append(f"{ph} {rej}")
        it.setdefault("title", ph)
        it.setdefault("notes", "")
        if it.get("depends") is None:
            it["depends"] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        ph = str(it.get("phase", "")).strip()
        for d in it.get("depends", []) or []:
            if d not in seen:
                errs.append(f"{ph} depends on unknown phase {d}")
    return errs


def _deterministic_coverage_gaps(spec_inv: dict, items: list[dict]) -> list[str]:
    corpus = "\n".join(
        f"{it.get('phase', '')}\n{it.get('title', '')}\n{it.get('notes', '')}\n{it.get('card', '')}"
        for it in items
    )
    gaps: list[str] = []
    for ep in spec_inv.get("regex_endpoints", []):
        path = ep.split()[-1] if ep.split() else ep
        stem = path.split("{")[0].rstrip("/") or path
        pat = re.sub(r"\\\{[^}]+\\\}", r"(?:\{[^}]+\}|\.\.\.|[A-Za-z0-9_.-]+)", re.escape(path))
        if path not in corpus and stem not in corpus and not re.search(pat, corpus):
            gaps.append(f"endpoint missing in cards: {ep}")
    return gaps[:20]


def _apply_backlog_patch(items: list[dict], patch: dict) -> list[dict] | None:
    if isinstance(patch.get("items"), list):
        return patch["items"]
    by_phase = {str(it["phase"]): dict(it) for it in items}
    order = [str(it["phase"]) for it in items]
    for rm in patch.get("remove_phases") or []:
        rph = str(rm).strip()
        by_phase.pop(rph, None)
        order = [p for p in order if p != rph]
    for rep in patch.get("replace_cards") or []:
        if isinstance(rep, dict) and rep.get("phase"):
            ph = str(rep["phase"]).strip()
            by_phase[ph] = rep
            if ph not in order:
                order.append(ph)
    for add in patch.get("add_cards") or []:
        if isinstance(add, dict) and add.get("phase"):
            ph = str(add["phase"]).strip()
            by_phase[ph] = add
            if ph not in order:
                order.append(ph)
    merged = [by_phase[p] for p in order if p in by_phase]
    merged.sort(key=lambda x: str(x.get("phase", "")))
    return merged


def audit_and_refine_backlog(
    spec_inv: dict,
    contract_txt: str,
    items: list[dict],
    project_id: str,
    plan: dict,
    skip_llm: bool,
) -> tuple[list[dict], dict]:
    det_gaps = _deterministic_coverage_gaps(spec_inv, items)
    if skip_llm:
        return items, {
            "covered_all": len(det_gaps) == 0,
            "deterministic_gaps": det_gaps,
            "llm_gaps": [],
            "refinement_rounds": 0,
        }

    audit_report: dict = {
        "covered_all": False,
        "deterministic_gaps": det_gaps,
        "llm_gaps": [],
        "scope_risks": [],
        "dependency_issues": [],
        "refinement_rounds": 0,
    }

    for round_idx in range(2):
        det_gaps = _deterministic_coverage_gaps(spec_inv, items)
        summary_cards = [
            {
                "phase": it["phase"],
                "title": it.get("title", ""),
                "depends": it.get("depends", []),
                "card": it.get("card", ""),
            }
            for it in items
        ]
        cards_json = json.dumps(summary_cards, ensure_ascii=False)
        audit_prompt = (
            "你是软件工程 Spec 覆盖率审计专家。请把下面的「全量需求清单」+「API 契约」与「当前阶段卡列表」逐项比对，只输出合法 JSON：\n"
            "{\n"
            '  "covered_all": true或false,\n'
            '  "missing_requirements": ["列出遗漏的接口、数据表/模型、前端视图、部署形态或安全红线"],\n'
            '  "scope_risks": ["指出哪张卡漏列了共享依赖文件(如 config/db/errors/types/router)或单卡过重"],\n'
            '  "dependency_issues": ["指出拓扑依赖顺序不合理之处"]\n'
            "}\n"
            "要求客观严格：只要所有核心模块、接口、模型、UI、部署项、安全约束都有卡覆盖且 `# 允许改动` 合理，就设 covered_all=true。\n\n"
            f"确定性路径预检遗漏: {json.dumps(det_gaps, ensure_ascii=False)}\n"
            f"====== 全量需求清单 ======\n{format_inventory_block(spec_inv, 14000)}\n\n"
            f"====== API 契约 ======\n{contract_txt[:10000]}\n\n"
            f"====== 当前阶段卡 ({len(summary_cards)} 张) ======\n{cards_json[:32000]}\n"
        )
        raw, _ = omp_llm.chat_completion(
            [{"role": "user", "content": audit_prompt}],
            max_tokens=4096,
            timeout=180,
        )
        rep = extract_json_block(raw)
        if not isinstance(rep, dict):
            break

        llm_gaps = [str(x) for x in (rep.get("missing_requirements") or []) if str(x).strip()]
        scope_risks = [str(x) for x in (rep.get("scope_risks") or []) if str(x).strip()]
        dep_issues = [str(x) for x in (rep.get("dependency_issues") or []) if str(x).strip()]
        covered = bool(rep.get("covered_all")) and not det_gaps and not llm_gaps and not dep_issues

        audit_report = {
            "covered_all": covered,
            "deterministic_gaps": det_gaps,
            "llm_gaps": llm_gaps,
            "scope_risks": scope_risks,
            "dependency_issues": dep_issues,
            "refinement_rounds": round_idx,
        }
        if covered or round_idx >= 1:
            break

        refine_prompt = (
            "请根据覆盖率审计结果对 `omp-backlog.json` 进行局部增量修补（只输出合法 JSON 补丁，无需重复未改动的卡）：\n"
            "{\n"
            '  "replace_cards": [{"phase": "...", "title": "...", "notes": "...", "depends": [...], "card": "..."}],\n'
            '  "add_cards": [{"phase": "...", "title": "...", "notes": "...", "depends": [...], "card": "..."}],\n'
            '  "remove_phases": []\n'
            "}\n\n"
            f"审计发现的问题：\n"
            f"- 确定性缺失接口: {json.dumps(det_gaps, ensure_ascii=False)}\n"
            f"- LLM 发现缺失需求: {json.dumps(llm_gaps, ensure_ascii=False)}\n"
            f"- 作用域/伴随文件风险: {json.dumps(scope_risks, ensure_ascii=False)}\n"
            f"- 依赖顺序问题: {json.dumps(dep_issues, ensure_ascii=False)}\n\n"
            "硬性规则：\n"
            "1. 阶段命名 `^[0-9]{2}[a-z]?-.+` 与五段式结构（# 目标/# 允许改动/# 必须遵守/# 完成证据/# 禁止）。\n"
            "2. 严禁在 `# 允许改动` 出现 `run_tests.py`、`tests/`、`docs/`、`control/`、`report/`、`.gitignore`、`security.py`（鉴权文件勿命名为 `security.py`）。\n"
            "3. 若现有某卡过重可拆为两张卡（replace_cards + add_cards 或 remove_phases + add_cards），确保所有 `depends` 闭环。\n\n"
            f"====== 当前阶段卡 ======\n{cards_json[:32000]}\n"
        )
        raw_ref, _ = omp_llm.chat_completion(
            [{"role": "user", "content": refine_prompt}],
            max_tokens=16384,
            timeout=240,
        )
        data_ref = extract_json_block(raw_ref)
        cand = _apply_backlog_patch(items, data_ref) if isinstance(data_ref, dict) else (data_ref if isinstance(data_ref, list) else None)
        cand_errs = validate_backlog_items(cand or [])
        if cand and cand_errs:
            fix_prompt = (
                "你刚才生成的修补后卡片校验失败，错误如下：\n"
                + "\n".join(f"- {e}" for e in cand_errs)
                + "\n\n请只输出修复后的完整合法 JSON `{\"items\": [...]}`（保持简洁，禁止 ``` 代码块）：\n"
                + json.dumps({"items": cand}, ensure_ascii=False)[:28000]
            )
            raw_fix, _ = omp_llm.chat_completion(
                [{"role": "user", "content": fix_prompt}],
                max_tokens=16384,
                timeout=240,
            )
            data_fix = extract_json_block(raw_fix)
            cand2 = data_fix.get("items") if isinstance(data_fix, dict) else (data_fix if isinstance(data_fix, list) else None)
            if cand2 and not validate_backlog_items(cand2):
                cand = cand2
                cand_errs = []
        if cand and not cand_errs:
            items = cand
            audit_report["refinement_rounds"] = round_idx + 1
        else:
            audit_report["refine_error"] = cand_errs or ["empty or unparseable refine patch"]
            break

    return items, audit_report


def generate_backlog(
    spec_text: str,
    spec_inv: dict,
    contract_txt: str,
    project_id: str,
    plan: dict,
    skip_llm: bool,
) -> tuple[dict, dict]:
    if skip_llm:
        items = [
            {
                "phase": "01-core-scaffold",
                "title": f"{project_id} 核心骨架与基础门禁验证",
                "notes": "Auto-factory offline baseline card",
                "depends": [],
                "card": (
                    f"# 目标\n按 docs/ARCHITECTURE.md 为 {project_id} 构建基础模块骨架与健康检查入口。\n\n"
                    "# 允许改动\napp/（新建应用目录与基础入口）\nREADME.md（更新运行说明）\n\n"
                    "# 必须遵守\n- 严格遵循 docs/ARCHITECTURE.md 与 docs/API_CONTRACT.md。\n- 禁止硬编码密钥。\n\n"
                    "# 完成证据\n把真实执行结果写入 report/evidence/01-core-scaffold.md：\n1. 模块文件清单\n2. python3 run_tests.py 完整输出（末行含 RESULT: PASS）\n\n"
                    "# 禁止\n- 禁止修改 run_tests.py、tests/、docs/、control/、.gitignore 或 report/ 下除本卡证据外的任何文件。\n"
                ),
            }
        ]
        _, audit = audit_and_refine_backlog(spec_inv, contract_txt, items, project_id, plan, skip_llm=True)
        return {"items": items}, audit

    complexity = len(spec_inv.get("endpoints", [])) + len(spec_inv.get("modules", [])) + len(spec_inv.get("ui_views", []))
    target_range = "4~10" if complexity <= 12 else "6~14"

    spec_ctx = (
        f"====== 完整架构说明书 ======\n{spec_text}\n"
        if len(spec_text) <= 18000
        else (
            "====== 全文无损需求提取清单（须100%覆盖） ======\n"
            + format_inventory_block(spec_inv, 16000)
            + "\n\n====== 说明书首尾补充 ======\n"
            + _head_tail_spec(spec_text, 10000)
        )
    )

    contract_hint = (
        "请将架构说明书与全量需求清单拆解为严格拓扑有序的无人值守执行卡 DAG JSON：\n"
        '{"items": [{"phase": "01-xxx", "title": "标题", "notes": "阶段说明", "depends": [], "card": "Markdown正文"}]}\n\n'
        "硬性规范（必须100%满足）：\n"
        f"1. 按项目真实复杂度合理拆分为 {target_range} 张阶段卡（不要为了凑数硬塞进过粗的大卡）；phase 命名严格匹配 `^[0-9]{{2}}[a-z]?-.+`。\n"
        "2. 必须覆盖提取清单中的**每一个**模块、接口、数据表、UI 视图、部署形态与安全约束；建议在每张卡 `# 必须遵守` 中明确指出对应的 Spec 要求与契约。\n"
        "3. 每张卡的 `card` 必须严格包含以下五个一级标题：`# 目标`、`# 允许改动`、`# 必须遵守`、`# 完成证据`、`# 禁止`。\n"
        "4. `# 允许改动` 每行列出具体路径（目录或文件），**务必预先包含跨文件联调所需的伴随共享文件**（如路由注册、错误表、公共类型、配置模块、styles），严禁出现 `run_tests.py`、`tests/`、`docs/`、`control/`、`report/`、`.gitignore`、`security.py`（若需鉴权安全模块请命名为 `auth_utils.py` 或 `crypto_utils.py`，切勿命名为 `security.py`）。\n"
        "5. `# 完成证据` 必须要求写入 `report/evidence/<phase>.md` 并包含 `python3 run_tests.py` 末行 `RESULT: PASS`。\n"
        "6. `# 禁止` 必须包含：`禁止修改 run_tests.py、tests/、docs/、control/、.gitignore 或 report/ 下除本卡证据外的任何文件。`\n"
        "7. 每节用精炼条目表达（严禁在 card 内写 ``` 代码块），确保整份 JSON 完整闭合、只输出合法 JSON。\n\n"
        f"项目 ID: {project_id} | 技术栈: {plan.get('stack')} | 端口: {plan.get('port')}\n"
        f"====== 接口契约 ======\n{contract_txt[:14000]}\n\n"
        f"{spec_ctx}\n"
    )
    raw, _ = omp_llm.chat_completion(
        [{"role": "user", "content": contract_hint}],
        max_tokens=16384,
        timeout=300,
    )
    data = extract_json_block(raw)
    items = data.get("items") if isinstance(data, dict) else (data if isinstance(data, list) else None)
    errs = validate_backlog_items(items or [])
    if errs:
        if items is None:
            repair_prompt = (
                "你上一次输出的 JSON 无法解析（可能因过长截断或转义错误）。请精简每张卡正文（禁止 ``` 代码块），"
                "重新输出完整闭合的合法 JSON `{\"items\": [...]}`，保持对全部需求清单的完整覆盖：\n\n"
                f"项目 ID: {project_id} | 端口: {plan.get('port')}\n"
                f"====== 全量需求提取清单 ======\n{format_inventory_block(spec_inv, 14000)}\n"
            )
        else:
            repair_prompt = (
                "你上一次生成的 omp-backlog.json 校验失败，错误如下：\n"
                + "\n".join(f"- {e}" for e in errs)
                + "\n\n修复规则：严禁在 `# 允许改动` 中包含 `run_tests.py`、`tests/`、`docs/`、`control/`、`report/`、`.gitignore`、`security.py`（若卡内有 `security.py`，请改名为 `auth_utils.py`；若包含 `tests/` 或 `run_tests.py`，请从 `# 允许改动` 中删除）。请修复上述全部错误并输出完整合法 JSON（保持原有阶段覆盖度）：\n"
                + raw[:32000]
            )
        raw2, _ = omp_llm.chat_completion(
            [{"role": "user", "content": repair_prompt}],
            max_tokens=16384,
            timeout=240,
        )
        data2 = extract_json_block(raw2)
        items2 = data2.get("items") if isinstance(data2, dict) else (data2 if isinstance(data2, list) else None)
        errs2 = validate_backlog_items(items2 or [])
        if errs2:
            raise RuntimeError(f"backlog validation failed after repair: {errs2}")
        items = items2

    items, audit_report = audit_and_refine_backlog(spec_inv, contract_txt, items, project_id, plan, skip_llm=False)
    return {"items": items}, audit_report


def write_project_env(project_id: str, repo: Path, spec_in_repo: Path, plan: dict) -> Path:
    cfg_path = ORCH_DIR / "configs" / f"{project_id}.env"
    omp_bin = resolve_omp_bin()
    hindsight_api = resolve_hindsight_api()
    content = f"""# OMP Orchestrator - project config: {project_id}
# Auto-generated by omp_factory.py v2.0

# ===== project identity =====
PROJECT_ID="{project_id}"
REPO_DIR="{repo}"
CONTROL_DIR="${{REPO_DIR}}/control"
REPORT_DIR="${{REPO_DIR}}/report"
PORT="{plan['port']}"

# ===== executor =====
OMP_BIN="{omp_bin}"
OMP_TIMEOUT=7200
GATE_TIMEOUT=300

# ===== gate commands =====
EVALS_CMD='cd {repo} && python3 run_tests.py'
GATE_SUMMARY_LINE="RESULT: PASS"
ARCH_GUARD_CMD='cd {repo} && python3 run_tests.py --suite test_arch'
EVIDENCE_CHECK_CMD='test -s "${{REPORT_DIR}}/evidence/${{PHASE_ID}}.md"'

# ===== human approval key =====
OMP_APPROVE_KEY_FILE="{APPROVE_KEY_DEFAULT}"

# ===== diagnosis (OpenAI-compatible LLM) =====
GA_CMD="{HERE}/omp_ga.py"

# ===== planning (deterministic backlog) =====
SPEC_FILE="{spec_in_repo}"
PLAN_CMD="python3 {HERE}/omp_backlog.py"
MAXKB_PLAN_CMD="python3 {HERE}/omp_plan.py"
NEXT_CMD="python3 {HERE}/omp_plan_next.py"
COV_CMD="python3 {HERE}/omp_plan_next.py"
PLAN_CONF_MIN=0.7
PLAN_MAX_FAILS=3
CARDS_FROM_BACKLOG=1

# ---- OMP long-term memory (optional Hindsight, per-project isolated bank) ----
HINDSIGHT_API="{hindsight_api}"
HINDSIGHT_BANK="omp-{project_id}"
"""
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(content, encoding="utf-8")
    return cfg_path


def render_user_units(project_id: str, repo: Path, cfg_path: Path) -> dict[str, str]:
    omp_bin = resolve_omp_bin()
    env_block = (
        f"Environment=HOME={Path.home()}\n"
        f"Environment=PATH={_build_unit_path(omp_bin)}\n"
    )
    log_dir = repo / "report" / "logs"
    units: dict[str, str] = {}

    units[f"omp-runner-{project_id}.service"] = f"""[Unit]
Description=OMP orchestrator runner ({project_id}) - one 15-min cycle
After=network-online.target

[Service]
{env_block}Type=oneshot
WorkingDirectory={ORCH_DIR}
ExecStart=/usr/bin/bash {ORCH_DIR}/run-phases.sh {cfg_path}
StandardOutput=append:{log_dir}/runner.log
StandardError=append:{log_dir}/runner.log
TimeoutStartSec=150min
Nice=5
IOSchedulingClass=best-effort
IOSchedulingPriority=7
"""
    units[f"omp-runner-{project_id}.timer"] = f"""[Unit]
Description=Trigger OMP {project_id} runner every 15 min

[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
"""

    specs = [
        ("selfheal", "5min", "1min", "selfheal.log", f"/usr/bin/python3 {HERE}/omp_selfheal.py {cfg_path}", "10min"),
        ("dispatch", "10min", "2min", "dispatch.log", f"/usr/bin/python3 {HERE}/omp_dispatch.py {cfg_path}", "40min"),
        ("alert", "5min", "2min", "alert.log", f"/usr/bin/python3 {HERE}/omp_alert.py {cfg_path}", "10min"),
        ("memory", "10min", "4min", "memory.log", f"/usr/bin/python3 {HERE}/omp_memory.py {cfg_path} write", "10min"),
        ("status", "2min", "1min", "status.log", f"/usr/bin/python3 {HERE}/omp_status.py {cfg_path}", "5min"),
    ]
    for kind, interval, boot, logfile, exec_cmd, timeout_s in specs:
        units[f"omp-{kind}-{project_id}.service"] = f"""[Unit]
Description=OMP orchestrator {kind} - {project_id}
After=network-online.target

[Service]
{env_block}Type=oneshot
WorkingDirectory={ORCH_DIR}
ExecStart={exec_cmd}
StandardOutput=append:{log_dir}/{logfile}
StandardError=append:{log_dir}/{logfile}
TimeoutStartSec={timeout_s}
"""
        units[f"omp-{kind}-{project_id}.timer"] = f"""[Unit]
Description=Trigger OMP {project_id} {kind} every {interval}

[Timer]
OnBootSec={boot}
OnUnitActiveSec={interval}
Persistent=true

[Install]
WantedBy=timers.target
"""
    return units


def render_system_units(project_id: str, repo: Path, cfg_path: Path, user_name: str | None = None) -> dict[str, str]:
    import getpass
    uname = user_name or os.environ.get("USER") or getpass.getuser()
    base = render_user_units(project_id, repo, cfg_path)
    log_dir = repo / "report" / "logs"
    omp_bin = resolve_omp_bin()
    env_block = (
        f"Environment=HOME={Path.home()}\n"
        f"Environment=PATH={_build_unit_path(omp_bin)}\n"
    )
    base[f"omp-watchdog-{project_id}.service"] = f"""[Unit]
Description=OMP unattended watchdog ({project_id})
After=network-online.target

[Service]
User={uname}
{env_block}Type=oneshot
WorkingDirectory={ORCH_DIR}
ExecStart=/usr/bin/python3 {HERE}/omp_watchdog.py {cfg_path}
StandardOutput=append:{log_dir}/watchdog.log
StandardError=append:{log_dir}/watchdog.log
TimeoutStartSec=10min
"""
    base[f"omp-watchdog-{project_id}.timer"] = f"""[Unit]
Description=OMP watchdog timer for {project_id} (every 5 min)

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
"""
    sys_units: dict[str, str] = {}
    for k, body in base.items():
        if k.endswith(".service") and "\nUser=" not in body:
            body = body.replace("[Service]\n", f"[Service]\nUser={uname}\n", 1)
        sys_units[k] = body
    return sys_units


def ensure_git_safe_directory(repo: Path) -> None:
    repo_str = str(repo.resolve())
    chk = run_cmd(["git", "config", "--global", "--get-all", "safe.directory"], check=False)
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
        st = run_cmd(["git", "status", "--porcelain"], cwd=repo, check=False)
        if "dubious ownership" in (st.stderr or ""):
            need = True
    if need:
        run_cmd(["git", "config", "--global", "--add", "safe.directory", repo_str], check=False)


def run_cmd(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"command failed ({' '.join(cmd)}): {(proc.stdout or '') + (proc.stderr or '')}")
    return proc


def _emit_progress(progress_file: str | None, stage: str, label: str, percent: int, detail: str = "") -> None:
    if not progress_file:
        return
    try:
        p = Path(progress_file)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "stage": stage,
            "label": label,
            "percent": percent,
            "detail": detail,
            "updated_at": int(time.time()),
        }
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def bootstrap_project(
    spec_path: str,
    repo_dir: str,
    project_id: str | None = None,
    port: int | None = None,
    db_name: str | None = None,
    stack: str = "auto",
    dry_run: bool = False,
    no_start: bool = False,
    force: bool = False,
    skip_llm: bool = False,
    progress_file: str | None = None,
) -> dict:
    spec = Path(spec_path).resolve()
    if not spec.is_file():
        raise FileNotFoundError(f"spec_path not found: {spec}")
    spec_text = spec.read_text(encoding="utf-8")

    repo = Path(repo_dir).resolve()
    pid = project_id or slugify_project_id(repo.name)
    if not valid_project_id(pid):
        raise ValueError(f"invalid project_id {pid!r}; must match ^[a-z][a-z0-9-]{{1,31}}$")

    cfg_target = ORCH_DIR / "configs" / f"{pid}.env"
    if cfg_target.exists() and not force and not dry_run:
        raise FileExistsError(f"project config already exists: {cfg_target} (pass --force to overwrite)")

    for existing in (ORCH_DIR / "configs").glob("*.env"):
        if existing.stem == pid:
            continue
        txt = existing.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'^REPO_DIR=["\']?([^"\'\n]+)', txt, re.M)
        if m and Path(m.group(1)).resolve() == repo:
            raise RuntimeError(f"repo_dir {repo} already claimed by {existing.name}")

    result: dict = {
        "ok": False,
        "factory_version": "2.0",
        "project_id": pid,
        "repo_dir": str(repo),
        "spec_path": str(spec),
        "dry_run": dry_run,
        "steps": [],
        "warnings": [],
    }

    _emit_progress(progress_file, "0_extract_inventory", "正在解析说明书需求清单…", 10)
    # Step 0: Lossless full-spec requirement inventory
    spec_inv = extract_spec_inventory(spec_text, pid, skip_llm=skip_llm)
    result["coverage_mode"] = spec_inv["coverage_mode"]
    result["spec_chunks"] = spec_inv["spec_chunks"]
    result["spec_endpoints_count"] = len(spec_inv["endpoints"])
    result["steps"].append({
        "step": "0_extract_inventory",
        "status": "ok",
        "mode": spec_inv["coverage_mode"],
        "chunks": spec_inv["spec_chunks"],
        "endpoints": len(spec_inv["endpoints"]),
        "models": len(spec_inv["data_models"]),
    })

    _emit_progress(progress_file, "1_parse_spec", "正在规划工程蓝图与技术栈…", 25)
    # Step 1: Parse spec + inventory into blueprint
    plan = plan_blueprint(spec_text, spec_inv, pid, stack, port, db_name, skip_llm)
    result["port"] = plan["port"]
    result["db_name"] = plan["db_name"]
    result["stack"] = plan["stack"]
    result["steps"].append({"step": "1_parse_spec", "status": "ok", "stack": plan["stack"], "port": plan["port"]})

    if dry_run:
        contract = generate_api_contract(spec_text, spec_inv, pid, skip_llm=skip_llm, port=plan["port"])
        backlog, audit = generate_backlog(spec_text, spec_inv, contract, pid, plan, skip_llm=skip_llm)
        result["total_cards"] = len(backlog["items"])
        result["first_phase"] = backlog["items"][0]["phase"] if backlog["items"] else ""
        result["phases"] = [it["phase"] for it in backlog["items"]]
        result["coverage_audit"] = audit
        result["steps"].append({
            "step": "2_5_dry_preview",
            "status": "ok",
            "cards": result["total_cards"],
            "covered_all": audit.get("covered_all"),
            "refinement_rounds": audit.get("refinement_rounds"),
        })
        result["ok"] = True
        return result

    _emit_progress(progress_file, "2_scaffold_workspace", "正在初始化仓库骨架与运行环境…", 35)
    # Step 2: Workspace scaffolding & runtime init
    for sub in ("docs", "tests", "control/phases", "control/actions", "control/inbox/pending", "report/state", "report/evidence", "report/logs"):
        (repo / sub).mkdir(parents=True, exist_ok=True)

    spec_in_repo = repo / "docs" / "ARCHITECTURE.md"
    if spec != spec_in_repo.resolve():
        shutil.copy2(spec, spec_in_repo)

    gi_path = repo / ".gitignore"
    gi_required = ["/control/", "/report/", ".env", "secrets/", "__pycache__/", ".venv/", "node_modules/", "*.pyc", ".DS_Store"]
    existing_gi = gi_path.read_text(encoding="utf-8").splitlines() if gi_path.is_file() else []
    for entry in gi_required:
        if entry not in existing_gi:
            existing_gi.append(entry)
    gi_path.write_text("\n".join(existing_gi).rstrip("\n") + "\n", encoding="utf-8")

    readme = repo / "README.md"
    if not readme.is_file():
        readme.write_text(
            f"# {pid}\n\n{plan.get('summary', '')}\n\n- Spec: `docs/ARCHITECTURE.md`\n- Contract: `docs/API_CONTRACT.md`\n- Gate: `python3 run_tests.py`\n",
            encoding="utf-8",
        )

    ensure_git_safe_directory(repo)
    if not (repo / ".git").exists():
        run_cmd(["git", "init"], cwd=repo)
        ensure_git_safe_directory(repo)
    name_chk = run_cmd(["git", "config", "user.name"], cwd=repo, check=False)
    if name_chk.returncode != 0 or not name_chk.stdout.strip():
        run_cmd(["git", "config", "user.name", "OMP Factory"], cwd=repo)
        run_cmd(["git", "config", "user.email", "omp-factory@local"], cwd=repo)

    if plan["stack"] in ("python", "mixed"):
        venv_dir = repo / ".venv"
        if not (venv_dir / "bin" / "python").exists():
            run_cmd([sys.executable, "-m", "venv", str(venv_dir)], cwd=repo)

    admin_key = f"{pid}-" + secrets.token_hex(16)
    extra_envs = _dedup_keep_order(
        [str(x) for x in (plan.get("env_vars") or []) if re.match(r"^[A-Z][A-Z0-9_]{2,}$", str(x))],
        limit=30,
    )
    pg_port = os.environ.get("OMP_PG_PORT", "5432").strip() or "5432"
    env_example = repo / ".env.example"
    if not env_example.is_file():
        lines = ["APP_ENV=development", "APP_HOST=0.0.0.0", f"APP_PORT={plan['port']}", "BOOTSTRAP_ADMIN_KEY=change-me"]
        if plan["needs_pg"]:
            lines.append(f"DATABASE_URL=postgresql://user:pass@127.0.0.1:{pg_port}/{plan['db_name']}")
        existing_keys = {ln.split("=", 1)[0] for ln in lines}
        for ek in extra_envs:
            if ek not in existing_keys:
                lines.append(f"{ek}=change-me")
        env_example.write_text("\n".join(lines) + "\n", encoding="utf-8")

    env_real = repo / ".env"
    if not env_real.is_file():
        lines = ["APP_ENV=development", "APP_HOST=0.0.0.0", f"APP_PORT={plan['port']}", f"BOOTSTRAP_ADMIN_KEY={admin_key}"]
        if plan["needs_pg"]:
            pg_admin = os.environ.get("OMP_PG_ADMIN_URL", "")
            lines.append(f"DATABASE_URL=postgresql://{pid}_app:change-me@127.0.0.1:{pg_port}/{plan['db_name']}")
            if not pg_admin:
                result["warnings"].append(f"needs_pg=True: please ensure PostgreSQL DB '{plan['db_name']}' is initialized or set OMP_PG_ADMIN_URL")
        env_real.write_text("\n".join(lines) + "\n", encoding="utf-8")

    (repo / "report" / "state" / "spec_requirements.json").write_text(
        json.dumps(spec_inv, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (repo / "report" / "state" / "bootstrap_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    result["steps"].append({"step": "2_scaffold_workspace", "status": "ok"})

    _emit_progress(progress_file, "3a_api_contract", "正在生成接口与数据契约 (API_CONTRACT.md)…", 45)
    # Step 3: API Contract + Backlog (so backlog & contract both feed the read-only gate)
    contract_file = repo / "docs" / "API_CONTRACT.md"
    if not contract_file.is_file() or (force and not (repo / "run_tests.py").is_file() and contract_file.stat().st_size < 100):
        contract_txt = generate_api_contract(spec_text, spec_inv, pid, skip_llm, port=plan["port"])
        contract_file.write_text(contract_txt, encoding="utf-8")
    else:
        contract_txt = contract_file.read_text(encoding="utf-8")

    _emit_progress(progress_file, "3b_backlog", "正在拆解阶段任务卡 DAG (omp-backlog.json)…", 65)
    backlog_file = repo / "docs" / "omp-backlog.json"
    backlog, audit = generate_backlog(spec_text, spec_inv, contract_txt, pid, plan, skip_llm)
    backlog_file.write_text(json.dumps(backlog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    omp_backlog.load_items(str(backlog_file))
    (repo / "report" / "state" / "backlog_coverage.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    result["coverage_audit"] = audit
    if not audit.get("covered_all"):
        result["warnings"].append(
            f"coverage_audit reported remaining gaps after {audit.get('refinement_rounds', 0)} refinements: "
            f"{audit.get('llm_gaps') or audit.get('deterministic_gaps')}"
        )

    _emit_progress(progress_file, "4_gate_and_commit", "正在生成测试门禁并提交基线…", 85)
    # Step 4: Read-only gate (arch + phase_gates + progressive spec contract) + git baseline commit
    write_gate_files(repo, pid, plan, spec_inv, contract_txt, skip_llm)
    gate_proc = run_cmd([sys.executable, "run_tests.py"], cwd=repo, check=False)
    if gate_proc.returncode != 0 or "RESULT: PASS" not in gate_proc.stdout:
        raise RuntimeError(f"baseline gate failed:\n{gate_proc.stdout}\n{gate_proc.stderr}")
    result["steps"].append({"step": "3_contract_and_gate", "status": "ok"})

    run_cmd(["git", "add", "-A"], cwd=repo)
    st_out = run_cmd(["git", "status", "--porcelain"], cwd=repo).stdout.strip()
    if st_out:
        run_cmd(["git", "commit", "-m", "chore: bootstrap architecture, spec gate baseline, and omp-backlog"], cwd=repo)
    dirty_after = run_cmd(["git", "status", "--porcelain"], cwd=repo).stdout.strip()
    if dirty_after:
        raise RuntimeError(f"worktree still dirty after bootstrap commit:\n{dirty_after}")

    result["total_cards"] = len(backlog["items"])
    result["first_phase"] = backlog["items"][0]["phase"] if backlog["items"] else ""
    result["phases"] = [it["phase"] for it in backlog["items"]]
    result["steps"].append({"step": "4_backlog_and_commit", "status": "ok", "cards": result["total_cards"]})

    _emit_progress(progress_file, "5_register_and_start", "正在注册定时器并启动首轮执行…", 94)
    # Step 5: Orchestrator config + user-level systemd + dry-run + start
    cfg_path = write_project_env(pid, repo, spec_in_repo, plan)
    result["config_path"] = str(cfg_path)

    approve_key = os.environ.get("OMP_APPROVE_KEY_FILE") or os.path.expanduser("~/.omp-approve.key")
    omp_sign.key_bytes({"OMP_APPROVE_KEY_FILE": approve_key})

    (repo / "report" / "logs").mkdir(parents=True, exist_ok=True)
    units = render_user_units(pid, repo, cfg_path)
    sys_units = render_system_units(pid, repo, cfg_path)
    user_sd = Path.home() / ".config" / "systemd" / "user"
    arch_sd = ORCH_DIR / "systemd-user" / pid
    sys_sd = ORCH_DIR / "systemd"
    user_sd.mkdir(parents=True, exist_ok=True)
    arch_sd.mkdir(parents=True, exist_ok=True)
    sys_sd.mkdir(parents=True, exist_ok=True)
    for uname, ubody in units.items():
        (user_sd / uname).write_text(ubody, encoding="utf-8")
        (arch_sd / uname).write_text(ubody, encoding="utf-8")
    for sname, sbody in sys_units.items():
        (sys_sd / sname).write_text(sbody, encoding="utf-8")

    bash_bin = "/bin/bash" if Path("/bin/bash").is_file() else "bash"
    dry_proc = run_cmd([bash_bin, str(ORCH_DIR / "run-phases.sh"), str(cfg_path), "--dry"], cwd=ORCH_DIR, check=False)
    if dry_proc.returncode != 0:
        raise RuntimeError(f"runner --dry failed:\n{dry_proc.stdout}\n{dry_proc.stderr}")

    started = False
    systemd_mode = "skipped" if no_start else "none"
    timers = [f"omp-{k}-{pid}.timer" for k in ("runner", "selfheal", "dispatch", "alert", "memory", "status")]
    sys_timers = timers + [f"omp-watchdog-{pid}.timer"]
    install_cmd = (
        f"sudo {bash_bin} {ORCH_DIR}/install-units.sh && "
        f"sudo systemctl enable --now {' '.join(sys_timers)} && "
        f"sudo systemctl start --no-block omp-runner-{pid}.service"
    )
    if not no_start:
        ubus = run_cmd(["systemctl", "--user", "status"], check=False)
        if ubus.returncode == 0:
            run_cmd(["systemctl", "--user", "daemon-reload"], check=False)
            ok_enable = True
            for t in timers:
                ep = run_cmd(["systemctl", "--user", "enable", "--now", t], check=False)
                if ep.returncode != 0:
                    ok_enable = False
            sp = run_cmd(["systemctl", "--user", "start", "--no-block", f"omp-runner-{pid}.service"], check=False)
            started = ok_enable and (sp.returncode == 0)
            systemd_mode = "user" if started else "user-partial"
        else:
            sudo_ok = run_cmd(["sudo", "-n", "true"], check=False)
            if sudo_ok.returncode == 0 and (ORCH_DIR / "install-units.sh").is_file():
                inst = run_cmd(["sudo", "-n", bash_bin, str(ORCH_DIR / "install-units.sh")], cwd=ORCH_DIR, check=False)
                if inst.returncode == 0:
                    ok_enable = True
                    for t in sys_timers:
                        ep = run_cmd(["sudo", "-n", "systemctl", "enable", "--now", t], check=False)
                        if ep.returncode != 0:
                            ok_enable = False
                    sp = run_cmd(["sudo", "-n", "systemctl", "start", "--no-block", f"omp-runner-{pid}.service"], check=False)
                    started = ok_enable and (sp.returncode == 0)
                    systemd_mode = "system" if started else "system-partial"
                else:
                    systemd_mode = "system-pending-sudo"
            else:
                systemd_mode = "system-pending-sudo"
        if not started:
            result["systemd_install_cmd"] = install_cmd
            result["warnings"].append(
                f"systemd timers not started automatically ({systemd_mode}); run: {install_cmd}"
            )
        if omp_alert:
            try:
                omp_alert.push_factory(
                    {"PROJECT_ID": pid, "REPO_DIR": str(repo), "REPORT_DIR": str(repo / "report")},
                    result["total_cards"],
                    result["first_phase"],
                )
            except Exception as e:
                result["warnings"].append(f"factory alert skipped: {e}")

    result["steps"].append({
        "step": "5_register_and_start",
        "status": "ok",
        "started": started,
        "systemd_mode": systemd_mode,
    })
    _emit_progress(progress_file, "done", "建仓完成", 100)
    result["ok"] = True
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="OMP Auto-Factory v2.0 0->1 project bootstrapper")
    ap.add_argument("--spec", required=True, help="Path to architecture specification Markdown")
    ap.add_argument("--repo", required=True, help="Target repository directory")
    ap.add_argument("--project-id", default=None, help="Project ID (lowercase [a-z0-9-])")
    ap.add_argument("--port", type=int, default=None, help="Preferred service port")
    ap.add_argument("--db-name", default=None, help="Optional PostgreSQL database name")
    ap.add_argument("--stack", default="auto", choices=["auto", "python", "node", "mixed"])
    ap.add_argument("--dry-run", action="store_true", help="Plan and validate without writing target repo/systemd")
    ap.add_argument("--no-start", action="store_true", help="Scaffold & register without enabling timers")
    ap.add_argument("--force", action="store_true", help="Allow overwriting existing project config")
    ap.add_argument("--skip-llm", action="store_true", help="Skip :8317 LLM calls (offline deterministic test)")
    ap.add_argument("--progress-file", default=None, help="Optional JSON progress output path")
    ap.add_argument("--json", action="store_true", help="Print JSON summary")
    args = ap.parse_args()

    try:
        res = bootstrap_project(
            spec_path=args.spec,
            repo_dir=args.repo,
            project_id=args.project_id,
            port=args.port,
            db_name=args.db_name,
            stack=args.stack,
            dry_run=args.dry_run,
            no_start=args.no_start,
            force=args.force,
            skip_llm=args.skip_llm,
            progress_file=args.progress_file,
        )
    except Exception as exc:
        _emit_progress(args.progress_file, "failed", f"建仓失败: {exc}", 100, str(exc))
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            return 1
        raise
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"FACTORY-OK v={res['factory_version']} project={res['project_id']} "
            f"mode={res.get('coverage_mode')} chunks={res.get('spec_chunks')} "
            f"cards={res.get('total_cards')} dry={res['dry_run']}"
        )
        for w in res.get("warnings", []):
            print(f"WARN: {w}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
