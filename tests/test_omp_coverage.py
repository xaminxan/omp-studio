import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import omp_backlog
import omp_plan_next

SPEC = """
# 项目说明书
## 背景
这是背景段落，说明为什么做这件事，不是可交付的能力，长度足够超过四十个字以便被过滤掉。

## R2 MCP 服务壳（tianjige-mcp 内新增）
新增文件仅限 `mcp_service.py`，传输走 stdio，工具契约与 span.suanpan 语义逐字段一致，
返回字段集不变，这部分是真正要被交付的能力。

## R3 搬迁判据
逐路径 grep `engines/legacy_loader.py`，输出必须零命中，证明副本已删除，
这一条本身是可审计的交付条目。
"""


def card(evidence: str, allow: str = "app/new.py（新建）") -> str:
    return ("# 目标\n做一件事\n# 允许改动\n%s\n# 必须遵守\n- 无\n# 完成证据\n%s\n# 禁止\n- 无\n"
            % (allow, evidence))


class TestCoverage(unittest.TestCase):
    def test_negative_assertion_does_not_prove_coverage(self):
        """「输出必须零命中」证明的是能力**不存在**。拿它算已覆盖，就是报告一个
        反向事实为交付：tianjige R1 的搬迁卡正是这样把每条路径记成已覆盖的。"""
        neg = card("逐路径 grep `engines/legacy_loader.py` 输出零命中")
        cov = omp_plan_next.coverage(SPEC, [("01-x", omp_plan_next.evidence_section(neg))])
        item = next(i for i in cov["items"] if i["section"].startswith("R3"))
        self.assertEqual(item["cards"], [])

    def test_positive_evidence_path_covers(self):
        pos = card("cd repo && python3 -c 'print(\"engines/legacy_loader.py\")' 原文输出")
        cov = omp_plan_next.coverage(SPEC, [("01-x", omp_plan_next.evidence_section(pos))])
        item = next(i for i in cov["items"] if i["section"].startswith("R3"))
        self.assertEqual(item["cards"], ["01-x"])

    def test_planner_claim_fills_only_untouched_anchored_items(self):
        """已交付的老条目由规划器销账，但只能借说明书自己写出来的路径；负向条目
        (路径只出现在"零命中"里)与其它章节一律不许被这个 claim 顺手覆盖。"""
        cov = omp_plan_next.coverage(SPEC, [])
        # R3 的路径只在「输出必须零命中」里出现:负向条目没有可销账的锚点
        claim = {"R2": ["mcp_service.py"]}
        cov = omp_plan_next.apply_claims(cov, claim, {"01-x"})
        r2 = next(i for i in cov["items"] if i["section"].startswith("R2"))
        self.assertEqual(r2["claimed_by"], "planner")
        self.assertEqual(r2["claimed_anchors"], ["mcp_service.py"])
        self.assertIn("@planner", r2["cards"])
        self.assertEqual(cov["covered"], 1)
        self.assertNotIn("claimed_by", next(i for i in cov["items"] if i["section"].startswith("R3")))

    def test_planner_claim_cannot_invent_a_path_or_reuse_one(self):
        cov = omp_plan_next.coverage(SPEC, [])
        cov = omp_plan_next.apply_claims(cov, {"R2": ["invented.py", "engines/legacy_loader.py"]}, set())
        r2 = next(i for i in cov["items"] if i["section"].startswith("R2"))
        self.assertEqual(r2["cards"], [])
        self.assertEqual(cov["planner_claims_applied"], 0)

    def test_background_section_is_not_a_deliverable(self):
        cov = omp_plan_next.coverage(SPEC, [])
        self.assertNotIn("背景", [i["section"] for i in cov["items"]])
        self.assertIn("背景", cov["skipped_sections"])

    def test_card_text_outside_evidence_is_ignored(self):
        """允许改动里出现目标路径不算交付证据：那只是打算改。"""
        c = card("无", allow="app/engines/legacy_loader.py（新建）")
        cov = omp_plan_next.coverage(SPEC, [("03-z", omp_plan_next.evidence_section(c))])
        item = next(i for i in cov["items"] if i["section"].startswith("R3"))
        self.assertEqual(item["cards"], [])


