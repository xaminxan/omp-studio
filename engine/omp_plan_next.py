#!/usr/bin/env python3
"""OMP spec-continuation planner: the task book is NOT finished when the backlog
is. `omp_backlog.py` says DONE when every card it was given has `.done`; for a
roadmap ("每步独立可验收") that means the last *written* card passed, not that
the specification landed.

Usage: omp_plan_next.py <config.env> [--dry]          propose the next cards
       omp_plan_next.py <config.env> --check-coverage   deterministic audit only (no LLM)

Contract (same file mailbox the runner already reads):
  - draft  -> writes .plan-last.json (next_phase/card_md/_raw) + state/drafts/,
             the runner promotes it into control/phases/ exactly like a backlog card
  - done   -> writes .planner-claim-done; only the runner writes .complete, and
             only after spec_verified (fresh audit + gate) agrees
  - reject -> appends the offending card to docs/omp-backlog.json#_rejected so the
             next LLM round sees why the previous answer was refused (no card is
             executed: everything re-enters through validate_card in the runner)

What the LLM is given, and what it is NOT allowed to decide:
  * the full SPEC_FILE in chunks, every chunk needing at least one deliverable
    (head-truncating a 1000-line spec hides exactly the acceptance sections), plus
    leftover spec items from <REPORT_DIR>/state/spec-coverage.json (check-coverage),
  * the list of already-done card phases/titles so it continues instead of repeating,
  * the card grammar (five sections, five-part NO list, `^[0-9]{2}[a-z]?-` id).
Guardrails (python, not prompt): 允许改动 may not name run_tests.py / tests/ /
control/ / report/ / .gitignore / docs/, id must not collide with a done or live
card, depends must be closed over done∪pending backlog items.
"""
from __future__ import annotations
import datetime
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import omp_llm

SECTIONS = ("目标", "允许改动", "必须遵守", "完成证据", "禁止")
ID_RE = re.compile(r"^[0-9]{2}[a-z]?-.+")
CHUNK = 14000
MAX_SPEC_CHARS = 120000
BINARY_EXT_PATH = re.compile(r"^(?:android|ios|web|linux|macos|windows|build)/")
FORBIDDEN_TOKENS = ("run_tests.py", "tests/", "control/", "report/", ".gitignore", "docs/", "security.py")
# 证据落点只有一个口径,和 runner 的 EVIDENCE_CHECK_CMD(`test -s report/evidence/<id>.md`)
# 一致:把 report/evidence/<id>.md 作为**独立一行**写进「允许改动」表示"本卡只产出证据",
# runner 的 allow_violations 靠它放行。写带括注("(新建证据)")= 自相矛盾(证据是运行产物),
# 写成别的 report/ 路径 = 越权。三个校验点(规划器/backlog/runner)都必须用这一条规则。
EVIDENCE_LINE_RE = re.compile(r"^-?\s*`?report/evidence/[\w.-]+\.md`?\s*$")

CARD_RULES = """
## 阶段卡写作规则（违反任一条都会被静态校验拒绝）
1. 五段式 Markdown，标题严格为 `# 目标`、`# 允许改动`、`# 必须遵守`、`# 完成证据`、`# 禁止`。
2. `# 允许改动` 逐条列出仓库相对路径并注明新建/修改；不得出现 tests/、run_tests.py、
   control/、report/、docs/、.gitignore、security.py —— 门禁与状态目录只读。
   **纯取证卡照样要有一段非空清单,且只有一行**：`- report/evidence/<phase>.md`
   （原样这一行,不许加"(新建)"、不许加任何说明）。证据文件由 `# 完成证据` 里的命令
   生成（`> report/evidence/<phase>.md`）；其余任何 report/ 路径都仍判越权。
3. `# 完成证据` 必须是**本轮可执行**的命令与预期输出（`python3 run_tests.py 2>&1 | tail -1`
   -> `RESULT: PASS`），不许写「人工确认」。至少包含一条覆盖本卡核心行为的测试/脚本命令。
4. `# 禁止` 用五件套口径写：禁止改门禁、禁止改测试断言、禁止伪造绿灯、禁止越权改白名单外文件、
   禁止顺手提交与本卡无关的改动；并按需补本卡专属的"不许伪造/不许复制第二份实现"条目。
5. 每张卡必须能在一次 OMP 会话内独立完成并通过门禁（单卡过大就拆成两张，编号连续）。
6. 依赖只能引用「已完成卡」或「本次一起产出卡」的 phase id。
7. 「新建」只用于仓库里**确实不存在**的文件,「修改」只用于确实存在的文件——校验器拿真仓库核,
   写反了整批卡被拒。交付给**既有工厂/实现补数据**不是新建代码:先确认它没有,有就写成修改补缺。
"""

CONTRACT = """
只输出一个合法 JSON 对象（不要代码围栏外的解释）：
{
  "status": "cards" | "done",
  "cards": [
    {"phase": "43-xxx", "title": "...", "depends": ["42-p6-web-docs"], "card": "完整五段式 Markdown"}
  ],
  "reason": "status=done 时：逐条说明说明书里哪些能力已经由 done 卡覆盖、哪些是非目标；"
            "status=cards 时：说明这几张卡对应说明书哪几节",
  "covered": {"<说明书章节标题原文>": ["<已由 done 卡交付的路径或路由，逐字抄自说明书该节>"]}
}
`covered` 是你替**已经交付**的说明书条目做的声明，只在 status=cards 时用于销账：
门禁只认「说明书条目里的路径/路由 token」，逐字抄；不许抄标题充数，不许把负向断言
（「零命中」「不存在」）当交付，不许把一个路径同时挂给多个条目。没把握的条目就别写。
"""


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


