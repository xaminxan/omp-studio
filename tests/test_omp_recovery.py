import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import omp_dispatch
import omp_selfheal


class TestOmpRecovery(unittest.TestCase):
    def test_selfheal_load_env_supports_braced_vars(self):
        with tempfile.TemporaryDirectory() as td:
            envf = Path(td) / "rag.env"
            envf.write_text('REPO_DIR="/tmp/myrepo"\nREPORT_DIR="${REPO_DIR}/report"\n', encoding="utf-8")
            env = omp_selfheal.load_env(str(envf))
            self.assertEqual(env["REPORT_DIR"], "/tmp/myrepo/report")

    def test_selfheal_widen_card_twice_for_distinct_files(self):
        card1, ok1 = omp_selfheal.widen_card("# 目标\nx\n\n# 允许改动\ndeploy/\n\n# 禁止\ntests/\n", ["backend/app/db.py"], "08-deploy")
        self.assertTrue(ok1)
        self.assertIn("backend/app/db.py", card1)
        card2, ok2 = omp_selfheal.widen_card(card1, ["backend/app/config.py"], "08-deploy")
        self.assertTrue(ok2)
        self.assertIn("backend/app/config.py", card2)
        card3, ok3 = omp_selfheal.widen_card(card2, ["backend/app/config.py"], "08-deploy")
        self.assertFalse(ok3)

    def test_dispatch_evidence_matches_json_array_errors_and_whitespace(self):
        with tempfile.TemporaryDirectory() as td:
            rep = Path(td)
            (rep / "state").mkdir()
            (rep / "state" / "08-deploy.failed.json").write_text(
                json.dumps({"errors": ["越权改动:", "backend/app/db.py  (不在允许清单)"]}, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            pool = omp_dispatch.evidence_pool(str(rep), "08-deploy")
            self.assertTrue(omp_dispatch.evidence_matches("越权改动:\n  backend/app/db.py  (不在允许清单)", pool))
            self.assertFalse(omp_dispatch.evidence_matches("完全不存在的伪造日志行", pool))


if __name__ == "__main__":
    unittest.main()