class TestCardValidation(unittest.TestCase):
    def test_evidence_note_and_existing_file_checks(self):
        """证据落点不是改动(放行);把既有文件开成「新建」会覆盖 done 卡的成果(拒绝)。"""
        # 带括注的证据行不算纯证据落点(与 runner 同口径),原样一行才放行
        self.assertIsNone(omp_plan_next.card_paths_error("# 允许改动\n- report/evidence/03.md\n"))
        self.assertIsNotNone(omp_plan_next.card_paths_error("# 允许改动\n- report/evidence/03.md（新建证据）\n"))
        with tempfile.TemporaryDirectory() as repo:
            (Path(repo) / "some_engine.py").write_text("x", encoding="utf-8")
            c = card("e", allow="- some_engine.py（新建）")
            self.assertIn("already exists", omp_plan_next.exists_conflict(c, repo) or "")
            c2 = card("e", allow="- absent_engine.py（修改）")
            self.assertIn("does not exist", omp_plan_next.exists_conflict(c2, repo) or "")
    def test_forbidden_allowlist_paths(self):
        for bad in ("tests/test_x.py", "run_tests.py", "control/phases/01.md", "report/state/a.md",
                    "docs/omp-backlog.json", ".gitignore"):
            why = omp_plan_next.validate_card("03-x", card("e", allow=bad), set())
            self.assertIn("read-only", why or "", bad)

    def test_evidence_line_is_an_allowlist_violation(self):
        """`- report/evidence/<id>.md` 单独一行是纯取证卡的合法落点(与 runner 同口径);
        带括注或换成别的 report/ 路径就必须被三个校验点一致拒绝——tianjige 上正是
        "指引说照写、校验器照拒"的空转。"""
        ok = card("x", allow="- report/evidence/03-x.md")
        self.assertIsNone(omp_plan_next.card_paths_error(ok))
        self.assertEqual(omp_plan_next.allow_map(ok), [])
        self.assertEqual(omp_backlog.card_rejection(ok), "")
        for bad in ("- report/evidence/03-x.md（新建证据）", "- report/state/03-x.md"):
            c = card("x", allow=bad)
            self.assertIn("report/", omp_plan_next.validate_card("03-x", c, set()) or "", bad)
            self.assertIn("report/", omp_backlog.card_rejection(c), bad)

    def test_full_spec_grammar_needs_all_five_sections(self):
        broken = "# 目标\nx\n# 允许改动\napp/a.py\n# 完成证据\ny\n"
        self.assertIn("missing section", omp_plan_next.validate_card("03-x", broken, set()) or "")

    def test_id_rules(self):
        self.assertIn("^[0-9]{2}", omp_plan_next.validate_card("3-x", card("e"), set()) or "")
        self.assertIn("already exists", omp_plan_next.validate_card("03-x", card("e"), {"03-x"}) or "")

    def test_split_sibling_id_is_not_a_collision(self):
        """被拆父卡把 08a/08b 的编号预留给子卡，同一轮里出现不算重复。"""
        self.assertIsNone(omp_plan_next.validate_card("08a-x", card("e"), {"08-y"}))

    def test_evidence_section_only(self):
        c = card("positive `a/b.py`")
        ev = omp_plan_next.evidence_section(c)
        self.assertIn("a/b.py", ev)
        self.assertNotIn("允许改动", ev)


class TestSpecChunks(unittest.TestCase):
    def test_every_chunk_carried_not_head_truncated(self):
        text = "".join("## s%d\n%s\n" % (i, "x" * 5000) for i in range(10))
        chunks = omp_plan_next.spec_chunks(text, limit=12000)
        self.assertGreater(len(chunks), 1)
        # 每个小节标题都必须还在：head-truncate 会丢掉后面的验收章节
        joined = "\n".join(chunks)
        for i in range(10):
            self.assertIn("## s%d" % i, joined)