def spec_chunks(text: str, limit: int = MAX_SPEC_CHARS) -> list[str]:
    """按标题切段再拼包：整份说明书必须全部进入提示词，绝不用 head-truncate——
    被截掉的往往正是待验收的章节。超过 limit 时按比例保留每段的前部并标注省略量。"""
    if len(text) <= limit:
        return [text]
    parts = re.split(r"(?m)^(?=#{1,3} )", text)
    keep = max(200, limit // max(1, len(parts)) - 40)
    return [p if len(p) <= keep else p[:keep] + "\n…（本节共 %d 字符，此处省略 %d 字符）" % (len(p), len(p) - keep)
            for p in parts]


def card_paths_error(card_text: str) -> str | None:
    m = re.search(r"^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)", card_text or "", re.S | re.M)
    sec = (m.group(1) if m else "").strip()
    if not sec:
        return "允许改动 empty"
    # 证据只要求在「完成证据」里写出来,不是改动:写成「- report/evidence/x.md(新建证据)」
    # 之类会被误判越权(真发下去,runner 的 allow_violations 也只看真改动的文件)。
    hits = []
    for line in sec.splitlines():
        if EVIDENCE_LINE_RE.match(line.strip()):
            continue  # 纯证据落点:融进 runner 的 READ_ONLY_ALLOW
        if "report/evidence/" in line:
            # 证据是运行产物,写成"新建/修改"就自相矛盾;带说明的路径 runner 也不认
            hits.append("report/evidence/ 那一行必须原样写成 `- report/evidence/<id>.md`,"
                        "不带任何括注或说明")
        hits += [t for t in FORBIDDEN_TOKENS if t in line]
    if not hits:
        return None
    return ("允许改动 touches read-only path %s — 纯取证卡只写一行 "
            "`- report/evidence/<id>.md`,证据由「完成证据」里的命令生成" % ",".join(sorted(set(hits))))


def allow_map(card_text: str) -> list[tuple[str, str, bool]]:
    """允许改动 -> [(path, declared new/existing word, code_or_result_only)].

    `声明` 是模型写的意图;它只是**待核对**的声明,不是事实——tianjige 上模型给已经
    存在的 mcp_service.py(63KB,两次 done 卡的成果)开了一张「新建」卡,真发下去,
    执行代理要么覆盖既有实现,要么交付一张什么都没做的卡。
    """
    m = re.search(r"^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)", card_text or "", re.S | re.M)
    out = []
    for line in (m.group(1) if m else "").splitlines():
        line = line.strip().lstrip("-*+ ").strip()
        if not line:
            continue
        # "cd repo && python3 x.py(修改)" 这类行,路径是其中**最长的**带扩展名/斜杠 token:
        # 只取第一个非空白词会把 "cd" 当成路径,存在性核对就永远是通过的。
        cands = [g.strip("`'\"=") for m in
                 re.finditer(r"`([^`]+)`|(?<![^\s`(（,，:：])(?:[^\s`(（,，:：]+)", line)
                 for g in ([m.group(1)] if m.group(1) else [m.group(0)])]
        cands = [c for c in cands if c not in ("cd", "&&", "|") and ("/" in c or "." in c)]
        if not cands:
            continue
        # 绝对路径优先(跨仓行只读,存在性由本仓核对无意义),否则取最长 token
        if EVIDENCE_LINE_RE.match(line.strip()):
            continue  # 证据产出,不是改动:不做存在性核对
        tok = next((c for c in cands if c.startswith("/")), max(cands, key=len))
        path = tok.strip("/")
        if "/" not in path and "." not in path:
            continue  # 目录或说明性文字,不判断
        after = re.sub(r"^.*" + re.escape(tok) + r".?\s*", "", line).strip("` \t")
        word = after.split("）")[0].split(")")[0] if after.startswith(("（", "(")) else after
        out.append((path, word.strip(), "仅" in line or "只读" in line))
    return out


def exists_conflict(card_text: str, repo: str) -> str | None:
    """A card must not claim "新建" for a file that is already there, nor "修改" for one
    that is not. Either mistake makes the card a no-op that still passes its gate, or
    wipes work a done card delivered. Absolute paths (another repo) only get a warning:
    that work is out of this runner's scope, not silently checkable."""
    for path, word, _ in allow_map(card_text):
        if os.path.isabs(path):
            print("PLAN-NEXT-WARN 允许改动 跨仓绝对路径 %s: 不在本仓,存在性未核" % path)
            continue
        if BINARY_EXT_PATH.match(path):
            # Flutter/前端产物是一整个目录(android/、ios/、web/),按单个文件核存在性只会误拒
            path = path.split("/")[0]
        full = os.path.join(repo, path)
        exists = os.path.exists(full)
        if "新建" in word and exists:
            return "%s already exists — a 新建 card would overwrite work a done card delivered" % path
        if ("修改" in word or "变更" in word) and not exists:
            return "%s is declared 修改 but does not exist" % path
    return None


def validate_card(phase: str, card_text: str, known_ids: set[str], repo: str = "",
                  batch_ids: set[str] | None = None) -> str | None:
    """`batch_ids` = 同一轮里所有合法 id（LLM 给的与已存在的）。它们是被拆掉的父卡
    预留的编号（08 留着给 08a/08b/08c），不是冲突，所以只在已知卡里查重。"""
    if not ID_RE.match(phase or ""):
        return "phase id must match ^[0-9]{2}[a-z]?-.+"
    if phase in known_ids:
        return "phase id %s already exists" % phase
    for sec in SECTIONS:
        if not re.search(r"^#+ ?" + sec + r"[ \t]*$", card_text or "", re.M):
            return "missing section %s" % sec
    err = card_paths_error(card_text)
    return err if err or not repo else exists_conflict(card_text, repo)


def _is_command(line: str) -> bool:
    """命令行(完成证据里那种)不是散文:它前后的相邻段落不该被并成一条条目。
    2026-11-26 一张纯取证卡就是靠"完成证据"的行被并成段落才被规划的——
    交付早已落地,规划器却看着一个"未映射条目"再造一遍一模一样的卡。"""
    t = line.strip().lstrip("$> ")
    return t.startswith(("cd ", "python3 ", "python ", "pytest ", "bash ", "sh ",
                         "git ", "cat ", "grep ", "make ", "npm ", "pnpm ", "uv ",
                         "./")) or ("&&" in t and " " in t)


def spec_items(spec: str) -> list[dict]:
    """Heading -> body, every non-empty body is one auditable item. Deterministic:
    no LLM, so "covered" can never be talked into existence."""
    out, sec, cur = [], "", None
    broke = True
    for line in spec.splitlines():
        if re.match(r"^#{1,4} ", line):
            sec = line.lstrip("# ").strip()
            cur = None
            continue
        bullets = cur is not None and cur.get("bullet")
        if not line.strip():
            # 空行结束普通段落;列表里的空行只是排版(说明书里"完成证据"清单就靠它分段),
            # 在这里切开会把同一条能力的命令和它的代码块拆成两个只能各自审计的条目。
            if not bullets:
                cur = None
                broke = True
            continue
        first = line.lstrip().startswith(("- ", "* ", "\u2022 "))
        cmd = _is_command(line) or line.lstrip().startswith(("```", "  ", "\t"))
        if cur is None or first or (cmd and not cur.get("cmd")) or (broke and cmd):
            cur = {"section": sec or "(前言)", "text": line.strip(), "bullet": first,
                   "cmd": cmd, "lead": broke}
            broke = False
            out.append(cur)
        elif cmd or cur.get("cmd"):
            # 命令块:命令行 + 它的续行/预期输出并成一条(判据和路径必须在一起)
            cur["text"] = (cur["text"] + "\n" + line.rstrip()).strip()
            cur["cmd"] = cur["cmd"] or cmd
        else:
            # 散文续行(软换行)属于同一段;空行之后才另起一段
            cur["text"] = (cur["text"] + "\n" + line.rstrip()).strip()
    # A bullet is one capability (R1/R2/R3 were three colspan bullets under one
    # heading until this split: collapsing them made every anchor cover all three).
    # 最小单位是**段落**,不是行:说明书里「完成证据:」后紧跟的一段命令行被渲染成
    # 两行("cd … && python3 mcp_service.py --selftest" + "  # exit 0(字段级自测)"),
    # 按行切就把同一个命令拆成"有路径没判据"和"有判据没路径"两半,两半都永远审计不成。
    # 所以续行并进当前条目,只有列表项、代码块围栏和标题才另起一条。
    # 碎段滤除按"已积累的长度"判,不按单条长度:导语往往一个句号就讲完,而它证明的是
    # 不许另起一条(见 TestSpecItemBoundaries)。只按"≥40 字"筛会把一节开头的导语当成
    # 独立条目,再把真正的那条记成未覆盖。
    kept = set()
    acc = {}
    for i, it in enumerate(out):
        acc[it["section"]] = acc.get(it["section"], 0) + len(it["text"])
        # 空行之前就结束的段落长度已定:够 40 字才留;紧贴着下文的短句是导语,并进下一段。
        nxt = out[i + 1] if i + 1 < len(out) else None
        ends = nxt is None or nxt.get("lead") or nxt["section"] != it["section"]
        if ends and acc[it["section"]] >= 40:
            kept.add(id(it))
            acc[it["section"]] = 0
    items = [it for it in out if id(it) in kept]
    # 同一段文字会被并进多次(每次都是同一对象),保留解析顺序去重。
    seen, uniq = set(), []
    for it in items:
        if id(it) not in seen:
            seen.add(id(it))
            uniq.append(it)
    return uniq


# 章节标题里出现这些词就不是"待交付能力"，而是背景/边界/已落地记录/非目标。
SECTION_ONLY = ("背景", "前言", "禁止", "非目标", "边界", "风险", "术语", "参考", "附录",
                "目录", "示意", "验收总纲", "初始骨架", "执行域", "决策", "现状", "修订记录")
LANDED_RE = re.compile(r"已落地|已完成|已修|已删除|已迁移")


def section_only(item: dict) -> bool:
    """背景/禁止/已落地记录 等章节不是待交付能力:审计它们只会伪造未覆盖条目(或伪造覆盖)。

    关键字只在章节主题里匹配,不看括注:"R2 MCP 服务壳(tianjige-mcp 内新增)"含"新增"二字,
    整标题匹配会把它当成背景扔掉——被扔掉的条目永远不会被审计,正是最安全的假绿。
    """
    head = re.split(r"[（(：:]", re.sub(r"[`*]", "", item["section"]))[0].strip()
    for kw in SECTION_ONLY:
        # 短词("背景""现状")按包含匹配;长词("初始骨架""执行域")只在主题**开头**才算,
        # 免得"已落地前的执行域说明"这类含字标题被误杀。
        if (len(kw) <= 3 and kw in head) or (len(kw) > 3 and head.startswith(kw)):
            return True
        # "X（OMP 执行域）"这类括注本身就是章节定性;括注在开头("初始骨架（GA…）")不算,
        # 那句往往是"这张卡的范围"而不是"不用审计"。
        note = re.search(r"[（(]([^）)]*)[）)]", item["section"])
        if note and kw in note.group(1):
            return True
    # 标题自带已交付标记,或正文开头一句就是"已落地 2026-11-24,commits …"的记录条目
    landed = r"^[ \t>\-*]*[^\n]{0,40}已(?:落地|交付|完成)"
    return bool(LANDED_RE.search(item["section"]) or re.search(landed, item["text"], re.M))


BARE_FILE_RE = re.compile(r"^[\w-]+(?:\.[\w-]+)*\.[A-Za-z][\w]{0,5}$")
def path_anchor(tok: str) -> bool:
    return "/" in tok or "." in tok.split("/")[-1]


def file_anchor(tok: str) -> bool:
    """说明书里裸写的文件:文件名带扩展名,不是模块点号链也不是调用表达式。"""
    if "/" in tok:
        return True
    if not BARE_FILE_RE.match(tok):
        return False
    return tok.rsplit(".", 1)[1].lower() in (
        "py", "json", "txt", "md", "sh", "yml", "yaml", "toml", "env", "cfg",
        "ini", "js", "ts", "vue", "sql", "lock", "html")


# 负向断言(「输出必须零命中」「不存在」「为空」「无差异」)证明的是能力**不存在**,
# 拿它算覆盖会把搬迁卡记成交付卡。完成证据里这些行一律不进覆盖池。
NEG_RE = re.compile(r"零命中|必须为空|不存在|无差异|无输出|no hits|is empty")


DIRECT_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+(?:[\w-]+))(?![\w/])")


