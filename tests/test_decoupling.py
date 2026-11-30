#!/usr/bin/env python3
"""Tests verifying Linux portability and decoupled configuration."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))

import omp_alert  # noqa: E402
import omp_factory  # noqa: E402
import omp_llm  # noqa: E402
import omp_plan  # noqa: E402


class TestDecoupling(unittest.TestCase):
    def test_alert_disabled_when_unconfigured(self) -> None:
        with mock.patch.object(omp_alert, "_read_root_dotenv", return_value={}):
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(omp_alert.resolve_endpoints({}), [])
                ok, reason = omp_alert.emit("title", "body", "tag", cfg={})
                self.assertFalse(ok)
                self.assertEqual(reason, "disabled")

    def test_alert_parses_single_and_multi_endpoints(self) -> None:
        with mock.patch.object(omp_alert, "_read_root_dotenv", return_value={}):
            with mock.patch.dict(
                os.environ,
                {
                    "OMP_ALERT_ENDPOINTS": "http://127.0.0.1:9001/hook|secA,https://example.com/hook",
                    "OMP_ALERT_WEBHOOK_URL": "https://single.example.com/push",
                    "OMP_ALERT_WEBHOOK_SECRET": "secB",
                },
                clear=True,
            ):
                eps = omp_alert.resolve_endpoints({})
                self.assertEqual(
                    eps,
                    [
                        ("http://127.0.0.1:9001/hook", "secA"),
                        ("https://example.com/hook", ""),
                        ("https://single.example.com/push", "secB"),
                    ],
                )

    def test_memory_skips_gracefully_without_hindsight_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "demo.env"
            cfg.write_text('PROJECT_ID="demo"\nREPO_DIR="/tmp/demo"\nHINDSIGHT_API=""\n', encoding="utf-8")
            env = dict(os.environ)
            env.pop("HINDSIGHT_API", None)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "engine" / "omp_memory.py"), str(cfg), "write"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("skipped", proc.stdout)

    def test_llm_env_overrides_work_without_env_json(self) -> None:
        self.assertEqual(omp_llm.load_engine_config(str(ROOT / "engine" / "nonexistent-env.json")), {})
        with mock.patch.dict(
            os.environ,
            {
                "OMP_LLM_BASE_URL": "https://api.example.com/v1/",
                "OMP_LLM_API_KEY": "sk-test-123",
                "OMP_LLM_MODELS": "model-a, model-b",
            },
            clear=False,
        ):
            self.assertEqual(omp_llm._resolve_base_url({}), "https://api.example.com/v1")
            self.assertEqual(omp_llm.resolve_api_key({}), "sk-test-123")
            self.assertEqual(omp_llm._resolve_models({}, None), ["model-a", "model-b"])

    def test_factory_dynamic_omp_bin_and_unit_path(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"OMP_BIN": "/opt/custom/bin/omp", "HINDSIGHT_API": "", "PATH": "/usr/local/bin:/usr/bin:/bin"},
            clear=False,
        ):
            self.assertEqual(omp_factory.resolve_omp_bin(), "/opt/custom/bin/omp")
            self.assertEqual(omp_factory.resolve_hindsight_api(), "")
            path_val = omp_factory._build_unit_path("/opt/custom/bin/omp")
            self.assertIn("/opt/custom/bin", path_val.split(":"))
            self.assertNotIn("/vol1/1000/program", path_val)

    def test_no_personal_hardcodes_in_core_sources(self) -> None:
        targets = [
            ROOT / "app.py",
            ROOT / "auth.py",
            ROOT / "router.py",
            ROOT / "service.py",
            ROOT / "run-phases.sh",
            ROOT / "install.sh",
            ROOT / "uninstall.sh",
            ROOT / "engine" / "omp_alert.py",
            ROOT / "engine" / "omp_llm.py",
            ROOT / "engine" / "omp_memory.py",
            ROOT / "engine" / "omp_factory.py",
            ROOT / "frontend" / "src" / "pages" / "OrchestraDashboard.vue",
        ]
        forbidden = ["/vol1/1000/program", "asst.xaminxan.com", "huasheng-internal-push-2026"]
        for path in targets:
            txt = path.read_text(encoding="utf-8")
            for needle in forbidden:
                self.assertNotIn(needle, txt, f"{needle!r} still present in {path.name}")

    def test_plan_directive_mode_retries_instead_of_claiming_done(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            repo = tdp / "repo"
            (repo / "control" / "inbox" / "pending").mkdir(parents=True)
            (repo / "report" / "state").mkdir(parents=True)
            spec = tdp / "directive.md"
            spec.write_text("给登录页增加记住账号选项\n", encoding="utf-8")
            cfg = tdp / "project.env"
            cfg.write_text(
                f'REPO_DIR="{repo}"\nSPEC_FILE="{spec}"\n'
                f'CONTROL_DIR="{repo / "control"}"\nREPORT_DIR="{repo / "report"}"\n'
                'PLAN_CONF_MIN="0"\nOMP_DIRECTIVE_MODE="1"\nOMP_NEXT_PHASE_NUM="05"\n',
                encoding="utf-8",
            )
            fake_replies = [
                ('{"done": true, "confidence": 0.95, "next_phase": "", "card_md": ""}', "mock-1"),
                (
                    '{"done": false, "confidence": 0.9, "next_phase": "05-remember-user", '
                    '"card_md": "# 目标\\n记住账号\\n# 允许改动\\n- src/login.ts\\n'
                    '# 必须遵守\\n- 保持兼容\\n# 完成证据\\n- report/evidence/05-remember-user.md\\n# 禁止\\n- 无"}',
                    "mock-1",
                ),
            ]
            with mock.patch.object(omp_plan.omp_llm, "load_engine_config", return_value={}), \
                 mock.patch.object(omp_plan.omp_llm, "chat_completion", side_effect=fake_replies), \
                 mock.patch.object(sys, "argv", ["omp_plan.py", str(cfg)]):
                omp_plan._main()
            last_file = repo / "report" / "state" / ".plan-last.json"
            self.assertTrue(last_file.is_file(), ".plan-last.json must be written in directive mode")
            self.assertFalse((repo / "report" / "state" / ".planner-claim-done").exists())
            data = omp_plan.json.loads(last_file.read_text(encoding="utf-8"))
            self.assertEqual(data["_phase"], "05-remember-user")
            self.assertEqual(data["_reason"], "")


if __name__ == "__main__":
    unittest.main()
