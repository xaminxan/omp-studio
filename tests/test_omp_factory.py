#!/usr/bin/env python3
"""Unit & integration tests for omp_factory.py v2.0."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ORCH_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ORCH_DIR / "engine"))

import omp_factory  # noqa: E402


class TestOmpFactoryV2(unittest.TestCase):
    def test_chunking_preserves_entire_large_spec(self) -> None:
        sections = []
        for i in range(1, 25):
            body = f"## Section {i}\n" + (f"Detail line {i}: " + ("x" * 120) + "\n") * 22
            sections.append(body)
        sections.append("## Tail Deploy Section\nPOST /v1/final-deploy-check\n")
        big_spec = "# Big Architecture Spec\n\n" + "\n".join(sections)
        self.assertGreater(len(big_spec), 60000)

        chunks = omp_factory.split_markdown_chunks(big_spec, max_chars=15000)
        self.assertGreaterEqual(len(chunks), 4)
        for ch in chunks:
            self.assertLessEqual(len(ch), 15000)
        rejoined = "".join(chunks)
        self.assertEqual(rejoined, big_spec)
        self.assertIn("POST /v1/final-deploy-check", chunks[-1])

    def test_regex_signals_ignores_external_urls(self) -> None:
        spec = (
            "# Demo\n"
            "Calls upstream http://127.0.0.1:8317/v1/chat/completions and http://127.0.0.1:7860/v1/push/emit/internal.\n"
            "## API\n"
            "- GET /v1/orders\n"
            "- POST /v1/orders/{order_id}/confirm\n"
            "## Env\n"
            "ORDER_DB_URL\n"
        )
        sig = omp_factory.extract_regex_signals(spec)
        joined = "\n".join(sig["regex_endpoints"])
        self.assertIn("/v1/orders", joined)
        self.assertIn("/v1/orders/{order_id}/confirm", joined)
        self.assertNotIn("/v1/chat/completions", joined)
        self.assertNotIn("/v1/push/emit/internal", joined)
        self.assertIn("ORDER_DB_URL", sig["regex_env_vars"])

    def test_coverage_audit_triggers_refinement(self) -> None:
        spec_inv = {
            "spec_chars": 40000,
            "spec_chunks": 3,
            "coverage_mode": "chunked-full",
            "headings": ["Auth", "Orders", "Deploy"],
            "regex_endpoints": ["GET /v1/orders", "POST /v1/deploy-check"],
            "regex_env_vars": ["APP_PORT"],
            "modules": ["app/", "deploy/"],
            "endpoints": ["GET /v1/orders", "POST /v1/deploy-check"],
            "data_models": ["orders(id, status)"],
            "ui_views": [],
            "deploy_ops": ["Docker Compose"],
            "immutable_rules": ["No hardcoded secrets"],
            "acceptance_criteria": ["RESULT: PASS"],
        }
        initial_items = [
            {
                "phase": "01-orders",
                "title": "Orders API",
                "notes": "",
                "depends": [],
                "card": "# 目标\n实现 GET /v1/orders\n\n# 允许改动\napp/\n\n# 必须遵守\n遵循契约\n\n# 完成证据\nreport/evidence/01-orders.md\n\n# 禁止\n禁止修改 run_tests.py\n",
            }
        ]
        refined_items = initial_items + [
            {
                "phase": "02-deploy",
                "title": "Deploy",
                "notes": "",
                "depends": ["01-orders"],
                "card": "# 目标\n实现 POST /v1/deploy-check 与 Docker Compose\n\n# 允许改动\ndeploy/\n\n# 必须遵守\n遵循契约\n\n# 完成证据\nreport/evidence/02-deploy.md\n\n# 禁止\n禁止修改 run_tests.py\n",
            }
        ]

        responses = [
            # audit round 0 -> finds missing deploy-check
            (json.dumps({
                "covered_all": False,
                "missing_requirements": ["POST /v1/deploy-check", "Docker Compose"],
                "scope_risks": [],
                "dependency_issues": [],
            }), "mock-model"),
            # refine round 0 -> adds 02-deploy
            (json.dumps({"items": refined_items}), "mock-model"),
            # audit round 1 -> covered_all=True
            (json.dumps({
                "covered_all": True,
                "missing_requirements": [],
                "scope_risks": [],
                "dependency_issues": [],
            }), "mock-model"),
        ]
        with mock.patch.object(omp_factory.omp_llm, "chat_completion", side_effect=responses):
            out_items, audit = omp_factory.audit_and_refine_backlog(
                spec_inv, "# Contract\nGET /v1/orders\nPOST /v1/deploy-check\n",
                initial_items, "demo", {"modules": ["app/", "deploy/"]}, skip_llm=False
            )
        self.assertEqual(len(out_items), 2)
        self.assertTrue(audit["covered_all"])
        self.assertEqual(audit["refinement_rounds"], 1)

    def test_offline_e2e_bootstrap_with_spec_gate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="omp_f2_test_") as td:
            tdp = Path(td)
            spec = tdp / "SPEC.md"
            spec.write_text(
                "# Demo App\n\n## Endpoints\n- GET /healthz\n- POST /v1/items\n",
                encoding="utf-8",
            )
            repo = tdp / "demo-repo"
            fake_orch = tdp / "orch"
            (fake_orch / "configs").mkdir(parents=True)
            (fake_orch / "systemd-user").mkdir(parents=True)
            # Minimal stub run-phases.sh --dry
            rp = fake_orch / "run-phases.sh"
            rp.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

            with mock.patch.object(omp_factory, "ORCH_DIR", fake_orch), \
                 mock.patch.object(omp_factory.Path, "home", return_value=tdp / "home"):
                res = omp_factory.bootstrap_project(
                    spec_path=str(spec),
                    repo_dir=str(repo),
                    project_id="demo-test-v2",
                    no_start=True,
                    skip_llm=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue((repo / "tests" / "test_spec_contract.py").is_file())
            self.assertTrue((repo / "report" / "state" / "spec_requirements.json").is_file())
            self.assertTrue((repo / "report" / "state" / "backlog_coverage.json").is_file())
            self.assertTrue((repo / "docs" / "omp-backlog.json").is_file())



    def test_system_units_and_honest_start_status(self) -> None:
        import subprocess
        with tempfile.TemporaryDirectory(prefix="omp_f2_sys_") as td:
            tdp = Path(td)
            spec = tdp / "SPEC.md"
            spec.write_text("# Demo\n## API\n- GET /healthz\n", encoding="utf-8")
            repo = tdp / "demo-repo"
            fake_orch = tdp / "orch"
            (fake_orch / "configs").mkdir(parents=True)
            (fake_orch / "systemd-user").mkdir(parents=True)
            (fake_orch / "run-phases.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

            def fake_run(cmd, cwd=None, check=True):
                if cmd[:2] == ["systemctl", "--user"] or cmd[:2] == ["sudo", "-n"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "no bus / no sudo")
                return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)

            with mock.patch.object(omp_factory, "ORCH_DIR", fake_orch),                  mock.patch.object(omp_factory.Path, "home", return_value=tdp / "home"),                  mock.patch.object(omp_factory, "run_cmd", side_effect=fake_run):
                res = omp_factory.bootstrap_project(
                    spec_path=str(spec),
                    repo_dir=str(repo),
                    project_id="demo-sys",
                    no_start=False,
                    skip_llm=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue((fake_orch / "systemd" / "omp-watchdog-demo-sys.service").is_file())
            self.assertIn("User=", (fake_orch / "systemd" / "omp-watchdog-demo-sys.service").read_text(encoding="utf-8"))
            step5 = [s for s in res["steps"] if s["step"] == "5_register_and_start"][0]
            self.assertFalse(step5["started"])
            self.assertEqual(step5["systemd_mode"], "system-pending-sudo")
            self.assertIn("systemd_install_cmd", res)


if __name__ == "__main__":
    unittest.main()