def anchors(item: dict) -> list[str]:
    """Positive proof only: a backticked *path/route* token of this item, written in a
    done card's 完成证据. The section title is deliberately NOT an anchor — a heading
    covers several capabilities, so "MCP 服务壳" in one card's evidence would mark
    R2, R3 and R1's finder line covered at once (that is how tianjige showed
    3/3 green with zero done cards backing R2/R3)."""
    out = []
    # 说明书不一定用反引号圈路径("mcp_registry.json 声明 transport: remote"就是裸写的);
    # 只认带目录的裸路径,免得把 "span.suanpan" 这种属性串当成文件。
    # 裸写的**文件名**同样算("新增文件仅限：mcp_service.py、mcp_registry.json" 就是裸文件名,
    # 只认带目录的裸路径会让这一条永远没有锚点 = 永远审计不成)。
    # 认得出的是:路径段 ≥1 且末段带扩展名的文件,以及 a/b 形式的路径。
    # 不认:模块点号("limbs.registry.all_specs()")、环境变量、代码标识符。
    for t in DIRECT_PATH.findall(item["text"]):
        if not t.startswith(("http", "www.")) and t not in out:
            out.append(t)
    for t in re.findall(r"`([^`]{3,60})`", item["text"]):
        t = t.lstrip("./").strip()
        if len(t) < 4 or t.startswith("-"):
            continue
        # "python3 mcp_service.py --selftest" 里的路径照样是可审计的交付点
        if any(part.strip("'\"=<>") == t for part in t.split()) and t not in out:
            out.append(t)
        elif " " not in t and path_anchor(t) and t not in out:
            out.append(t)
    # 裸文件名(无目录)也要认:说明书常写「新增文件仅限：a.py、b.json」
    for t in re.findall(r"(?<![\w/.-])([\w-]+(?:\.[\w-]+)*\.[A-Za-z]{1,6})(?![\w/.])",
                        item["text"]):
        if file_anchor(t) and not t.startswith(("http", "www.")) and t not in out:
            out.append(t)
    return out