class TestCardGuard(unittest.TestCase):
    def test_mangled_card_is_refused(self):
        """上游把中文吐成 '…' 连排时结构仍然合法;放行就等于把读不懂的卡交给执行代理。"""
        body = "# 目标\n" + "语义逐字段一致" * 8 + "\n" + "…" * 40
        self.assertTrue(omp_plan_next.gibberish(body))
        self.assertFalse(omp_plan_next.gibberish("# 目标\n" + "语义逐字段一致" * 8))

    def test_evidence_path_is_an_allowlist_violation(self):
        """report/ 是运行域,写进「允许改动」就会被门禁判越权:规划器必须先拦下来。"""
        c = card("x", allow="- report/state/03.md（新建）")
        self.assertIn("report/", omp_plan_next.validate_card("03-x", c, set()) or "")


class TestEvidenceSectionRegex(unittest.TestCase):
    def test_card_without_evidence_returns_empty(self):
        self.assertEqual(omp_plan_next.evidence_section("# 目标\nx\n"), "")




class TestLedgerIsolation(unittest.TestCase):
    def test_ledger_written_to_state_not_docs(self):
        import tempfile, json
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            repo = tdp / "repo"
            (repo / "docs").mkdir(parents=True)
            sdir = repo / "report" / "state"
            sdir.mkdir(parents=True)
            spec = repo / "docs" / "SPEC.md"
            spec.write_text("# Spec\n## 1. API\n- GET /v1/ping -> backend/api.py\n", encoding="utf-8")
            backlog = repo / "docs" / "omp-backlog.json"
            backlog.write_text(json.dumps({"items": []}), encoding="utf-8")
            cfg = {"REPO_DIR": str(repo), "REPORT_DIR": str(repo / "report"), "SPEC_FILE": str(spec)}
            rc = omp_plan_next.check_coverage(cfg, str(repo), str(sdir), str(backlog))
            self.assertEqual(rc, 0)
            self.assertTrue((sdir / "spec-coverage.json").is_file())
            self.assertFalse((repo / "docs" / "spec-coverage.json").exists())


if __name__ == "__main__":
    unittest.main()


class TestSpecItemBoundaries(unittest.TestCase):
    """条目边界决定"未覆盖"是不是真的:拆太细会凭空造出永远证不了的条目。"""

    def test_command_and_its_expectation_stay_one_item(self):
        """说明书的命令被渲染成两行:`cd … python3 mcp_service.py --selftest` +
        `  # exit 0(字段级自测)`。按行切会拆成"有路径没判据"和"有判据给别的节",
        2026-11-26 就是这样把已交付的 R2/R3 反复判成未覆盖、连开两张重复取证卡。"""
        spec = ("## R2 服务壳\n"
                "完成证据：\n"
                "  cd /vol1/1000/program/p && python3 mcp_service.py --selftest\n"
                "  # exit 0（字段级自测）\n")
        self.assertEqual(len(omp_plan_next.spec_items(spec)), 1)

    def test_prose_after_paragraph_break_is_a_separate_item(self):
        """空行断开的段落各自是一条:散文并起来会让一个锚点覆盖整节,
        一条忘写路径的条目就悄悄消失。"""
        spec = ("## R1 判据\n"
                "旧代码里 `ENGINE` 被当成父目录，`import x` 实际是靠 cwd 命中副本，所以看起来换了。\n\n"
                "真正的验收必须在副本不存在时跑：\n"
                "  mv x /tmp/ && python3 run_tests.py\n")
        items = omp_plan_next.spec_items(spec)
        self.assertEqual(len(items), 2)
        self.assertEqual([bool(i["cmd"]) for i in items], [False, True])

    def test_item_without_anchor_is_reported_not_counted_uncovered(self):
        """没有锚点的条目任何卡都证不了:它不许进"未覆盖"(那只会换来重复卡),
        也不许被吞掉——单列原文,并且 verified 必须为否。"""
        spec = ("## R2 服务壳\n"
                "- 工具契约与 span.suanpan 语义逐字段一致（工具名、入参 schema、返回字段集不变）\n"
                "## R3 回退\n"
                "mcp_registry.json 声明 transport: remote 且 fallback: local，不可达时降级。\n")
        cov = omp_plan_next.coverage(spec, [])
        # 锚点空着的条目由 check_coverage 从分母移出(uncovered 在这里仍按全部条目算)
        self.assertEqual([x["section"] for x in cov["items"] if not x["anchors"]], ["R2 服务壳"])
