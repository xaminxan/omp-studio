import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as studio_app
import auth as studio_auth
import service as studio_service


class TestOmpStudio(unittest.TestCase):
    def test_health_and_spa(self):
        client = TestClient(studio_app.app)
        r = client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["service"], "omp-studio")
        r_ui = client.get("/")
        self.assertEqual(r_ui.status_code, 200)
        self.assertIn("OMP Studio", r_ui.text)

    def test_auth_and_projects_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            old_data, old_auth, old_tok = studio_auth.DATA_DIR, studio_auth.AUTH_FILE, studio_auth.TOKEN_FILE
            try:
                studio_auth.DATA_DIR = tmp_p
                studio_auth.AUTH_FILE = tmp_p / "auth.json"
                studio_auth.TOKEN_FILE = tmp_p / ".studio-token"
                client = TestClient(studio_app.app)
                st = client.get("/v1/auth/status").json()
                self.assertFalse(st["has_password"])
                tok = studio_auth.TOKEN_FILE.read_text(encoding="utf-8").strip()

                r_proj = client.get("/v1/orchestra/projects", headers={"Authorization": f"Bearer {tok}"})
                self.assertEqual(r_proj.status_code, 200)
                body = r_proj.json()
                self.assertTrue(body["ok"])
                for p in body["projects"]:
                    self.assertIn("cycle", p)
                    self.assertIn("running", p["cycle"])
                    self.assertIn("cycle_running", p)
                    self.assertIn("systemd", p)
                    self.assertIn("timers_active", p["systemd"])
            finally:
                studio_auth.DATA_DIR, studio_auth.AUTH_FILE, studio_auth.TOKEN_FILE = old_data, old_auth, old_tok

    def test_ensure_gitignore(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            changed = studio_service._ensure_gitignore(repo)
            self.assertTrue(changed)
            txt = (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
            self.assertIn("/control/", txt)
            self.assertIn("/report/", txt)


    def test_systemd_summary_and_stop_timers(self):
        snap = {
            "user": {
                "available": True,
                "files": {
                    "omp-runner-demo.timer": "enabled",
                    "omp-studio.service": "enabled",
                },
                "units": {
                    "omp-runner-demo.timer": {"load": "loaded", "active": "active", "sub": "waiting", "description": ""},
                    "omp-runner-demo.service": {"load": "loaded", "active": "inactive", "sub": "dead", "description": ""},
                    "omp-studio.service": {"load": "loaded", "active": "active", "sub": "running", "description": ""},
                },
            },
            "system": {
                "available": True,
                "files": {
                    "omp-watchdog-demo.timer": "enabled",
                },
                "units": {
                    "omp-watchdog-demo.timer": {"load": "loaded", "active": "active", "sub": "waiting", "description": ""},
                },
            },
        }
        summary = studio_service._project_systemd_summary("demo", snap)
        self.assertEqual(summary["state"], "running")
        self.assertEqual(summary["timers_total"], 2)
        self.assertEqual(summary["timers_active"], 2)
        self.assertNotIn("omp-studio.service", [u["unit"] for u in summary["units"]])

        calls = []

        def fake_proc(cmd, timeout=20):
            calls.append(cmd)
            if cmd[:2] == ["sudo", "-n"]:
                return subprocess.CompletedProcess(cmd, 1, "", "sudo: a password is required")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_dir = tmp_p / "configs"
            cfg_dir.mkdir()
            (tmp_p / "run-phases.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            repo = tmp_p / "demo"
            (repo / "report" / "state").mkdir(parents=True)
            (cfg_dir / "demo.env").write_text(f'PROJECT_ID="demo"\nREPO_DIR="{repo}"\n', encoding="utf-8")

            old_home = studio_service.os.environ.get("OMP_HOME")
            studio_service.os.environ["OMP_HOME"] = str(tmp_p)
            try:
                with patch.object(studio_service, "_collect_systemd_snapshot", return_value=snap),                      patch.object(studio_service, "_proc", side_effect=fake_proc):
                    orch = studio_service.Orchestra()
                    ctx = studio_service.Ctx(user_id="admin", conv_id="test", persona="default", is_admin=True, trace_id="t1")
                    res = orch.stop_timers(ctx, project="demo")
                    self.assertTrue(res["needs_sudo"])
                    self.assertEqual(res["user_stopped"], ["omp-runner-demo.timer"])
                    self.assertEqual(res["system_pending"], ["omp-watchdog-demo.timer"])
                    self.assertIn("sudo systemctl disable --now omp-watchdog-demo.timer", res["command"])
                    self.assertIn(["systemctl", "--user", "disable", "--now", "omp-runner-demo.timer"], calls)
            finally:
                if old_home is None:
                    studio_service.os.environ.pop("OMP_HOME", None)
                else:
                    studio_service.os.environ["OMP_HOME"] = old_home


    def test_failure_details_and_enable_control(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_dir = tmp_p / "configs"
            cfg_dir.mkdir()
            (tmp_p / "run-phases.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            repo = tmp_p / "demo"
            phases = repo / "control" / "phases"
            state = repo / "report" / "state"
            phases.mkdir(parents=True)
            state.mkdir(parents=True)
            (phases / "01-demo.md").write_text("# 目标\ndemo\n", encoding="utf-8")
            (state / "01-demo.failed").write_text("", encoding="utf-8")
            (state / "01-demo.failed.count").write_text("2", encoding="utf-8")
            (state / "01-demo.failed.json").write_text(
                json.dumps({"errors": ["零改动: omp 未产生任何工作区变化"], "log_tail": ["line1", "line2"], "ts": "2026-11-28T10:59:02"}),
                encoding="utf-8",
            )
            (state / ".stop").write_text("stop\n", encoding="utf-8")
            (state / ".stalled").write_text("halt\n", encoding="utf-8")
            (cfg_dir / "demo.env").write_text(f'PROJECT_ID="demo"\nREPO_DIR="{repo}"\n', encoding="utf-8")

            old_home = studio_service.os.environ.get("OMP_HOME")
            studio_service.os.environ["OMP_HOME"] = str(tmp_p)
            try:
                orch = studio_service.Orchestra()
                ctx = studio_service.Ctx(user_id="admin", conv_id="test", persona="default", is_admin=True, trace_id="t2")
                with patch.object(studio_service, "_collect_systemd_snapshot", return_value={"user": {"available": False, "files": {}, "units": {}}, "system": {"available": False, "files": {}, "units": {}}}):
                    st = orch.status(ctx, project="demo")
                card = st["cards"][0]
                self.assertEqual(card["status"], "failed")
                self.assertEqual(card["diagnosis_state"], "waiting_llm")
                self.assertEqual(card["errors"], ["零改动: omp 未产生任何工作区变化"])

                (state / "01-demo.diagnosed").write_text(
                    json.dumps({"verdict": "STOP", "root_cause": "需人工介入", "_model": "tier1"}),
                    encoding="utf-8",
                )
                with patch.object(studio_service, "_collect_systemd_snapshot", return_value={"user": {"available": False, "files": {}, "units": {}}, "system": {"available": False, "files": {}, "units": {}}}):
                    st2 = orch.status(ctx, project="demo")
                self.assertEqual(st2["cards"][0]["diagnosis_state"], "stopped_by_llm")
                self.assertEqual(st2["cards"][0]["verdict"], "STOP")

                res = orch.control(ctx, "enable", project="demo")
                self.assertTrue(res["ok"])
                self.assertFalse((state / ".stop").exists())
                self.assertFalse((state / ".stalled").exists())
            finally:
                if old_home is None:
                    studio_service.os.environ.pop("OMP_HOME", None)
                else:
                    studio_service.os.environ["OMP_HOME"] = old_home



    def test_remove_and_restore_project_via_register(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_dir = tmp_p / "configs"
            cfg_dir.mkdir()
            (tmp_p / "run-phases.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            repo_a = tmp_p / "alpha"
            repo_b = tmp_p / "beta"
            for r in (repo_a, repo_b):
                (r / "report" / "state").mkdir(parents=True)
                (r / "control" / "phases").mkdir(parents=True)
            (repo_a / "report" / "state" / ".complete").write_text("done\n", encoding="utf-8")
            (cfg_dir / "alpha.env").write_text(f'PROJECT_ID="alpha"\nREPO_DIR="{repo_a}"\n', encoding="utf-8")
            (cfg_dir / "beta.env").write_text(f'PROJECT_ID="beta"\nREPO_DIR="{repo_b}"\n', encoding="utf-8")

            stopped_snap = {"user": {"available": False, "files": {}, "units": {}}, "system": {"available": False, "files": {}, "units": {}}}
            running_snap = {
                "user": {
                    "available": True,
                    "files": {"omp-runner-alpha.timer": "enabled"},
                    "units": {"omp-runner-alpha.timer": {"load": "loaded", "active": "active", "sub": "waiting", "description": ""}},
                },
                "system": {"available": False, "files": {}, "units": {}},
            }

            old_home = studio_service.os.environ.get("OMP_HOME")
            old_data = studio_service.os.environ.get("OMP_STUDIO_DATA")
            old_root = studio_service.os.environ.get("OMP_FACTORY_ROOT")
            studio_service.os.environ["OMP_HOME"] = str(tmp_p)
            studio_service.os.environ["OMP_STUDIO_DATA"] = str(tmp_p / "studio-data")
            studio_service.os.environ["OMP_FACTORY_ROOT"] = str(tmp_p)
            try:
                orch = studio_service.Orchestra()
                ctx = studio_service.Ctx(user_id="admin", conv_id="test", persona="default", is_admin=True, trace_id="t3")
                with patch.object(studio_service, "_collect_systemd_snapshot", return_value=running_snap):
                    with self.assertRaises(studio_service.OrchestraError) as cm:
                        orch.remove_project(ctx, project="alpha")
                    self.assertEqual(cm.exception.status, 409)

                with patch.object(studio_service, "_collect_systemd_snapshot", return_value=stopped_snap):
                    rm = orch.remove_project(ctx, project="alpha")
                    self.assertTrue(rm["ok"])
                    self.assertEqual(rm["default"], "beta")

                    listed = orch.projects(ctx)
                    self.assertEqual([p["project"] for p in listed["projects"]], ["beta"])
                    self.assertEqual(listed["hidden_count"], 1)

                    restored = orch.register(ctx, target_repo=str(repo_a))
                    self.assertTrue(restored["ok"])
                    self.assertTrue(restored.get("restored"))
                    self.assertEqual(restored["project"], "alpha")

                    listed2 = orch.projects(ctx)
                    self.assertEqual([p["project"] for p in listed2["projects"]], ["alpha", "beta"])
                    self.assertEqual(listed2["hidden_count"], 0)
            finally:
                for k, v in (("OMP_HOME", old_home), ("OMP_STUDIO_DATA", old_data), ("OMP_FACTORY_ROOT", old_root)):
                    if v is None:
                        studio_service.os.environ.pop(k, None)
                    else:
                        studio_service.os.environ[k] = v




    def test_recover_card_recommendations_and_actions(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_dir = tmp_p / "configs"
            cfg_dir.mkdir()
            (tmp_p / "run-phases.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            repo = tmp_p / "demo"
            phases = repo / "control" / "phases"
            state = repo / "report" / "state"
            phases.mkdir(parents=True)
            state.mkdir(parents=True)
            (phases / "01-demo.md").write_text("# 目标\ndemo\n", encoding="utf-8")
            (cfg_dir / "demo.env").write_text(f'PROJECT_ID="demo"\nREPO_DIR="{repo}"\n', encoding="utf-8")

            (state / "01-demo.failed").write_text("", encoding="utf-8")
            (state / "01-demo.failed.count").write_text("3", encoding="utf-8")
            (state / "01-demo.autoresolve.count").write_text("3", encoding="utf-8")
            (state / "01-demo.failed.json").write_text(
                json.dumps({"errors": ["零改动: omp 未产生任何工作区变化"], "log_tail": ["done"], "ts": "2026-11-28T11:30:00"}),
                encoding="utf-8",
            )
            (state / "01-demo.diagnosed").write_text(
                json.dumps({"verdict": "STOP", "root_cause": "自动排障次数已达上限 (3/3)", "_model": "tier1"}),
                encoding="utf-8",
            )
            (state / ".stalled").write_text("stalled\n", encoding="utf-8")

            old_home = studio_service.os.environ.get("OMP_HOME")
            studio_service.os.environ["OMP_HOME"] = str(tmp_p)
            stopped_snap = {"user": {"available": False, "files": {}, "units": {}}, "system": {"available": False, "files": {}, "units": {}}}
            try:
                orch = studio_service.Orchestra()
                ctx = studio_service.Ctx(user_id="admin", conv_id="test", persona="default", is_admin=True, trace_id="t4")
                with patch.object(studio_service, "_collect_systemd_snapshot", return_value=stopped_snap):
                    st = orch.status(ctx, project="demo")
                rec = st["cards"][0]["recommendation"]
                self.assertEqual(rec["action"], "retry_with_hint")
                self.assertIn("git add -f", rec["suggested_hint"])

                r1 = orch.recover_card(ctx, project="demo", phase="01-demo", action="retry_with_hint", hint="请执行 git add -f report/a.md")
                self.assertTrue(r1["ok"])
                self.assertFalse((state / "01-demo.failed").exists())
                self.assertFalse((state / "01-demo.diagnosed").exists())
                self.assertFalse((state / "01-demo.autoresolve.count").exists())
                self.assertFalse((state / ".stalled").exists())
                self.assertIn("git add -f", (state / "01-demo.hint").read_text(encoding="utf-8"))

                # Simulate another failure and mark_done
                (state / "01-demo.failed").write_text("", encoding="utf-8")
                with patch.object(orch, "_run_dispatch_once", return_value={"ran": True, "rc": 0, "detail": "ok"}):
                    r2 = orch.recover_card(ctx, project="demo", phase="01-demo", action="rediagnose")
                self.assertTrue(r2["ok"])
                self.assertTrue((state / "01-demo.failed").exists())

                r3 = orch.recover_card(ctx, project="demo", phase="01-demo", action="mark_done", hint="已核对测试通过")
                self.assertTrue(r3["ok"])
                self.assertFalse((state / "01-demo.failed").exists())
                self.assertTrue((state / "01-demo.done").exists())
            finally:
                if old_home is None:
                    studio_service.os.environ.pop("OMP_HOME", None)
                else:
                    studio_service.os.environ["OMP_HOME"] = old_home


    def test_backlog_merge_growth_filter_and_runner_heartbeat(self):
        import json
        import os
        import time

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_dir = tmp_p / "configs"
            cfg_dir.mkdir()
            (tmp_p / "run-phases.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            repo = tmp_p / "demo"
            phases = repo / "control" / "phases"
            pending = repo / "control" / "inbox" / "pending"
            state = repo / "report" / "state"
            logs = repo / "report" / "logs"
            docs = repo / "docs"
            for d in (phases, pending, state, logs, docs):
                d.mkdir(parents=True)
            (phases / "01a-intro.md").write_text("# 目标\nintro\n", encoding="utf-8")
            (phases / "02-core.md").write_text("# 目标\ncore\n", encoding="utf-8")
            (state / "01a-intro.done").write_text("ok\n", encoding="utf-8")
            (docs / "omp-backlog.json").write_text(json.dumps({
                "items": [
                    {"phase": "02-core", "title": "Core"},
                    {"phase": "03-queued", "title": "Queued Card"},
                ]
            }), encoding="utf-8")
            (pending / "growth-20261128-170119.md").write_text("# self test", encoding="utf-8")
            (pending / "20261128-180000-04-next.md").write_text("# card", encoding="utf-8")
            rlog = logs / "runner.log"
            rlog.write_text("--- cycle end: run=1 ok=1 fail=0 ---\n", encoding="utf-8")
            old_ts = time.time() - 7200
            os.utime(rlog, (old_ts, old_ts))
            (cfg_dir / "demo.env").write_text(f'PROJECT_ID="demo"\nREPO_DIR="{repo}"\n', encoding="utf-8")

            old_home = studio_service.os.environ.get("OMP_HOME")
            studio_service.os.environ["OMP_HOME"] = str(tmp_p)
            stopped_snap = {"user": {"available": False, "files": {}, "units": {}}, "system": {"available": False, "files": {}, "units": {}}}
            try:
                orch = studio_service.Orchestra()
                ctx = studio_service.Ctx(user_id="admin", conv_id="test", persona="default", is_admin=True, trace_id="t5")
                with patch.object(studio_service, "_collect_systemd_snapshot", return_value=stopped_snap):
                    st = orch.status(ctx, project="demo")
                self.assertEqual([c["phase"] for c in st["cards"]], ["01a-intro", "02-core", "03-queued"])
                self.assertEqual(st["counts"]["total"], 3)
                self.assertEqual(st["counts"]["done"], 1)
                self.assertEqual(st["counts"]["queued"], 2)
                self.assertEqual([d["draft"] for d in st["drafts"]], ["20261128-180000-04-next.md"])
                self.assertTrue(st["runner"]["alive"])
                self.assertEqual(st["runner"]["state"], "idle")
            finally:
                if old_home is None:
                    studio_service.os.environ.pop("OMP_HOME", None)
                else:
                    studio_service.os.environ["OMP_HOME"] = old_home

    def test_directive_accepts_pasted_valid_phase_card_directly(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_dir = tmp_p / "configs"
            cfg_dir.mkdir()
            real_runner = Path(__file__).resolve().parent.parent / "run-phases.sh"
            (tmp_p / "run-phases.sh").write_text(real_runner.read_text(encoding="utf-8"), encoding="utf-8")
            repo = tmp_p / "demo"
            (repo / "control" / "phases").mkdir(parents=True)
            (repo / "control" / "inbox" / "pending").mkdir(parents=True)
            (repo / "report" / "state").mkdir(parents=True)
            (cfg_dir / "demo.env").write_text(f'PROJECT_ID="demo"\nREPO_DIR="{repo}"\n', encoding="utf-8")

            card_text = (
                "# 目标\n为接口新增健康检查字段\n\n"
                "# 允许改动\n- app/health.py\n\n"
                "# 必须遵守\n- 保持向后兼容\n\n"
                "# 完成证据\n- report/evidence/12-health-extra.md\n\n"
                "# 禁止\n- 禁止改动既有路由路径\n"
            )
            old_home = studio_service.os.environ.get("OMP_HOME")
            studio_service.os.environ["OMP_HOME"] = str(tmp_p)
            try:
                orch = studio_service.Orchestra()
                ctx = studio_service.Ctx(user_id="admin", conv_id="test", persona="default", is_admin=True, trace_id="t6")
                res = orch.directive(ctx, card_text, project="demo")
                self.assertTrue(res["ok"])
                self.assertEqual(res["phase"], "12-health-extra")
                draft_path = Path(res["path"])
                self.assertTrue(draft_path.is_file())
                self.assertIn("# 目标", draft_path.read_text(encoding="utf-8"))
            finally:
                if old_home is None:
                    studio_service.os.environ.pop("OMP_HOME", None)
                else:
                    studio_service.os.environ["OMP_HOME"] = old_home

    def test_worktree_status_and_git_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_dir = tmp_p / "configs"
            cfg_dir.mkdir()
            (tmp_p / "run-phases.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            repo = tmp_p / "demo"
            (repo / "control" / "phases").mkdir(parents=True)
            (repo / "report" / "state").mkdir(parents=True)
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@local"], cwd=str(repo), check=True, capture_output=True)
            (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
            (cfg_dir / "demo.env").write_text(f'PROJECT_ID="demo"\nREPO_DIR="{repo}"\n', encoding="utf-8")

            old_home = studio_service.os.environ.get("OMP_HOME")
            studio_service.os.environ["OMP_HOME"] = str(tmp_p)
            stopped_snap = {"user": {"available": False, "files": {}, "units": {}}, "system": {"available": False, "files": {}, "units": {}}}
            try:
                orch = studio_service.Orchestra()
                ctx = studio_service.Ctx(user_id="admin", conv_id="test", persona="default", is_admin=True, trace_id="t7")
                with patch.object(studio_service, "_collect_systemd_snapshot", return_value=stopped_snap):
                    st1 = orch.status(ctx, project="demo")
                self.assertTrue(st1["worktree"]["dirty"])
                self.assertGreaterEqual(st1["worktree"]["count"], 1)

                res = orch.git_commit(ctx, project="demo", message="feat: initial save")
                self.assertTrue(res["ok"])
                self.assertTrue(res["committed"])
                self.assertTrue(bool(res["sha"]))
                self.assertFalse(res["worktree"]["dirty"])

                res2 = orch.git_commit(ctx, project="demo")
                self.assertTrue(res2["ok"])
                self.assertFalse(res2["committed"])
            finally:
                if old_home is None:
                    studio_service.os.environ.pop("OMP_HOME", None)
                else:
                    studio_service.os.environ["OMP_HOME"] = old_home

if __name__ == "__main__":
    unittest.main()