def _same_section(claim_key: str, item: dict) -> bool:
    """`covered` 的键是章节标识("R2"/"R3 远端源"),汇总行是 "- R3 远端源: 正文…" 带正文。"""
    key = re.sub(r"\s+", "", str(claim_key).strip())
    sec = re.sub(r"\s+", "", re.sub(r"[`*]", "", item["section"]))
    return len(key) >= 2 and (sec.startswith(key) or key.startswith(sec))


def claims_section(claim: dict, item: dict) -> list[str]:
    """Which of a `covered` claim's paths really belong to this spec item.

    A claim is prose; the item is the only authority on what its paths are. Only
    tokens the item itself carries count, so the model cannot invent a path, reuse
    one path for several sections, or claim a capability the spec never names.
    """
    if not isinstance(claim, dict):
        return []
    want = " ".join(item["anchors"])
    out = []
    for v in claim.values():
        for tok in (v if isinstance(v, list) else [v]):
            tok = str(tok).strip()
            if len(tok) >= 4 and tok in want and tok not in out:
                out.append(tok)
    return out


def apply_claims(cov: dict, claim: dict, done_ids: set[str]) -> dict:
    """Fold the planner's `covered` claims into a coverage report.

    Ledger rows are never edited in place: the fresh audit stays as computed, and
    the claimed row carries `claimed_by` = "planner" so a reader can always tell a
    mechanical proof (done card evidence) from an LLM assertion about *older* work.
    Skipped categories (背景/禁止/已落地) are never resurrected by a claim.
    """
    applied = 0
    if not isinstance(claim, dict):
        claim = {}
    # 同一章节常拆成多行(导语 + 条目)。claim 按**章节**给,所以同节所有行的锚点合起来比,
    # 再按命中的行分别销账:模型给的是"这一节交付了这些路径",行归属由说明书决定。
    rows = [x for x in cov["items"] if not x["cards"] and x["anchors"]]
    groups: dict[int, list[dict]] = {}
    for x in rows:
        for idx, k in enumerate(claim):
            if _same_section(k, x):
                groups.setdefault(idx, []).append(x)
                break
    for idx, k in enumerate(claim):
        grp = groups.get(idx) or []
        if not grp:
            continue
        merged = {"anchors": [a for x in grp for a in x["anchors"]]}
        hits = claims_section({k: claim[k]}, merged)
        if not hits:
            continue
        for x in grp:
            mine = [a for a in x["anchors"] if a in hits]
            if mine:
                x["cards"] = ["@planner"] + sorted(done_ids)
                x["claimed_by"] = "planner"
                x["claimed_anchors"] = mine
                applied += 1
    if applied:
        cov["covered"] = sum(1 for x in cov["items"] if x["cards"])
        cov["uncovered"] = cov["total"] - cov["covered"]
        cov["ratio"] = round(cov["covered"] / cov["total"], 3) if cov["total"] else 1.0
        # gate 的假绿防线是 spec_items_total:只有 check_coverage 能用**说明书原文**自证它,
        # claim 没有原文,就不许在这里点 verified(否则规划器自己给自己发绿灯)。
        if "spec_items_total" in cov:
            # 只在"可审计条目全部覆盖"时才算交付完:但 unanchored 必须为 0,否则说明书里有
            # 东西**从没被审计过**,交付完的话就不可信。
            cov["verified"] = (cov["uncovered"] == 0 and cov["spec_items_total"] > 0
                               and not cov.get("unanchored_items"))
    cov["planner_claims_applied"] = applied
    return cov


def evidence_section(card: str) -> str:
    m = re.search(r"^#+ ?完成证据[ \t]*\n(.*?)(?=^#+ |\Z)", card, re.S | re.M)
    body = m.group(1) if m else ""
    return "\n".join(l for l in body.splitlines() if not NEG_RE.search(l))


def coverage(spec: str, cards: list[tuple[str, str]]) -> dict:
    items, skipped = [], []
    for it in spec_items(spec):
        if section_only(it):
            skipped.append(it["section"])
            continue
        an = anchors(it)
        hit = [ph for ph, ct in cards if any(x in ct for x in an)]
        row = {"section": it["section"], "text": it["text"][:300],
               "anchors": an[:8], "cards": hit}
        if not an:
            # 没有路径/路由条目 = 无法用证据判定的规格。它既不能算覆盖(没人交付),
            # 也不能算未覆盖(卡永远证不了),所以单独计数并写进账本让人看。
            skipped.append(it["section"][:80])
            row["unanchored"] = True
        items.append(row)
    covered = [x for x in items if x["cards"]]
    return {"items": items, "total": len(items), "covered": len(covered),
            "uncovered": len(items) - len(covered),
            "skipped_sections": skipped,
            "ratio": round(len(covered) / len(items), 3) if items else 1.0}


def check_coverage(cfg: dict, repo: str, sdir: str, backlog_path: str) -> int:
    spec_path = cfg.get("SPEC_FILE", "")
    if not spec_path or not os.path.exists(spec_path):
        print("COVERAGE: MISSING  SPEC_FILE unreadable (%s)" % spec_path)
        return 1
    # 说明书条目能"被覆盖"的证据只有一类：一张 **done** 卡在「完成证据」里点名了它
    # 的文件/路由，或有正向断言点名它。只出现标题、名字，或只出现在"须 0 命中/为空"
    # 这类负向断言里的，都不算——否则搬迁类卡（"逐路径 grep 零命中"）会把每条
    # 原文路径记成已覆盖，而它交付的是**反向**的事实。
    cards = []
    if os.path.exists(backlog_path):
        for it in json.load(open(backlog_path, encoding="utf-8")).get("items") or []:
            ph = str(it.get("phase", ""))
            if os.path.exists(os.path.join(sdir, ph + ".done")):
                cards.append((ph, evidence_section(str(it.get("card") or ""))))
    cov = coverage(open(spec_path, encoding="utf-8", errors="replace").read(), cards)
    # 一张**没有锚点**的条目,一张卡永远证不了它:它进"未覆盖"只能换来又一张
    # 一模一样的重验证卡(2026-11-26 连开两张纯取证卡,交付早已落地)。
    # 所以它们从分母里出来,单列 unanchored 并打印原文——被报告出来,不是被吞掉。
    cov["unanchored_items"] = [{"section": x["section"], "text": x["text"][:120]}
                               for x in cov["items"] if not x["anchors"]]
    cov["items"] = [x for x in cov["items"] if x["anchors"]]
    cov["total"] = len(cov["items"])
    cov["covered"] = len([x for x in cov["items"] if x["cards"]])
    cov["uncovered"] = cov["total"] - cov["covered"]
    # 账本必须**自证**：说明书自上次审计后改过，之前的"已覆盖"就全部作废。
    # 否则改说明书加一节，旧账仍能骗过任何只看账本的裁决。
    import hashlib
    cov["spec_sha256"] = hashlib.sha256(
        open(spec_path, "rb").read()).hexdigest()
    cov["spec_bytes"] = os.path.getsize(spec_path)
    cov["spec_items_total"] = sum(1 for _ in spec_items(
        open(spec_path, encoding="utf-8", errors="replace").read()))
    cover_sig = hashlib.sha256(json.dumps(
        [[x["section"], x["cards"]] for x in cov["items"]],
        ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    cov["cover_sig"] = cover_sig
    cov["unanchored"] = len(cov["unanchored_items"])
    cov["verified"] = (cov["uncovered"] == 0 and cov["spec_items_total"] > 0)
    cov["generated"] = datetime.datetime.now().isoformat(timespec="seconds")
    cov["cards"] = [ph for ph, _ in cards]
    write_ledger(cov, repo, ledger_path(cfg, repo))
    print("COVERAGE %d/%d spec items mapped by %d done card(s); uncovered=%d unanchored=%d "
          "verified=%s (cover_sig=%s spec_sha256=%s)"
          % (cov["covered"], cov["total"], len(cards), cov["uncovered"], cov["unanchored"],
             "yes" if cov["verified"] else "no", cover_sig, cov["spec_sha256"][:12]))
    for x in cov["items"]:
        if not x["cards"]:
            print("  UNCOVERED  %s" % x["section"][:80])
    for x in cov["unanchored_items"]:
        print("  UNANCHORED %s | %s" % (x["section"][:40], x["text"][:70].replace("\n", " ")))
    return 0


def ledger_path(cfg: dict, repo: str) -> str:
    """账本落在 gitignored 的 report/state 里:runner 的 preflight 要求干净工作树,
    而收尾判定每轮都会重写账本——写在 docs/ 下就是 runner 自己把树弄脏,下一个 tick
    直接 FATAL dirty worktree(2026-11-26 连卡两轮)。"""
    report = cfg.get("REPORT_DIR") or os.path.join(repo, "report")
    return os.path.join(report, "state", "spec-coverage.json")


def write_ledger(cov: dict, repo: str, path: str | None = None) -> None:
    path = path or os.path.join(repo, "docs", "spec-coverage.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cov, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def ground_truth(repo: str, limit: int = 4000) -> str:
    """What is already in the repo, so a plan is checked against files instead of memory:
    a card for a file that exists is either a 修改 or a wasted cycle."""
    try:
        top = sorted(os.listdir(repo))
    except OSError:
        return ""
    files = [p for p in top if os.path.isfile(os.path.join(repo, p)) and not p.startswith(".")]
    dirs = [p for p in top if os.path.isdir(os.path.join(repo, p)) and not p.startswith(".")]
    text = "\n\n## Ground truth(真实仓库,不是记忆)\n- 顶层文件: %s\n- 顶层目录: %s" % (
        ", ".join(files)[:limit], ", ".join(dirs)[:limit])
    return text


def gibberish(text: str, max_ratio: float = 0.15) -> bool:
    """解码失败的可读性哨兵:上游模型偶发把中文吐成 'semant…'(U+2026 连排)或替换符。

    这种回答结构上完全合法,放行就等于把一张读不懂的卡交给执行代理;统计异体字符
    占比而不是匹配某个固定串,换一种乱码措辞也拦得住。没有 CJK 的纯英文卡不设限。
    """
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    if cjk < 20:
        return False
    junk = sum(1 for c in text if c in "\u2026\ufffd") + text.count("\u2026")
    return junk / max(cjk, 1) > max_ratio


def next_id(items: list[dict]) -> str:
    """First id the LLM is likely to want: highest numeric prefix + 1, letterless."""
    nums = [int(m.group(1)) for it in items if (m := re.match(r"^(\d{2})", str(it.get("phase", ""))))]
    return "%02d-" % (max(nums) + 1 if nums else 1)


def main() -> int:
    argv = sys.argv[1:]
    dry = "--dry" in argv
    pos = [a for a in argv if not a.startswith("--")]
    if not pos:
        sys.exit("usage: omp_plan_next.py <config.env> [--dry]")
    cfg_path = pos[0]
    cfg = load_env(cfg_path)
    repo = cfg["REPO_DIR"]
    report = cfg.get("REPORT_DIR") or os.path.join(repo, "report")
    sdir = os.path.join(report, "state")
    backlog_path = cfg.get("BACKLOG_FILE") or os.path.join(repo, "docs", "omp-backlog.json")
    spec_path = cfg.get("SPEC_FILE", "")
    last = os.path.join(sdir, ".plan-last.json")

    def write_last(d: dict) -> None:
        if dry:
            # 整行全留:dry 的意义就是看这张卡到底写成什么,省掉 card_md 等于没跑。
            print("DRY " + json.dumps(d, ensure_ascii=False))
            return
        tmp = last + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, last)

    def finish(reason: str) -> int:
        print("PLAN-NEXT-DONE " + reason[:300])
        if dry:
            return 0
        os.makedirs(sdir, exist_ok=True)
        # 不许在这里写 .complete:模型自称 done 只是提案,收工哨兵只有 runner 在
        # `spec_verified`(现场重算账本 + gate 自证)之后才落——2026-11-26 tianjige 就是
        # 规划器自称 done,在说明书 3/4 条目未覆盖时写出了假收工。
        open(os.path.join(sdir, ".planner-claim-done"), "w", encoding="utf-8").write(
            "spec continuation declared done %s\n%s\n" % (datetime.datetime.now().isoformat(timespec="seconds"), reason))
        # .planner-done 在 --done 模式下由 runner 写；整本说明书走完时留一份同样的痕迹
        open(os.path.join(sdir, ".planner-done"), "w", encoding="utf-8").write("plan_next: done\n")
        return 0

    def reject(why: str, reason: str = "") -> int:
        """挂起而不是静默重试：runner 看到 status=reject 就记 backoff 并留着卡等人看，
        避免每 10 分钟烧一次 30 万字符的提示词。"""
        print("PLAN-NEXT-REJECT %s" % why[:300])
        if not dry:
            os.makedirs(sdir, exist_ok=True)
            with open(os.path.join(sdir, ".plan-next.json"), "w", encoding="utf-8") as f:
                json.dump({"status": "reject", "reason": why, "claim": reason,
                           "ts": datetime.datetime.now().isoformat(timespec="seconds")},
                          f, ensure_ascii=False, indent=1)
        return 2

    if "--check-coverage" in sys.argv[1:]:
        return check_coverage(cfg, repo, sdir, backlog_path)
    if not spec_path or not os.path.exists(spec_path):
        return finish("SPEC_FILE missing/unreadable (%s): nothing to continue from" % spec_path)
    spec = open(spec_path, encoding="utf-8", errors="replace").read()
    if not spec.strip():
        return finish("SPEC_FILE is empty")

    items: list[dict] = []
    if os.path.exists(backlog_path):
        try:
            items = json.load(open(backlog_path, encoding="utf-8")).get("items") or []
        except Exception as e:  # noqa: BLE001
            print("PLAN-NEXT-ERROR backlog unreadable: %s" % e)
            return 1
    known_ids = {str(it.get("phase", "")) for it in items}
    done_ids = [p for p in known_ids if os.path.exists(os.path.join(sdir, p + ".done"))]
    live_ids = sorted(known_ids - set(done_ids))
    rej_path = os.path.join(sdir, "plan-rejected.json")
    if os.path.exists(rej_path):
        try:
            rejected = (json.load(open(rej_path, encoding="utf-8")) or [])[-3:]
        except Exception:
            rejected = []
    else:
        rejected = (json.load(open(backlog_path, encoding="utf-8")).get("_rejected") or [])[-3:] if os.path.exists(backlog_path) else []

    # 覆盖账本每次现算（纯确定性），不读上次的残账：卡一旦被拆或回滚，
    # 旧账会声称"已覆盖"而实际没有，那正是要杜绝的假绿。
    done_cards = [(p, evidence_section(str(it.get("card") or ""))) for it in items
                  if (p := str(it.get("phase", ""))) in set(done_ids)]
    cov = coverage(spec, done_cards)
    uncovered_full = [it for it in cov["items"] if not it["cards"]]
    uncovered = uncovered_full[:80]

    chunks = spec_chunks(spec)
    header = (
        "你是 OMP 无人值守项目的『说明书续建规划器』。已交付卡只是说明书的一部分：\n"
        "你的任务是基于说明书**剩余未覆盖的能力**写出接下来要执行的最少卡数，直到整本说明书交付完成。\n"
        "**先查 Ground truth:清单里的文件已经存在**,所以不要再为它开「新建」卡;\n"
        "未覆盖的条目先问一句\"它是没做,还是做了但证据没写\":做了就写**证据卡**(跑只读命令、\n"
        "把原文输出写进 report/evidence/<phase>.md,并在完成证据里点名该条目的路径/路由),不要重做。\n"
        + CARD_RULES
        + "\n## 已完成卡（不要重复交付它们的内容）\n"
        + "\n".join("- " + p for p in done_ids)
        + "\n\n## backlog 中仍未交付的卡\n"
        + ("\n".join("- " + p for p in live_ids) or "（无）")
        + "\n\n## 建议下一个编号\n" + next_id(items)
        + ground_truth(repo)
        + ("\n\n## 说明书条目 -> 尚未映射到任何卡的内容\n" + "\n".join(
            "- " + str(it.get("section") or "") + ": " + str(it.get("text") or "")[:200] for it in uncovered)
           if uncovered else "")
        + "\n\n## 硬性约束（规划之前先核对）\n"
        "- 只规划写进本仓库 `REPO_DIR` 的活。说明书里点名**其它仓库**的改动（例如"
        "\"peanut 只改 loader\"）只能作为外部前置条件写成 `depends` 或明确写进「必须遵守」，"
        "不得成为本仓库卡的目标——跨仓越权会被门禁判定越权改动。\n"
        "- 已经由既有提交落地的事实（提交号、\"已落地\"注释）如果核验不到，就写一张"
        "**核验卡**（跑命令、贴原文输出），不要凭记忆重做一遍——重做会撞上"
        "`allowlist` 里没有的文件。\n"
        "- 一张卡一次会话内必须能跑完；拿不准就拆。\n"
        "- 「允许改动」只写**会产生改动**的代码/文档路径；纯取证卡唯一例外是单独一行 "
        "`- report/evidence/<phase>.md`（不带括注），其余 report/ 路径一律越权。\n"
        + ("\n\n## 上一轮被静态校验拒绝的卡（避免重犯）\n" + "\n".join(
            "- %s: %s" % (r.get("phase"), r.get("why")) for r in rejected) if rejected else "")
    )

    # 单次综合裁决：把各段的要求汇总进一次调用，模型看到全貌才排得出依赖顺序。
    aggregated = []
    for c in chunks:
        aggregated.append("<!-- spec-chunk -->\n" + c)
    material = (header + "\n\n====== 说明书全文 ======\n" + "\n\n".join(aggregated) + CONTRACT)
    try:
        raw, used = omp_llm.chat_completion([{"role": "user", "content": material}], timeout=600)
    except Exception as e:  # noqa: BLE001
        print("PLAN-NEXT-ERROR llm: %s" % str(e)[:300])
        return 1
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        ans = json.loads(m.group(0)) if m else None
    except Exception:
        ans = None
    if not isinstance(ans, dict) or ans.get("status") not in ("cards", "done"):
        print("PLAN-NEXT-ERROR unparsable plan (model=%s): %s" % (used, raw[:300]))
        return 1
    reason = str(ans.get("reason") or "")
    cards = ans.get("cards") or []
    # 没写回账本的话,规划器每轮都会在同一批未覆盖条目上重烧一遍提示词。
    # 销账必须先于"done"判定:模型若用它交付过的旧条目来收工,账本必须已经把它算进去,
    # 否则同一轮里"covered"声明被丢掉、再被自己判成未覆盖——tianjige 就是这样空转了两轮。
    cov = apply_claims(cov, ans.get("covered"), set(done_ids))
    if not dry:
        write_ledger(cov, repo, ledger_path(cfg, repo))
    uncovered_full = [it for it in cov["items"] if not it["cards"]]
    # "done" 不是模型说了算：同一份说明书跑确定性覆盖账本，仍有未覆盖条目就不许收工。
    if ans["status"] == "done" or not cards:
        if uncovered_full:
            top = ", ".join(x["section"][:40] for x in uncovered_full[:8])
            return reject("claimed done but %d/%d spec item(s) are unmapped by any done card: %s"
                          % (len(uncovered_full), cov["total"], top), reason)
        return finish(reason or "model reports every spec capability is covered (coverage agrees)")

    # 校验：一张不合格整体拒绝（半套卡进 backlog 会把依赖图弄成断的）。
    seen = set()
    clean = []
    batch = {str(x.get("phase", "")).strip() for x in cards}
    for c in cards:
        ph = str(c.get("phase", "")).strip()
        card = str(c.get("card", "")).rstrip("\n") + "\n"
        why = validate_card(ph, card, known_ids | seen, repo)
        if not why and gibberish(card):
            why = "card text looks like a broken decode (repeated U+2026/U+FFFD); resend it whole"
        deps = [str(d).strip() for d in (c.get("depends") or [])]
        closed = known_ids | seen | batch
        unknown = [d for d in deps if d not in closed]
        if not why and unknown:
            why = "depends on unknown %s" % unknown
        if why:
            print("PLAN-NEXT-REJECTED %s: %s" % (ph, why))
            if not dry:
                try:
                    os.makedirs(sdir, exist_ok=True)
                    rj_list = json.load(open(rej_path, encoding="utf-8")) if os.path.exists(rej_path) else []
                    if not isinstance(rj_list, list):
                        rj_list = []
                    rj_list.append(
                        {"ts": datetime.datetime.now().isoformat(timespec="seconds"), "phase": ph,
                         "why": why, "card": card[:2000]})
                    rj_list = rj_list[-10:]
                    tmp = rej_path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(rj_list, f, ensure_ascii=False, indent=1)
                    os.replace(tmp, rej_path)
                except Exception as e:  # noqa: BLE001
                    print("PLAN-NEXT-WARN cannot record rejection: %s" % e)
            return 2
        seen.add(ph)
        clean.append({"phase": ph, "title": str(c.get("title") or ph), "depends": deps, "card": card})

    if not dry:
        bd = json.load(open(backlog_path, encoding="utf-8")) if os.path.exists(backlog_path) else {"items": []}
        bd["items"] = (bd.get("items") or []) + [
            {"phase": c["phase"], "title": c["title"], "depends": c["depends"],
             "notes": "spec-continuation", "card": c["card"]} for c in clean]
        tmp = backlog_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(bd, f, ensure_ascii=False, indent=1)
        os.replace(tmp, backlog_path)
        try:
            import subprocess
            subprocess.run(["git", "-C", repo, "add", "docs/omp-backlog.json"], check=False)
            cm = subprocess.run(["git", "-C", repo, "commit", "-q", "-o", "docs/omp-backlog.json", "-m",
                                 "auto-plan: spec continuation += %s" % ",".join(c["phase"] for c in clean)],
                                capture_output=True, text=True, check=False)
            if cm.returncode != 0:
                print("PLAN-NEXT-WARN git commit omp-backlog.json failed: %s" % ((cm.stdout or "") + (cm.stderr or ""))[:200])
        except Exception as e:  # noqa: BLE001
            print("PLAN-NEXT-WARN git commit error: %s" % e)

    # 第一张必须已可执行（依赖全在 done 里），否则 runner 会把整批卡在依赖门上。
    first = next((c for c in clean if set(c["depends"]) <= set(done_ids)), clean[0])
    write_last({"done": False, "next_phase": first["phase"], "card_md": first["card"],
                "confidence": 0.9, "root_cause": reason[:500], "_raw": first["card"],
                "_phase": first["phase"]})
    if not dry:
        ddir = os.path.join(sdir, "drafts")
        os.makedirs(ddir, exist_ok=True)
        dst = os.path.join(ddir, "%s-%s.md" % (datetime.datetime.now().strftime("%Y%m%d-%H%M%S"),
                                               re.sub(r"[^A-Za-z0-9_.-]", "_", first["phase"])))
        open(dst, "w", encoding="utf-8").write("<!-- spec-continuation draft %s -->\n\n%s" % (first["phase"], first["card"]))
        print("DRAFT " + dst)
    if not dry:
        with open(os.path.join(sdir, ".plan-next.json"), "w", encoding="utf-8") as f:
            json.dump({"status": "cards", "cards": [c["phase"] for c in clean],
                       "promote_ready": first["phase"], "reason": reason,
                       "model": used, "ts": datetime.datetime.now().isoformat(timespec="seconds")},
                      f, ensure_ascii=False, indent=1)
    print("PLAN-NEXT-CARDS %s (model=%s)" % (",".join(c["phase"] for c in clean), used))
    return 0


if __name__ == "__main__":
    sys.exit(main())
