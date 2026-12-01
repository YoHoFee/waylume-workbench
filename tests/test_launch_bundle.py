import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

import dashboardctl
import server
import workflow


class LaunchBundleAndConstraintTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patchers = [
            patch.object(dashboardctl, "ROOT", self.root),
            patch.object(dashboardctl, "STORE", self.root / "store.json"),
            patch.object(dashboardctl, "LOCK", self.root / ".store.lock"),
            patch.object(dashboardctl, "EVENTS", self.root / "events.jsonl"),
            patch.object(dashboardctl, "UPLOADS", self.root / "sources" / "uploads"),
            patch.object(server, "STORE", self.root / "store.json"),
        ]
        for p in self.patchers:
            p.start()
        dashboardctl.atomic_write({"schema_version": 1, "revision": 1, "records": []})
        # Write scope catalog
        (self.root / "scope-catalog.json").write_text(json.dumps({
            "version": 1,
            "revision": 3,
            "scopes": [{
                "id": "SCOPE-SIM",
                "name": "模拟音乐模块",
                "status": "confirmed",
                "version": 2,
                "in_scope": ["播放控制", "提示词界面"],
                "out_of_scope": ["支付模块"],
                "related_ids": ["SIM-REQ-1"],
            }],
        }, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.temp.cleanup()

    def _seed_scenario(self):
        it_target = dashboardctl.create_iteration("v99.0", "99.0 模拟版本", description="验证强注入", iteration_id="ITER-SIM-99")["iteration"]
        it_other = dashboardctl.create_iteration("v98.0", "98.0 旧版本", iteration_id="ITER-SIM-98")["iteration"]

        # Archive materials: global, target iteration (link + password + local file), other iteration (must not leak!)
        dashboardctl.add_source_link("https://api.example.com/v1", name="全局接口规范", scope="global", slot="api_doc")
        prd = dashboardctl.add_source_link("https://doc.example.com/prd99", name="99.0 需求文档", scope="iteration", iteration_id=it_target["id"], slot="requirement_doc")["source"]
        dashboardctl.update_source(prd["id"], note="仅看第3节", note_masked=False)
        design = dashboardctl.add_source_link("https://codesign.example.com/99", name="99.0 高保真原型", scope="iteration", iteration_id=it_target["id"], slot="prototype")["source"]
        dashboardctl.update_source(design["id"], note="访问密码：SIM9988", note_masked=True)

        local_doc = self.root / "sample_spec.md"
        local_doc.write_text("# 99.0 规格补充\n- 关键约束：字体 15px\n", encoding="utf-8")
        dashboardctl.add_source_file(local_doc.name, local_doc.read_bytes(), name="99.0 本地补充说明", scope="iteration", iteration_id=it_target["id"], slot="supplementary")

        # Noise material from another iteration
        dashboardctl.add_source_link("https://doc.example.com/old98", name="98.0 过期PRD", scope="iteration", iteration_id=it_other["id"], slot="requirement_doc")

        # Create simulated requirement assigned to ITER-SIM-99
        db = dashboardctl.load_store()
        rec = dashboardctl.normalize_record({
            "id": "SIM-REQ-1",
            "type": "work",
            "title": "模拟需求：支持强注入与无缝交接",
            "status": "developing",
            "iteration_id": it_target["id"],
            "related_ids": ["SCOPE-SIM"],
            "handoff": {
                "goal": "实现跨 Agent 强注入交付",
                "verified": "数据结构已确认",
                "unverified": "新会话验证待执行",
                "next_step": "读取资料馆并实现核心逻辑",
                "acceptance": "交接后零丢资料",
            },
        })
        db["records"].append(rec)
        db["revision"] = int(db.get("revision", 0)) + 1
        dashboardctl.atomic_write(db)

        # Add task-level attachment & pending followup
        dashboardctl.add_record_attachment("SIM-REQ-1", "pm_note.txt", b"PM decision: keep 4px grid", summary="PM 评审纪要", actor="user")
        dashboardctl.add_followup("SIM-REQ-1", "请核实字体大小是否为 15px")
        dashboardctl.workflow_start("SIM-REQ-1", template_id="dev-standard", stage="development", actor_role="lead", actor="lead")
        return it_target, it_other

    def test_launch_bundle_strong_injects_version_archive_scope_attachments_and_followups(self):
        self._seed_scenario()
        bundle = dashboardctl.launch_bundle("SIM-REQ-1", role="dev")

        self.assertEqual(bundle["record_summary"]["id"], "SIM-REQ-1")
        self.assertEqual(bundle["record_summary"]["iteration_id"], "ITER-SIM-99")
        self.assertEqual(len(bundle["pending_followups"]), 1)

        # Archive materials: contains 1 global + 3 iteration-99 materials, ZERO from iteration-98
        iter_names = {m["name"] for m in bundle["archive"]["iteration_materials"]}
        global_names = {m["name"] for m in bundle["archive"]["global_materials"]}
        self.assertEqual(global_names, {"全局接口规范"})
        self.assertEqual(iter_names, {"99.0 需求文档", "99.0 高保真原型", "99.0 本地补充说明"})
        self.assertNotIn("98.0 过期PRD", bundle["prompt_markdown"])

        # Local path & password note are present in prompt
        local_mat = next(m for m in bundle["archive"]["iteration_materials"] if m["name"] == "99.0 本地补充说明")
        self.assertTrue(Path(local_mat["local_path"]).is_file())
        self.assertIn(local_mat["local_path"], bundle["prompt_markdown"])
        self.assertIn("访问密码：SIM9988", bundle["prompt_markdown"])

        # Task attachment local path & scope & handoff & workflow & commands present
        self.assertEqual(len(bundle["attachments"]["task_attachments"]), 1)
        self.assertTrue(Path(bundle["attachments"]["task_attachments"][0]["local_path"]).is_file())
        self.assertEqual(bundle["scope"]["matches"][0]["id"], "SCOPE-SIM")
        self.assertIn("禁止越界（out_of_scope）: 支付模块", bundle["prompt_markdown"])
        self.assertIn("claim-followups", bundle["prompt_markdown"])
        self.assertIn("agent-claim SIM-REQ-1", bundle["prompt_markdown"])

        # Dispatch card also carries revision, iteration, archive & followup count
        card = dashboardctl.dispatch_card("SIM-REQ-1")
        self.assertEqual(card["iteration_id"], "ITER-SIM-99")
        self.assertEqual(card["pending_followup_count"], 1)
        self.assertEqual(card["archive"]["iteration_count"], 3)
        self.assertEqual(card["archive"]["global_count"], 1)
        self.assertIn("launch-bundle SIM-REQ-1", card["launch_bundle_command"])

    def test_cross_host_sessions_and_followup_completion_gate(self):
        self._seed_scenario()
        rev = dashboardctl.load_store()["records"][0]["revision"]

        # Non-Codex hosts (Gemini / DSH) can claim via env var or explicit session_id
        with patch.dict(os.environ, {"AGY_CONVERSATION_ID": "gemini-conv-12345678"}, clear=False):
            claimed = dashboardctl.agent_claim("SIM-REQ-1", rev, agent_name="gemini-dev")
            self.assertEqual(claimed["record"]["current_agent_session_id"], "gemini-conv-12345678")
            rev = claimed["revision"]

        # Followup closure gate blocks outcome=success while pending followup exists
        with self.assertRaisesRegex(ValueError, "pending_followups_unhandled"):
            dashboardctl.add_progress("SIM-REQ-1", "已完成全部开发", result=True, outcome="success", status_line="开发完成")

        # Claim & finish followup, then task-result succeeds
        fu = dashboardctl.claim_followups(claimed_by="gemini-dev")["claimed"][0]
        dashboardctl.finish_followup(fu["id"], "已确认字体为 15px", "success")

        done = dashboardctl.add_progress("SIM-REQ-1", "已完成开发并处理追问", result=True, outcome="success", status_line="开发完成且追问已闭环")
        self.assertEqual(done["record"]["status_line"], "开发完成且追问已闭环")

        with patch.dict(os.environ, {"AGY_CONVERSATION_ID": "gemini-conv-12345678"}, clear=False):
            rel = dashboardctl.agent_release("SIM-REQ-1", done["record"]["revision"])
            self.assertIsNone(rel["record"]["current_agent_session_id"])

        # Another host (DSH) can pick up seamlessly after release
        with patch.dict(os.environ, {"DSH_SESSION_ID": "dsh-session-87654321"}, clear=False):
            reclaimed = dashboardctl.agent_claim("SIM-REQ-1", rel["revision"], agent_name="dsh-auditor")
            self.assertEqual(reclaimed["record"]["current_agent_session_id"], "dsh-session-87654321")
            self.assertEqual(reclaimed["record"]["last_agent_session_id"], "gemini-conv-12345678")

    def test_http_launch_bundle_endpoint_json_and_prompt(self):
        self._seed_scenario()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/items/SIM-REQ-1/launch-bundle?role=dev&format=json") as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["record_summary"]["id"], "SIM-REQ-1")
                self.assertEqual(len(data["archive"]["iteration_materials"]), 3)
            with urlopen(f"http://127.0.0.1:{port}/api/items/SIM-REQ-1/launch-bundle?role=dev&format=prompt") as resp:
                self.assertEqual(resp.status, 200)
                md = resp.read().decode("utf-8")
                self.assertIn("# 知途工作台 · 任务发射包 [SIM-REQ-1]", md)
                self.assertIn("访问密码：SIM9988", md)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_idempotent_release_after_advance_and_lock_protection(self):
        self._seed_scenario()
        with patch.dict(os.environ, {"AGY_CONVERSATION_ID": "dev-sess-12345678"}, clear=False):
            dashboardctl.workflow_claim("SIM-REQ-1", actor_role="dev", actor="dev-a", session_id="dev-sess-12345678")
            dashboardctl.workflow_submit("SIM-REQ-1", {"dev_summary": "done", "branch": "local/sim", "self_check": "ok"},
                                         actor_role="dev", actor="dev-a")
            adv = dashboardctl.workflow_advance("SIM-REQ-1", actor_role="dev", actor="dev-a")
            self.assertEqual(adv["workflow"]["stage"], "audit_response")
            # Repeating workflow_release and agent_release after advance succeeds idempotently
            rel_wf = dashboardctl.workflow_release("SIM-REQ-1", actor_role="dev", actor="dev-a", session_id="dev-sess-12345678")
            self.assertTrue(rel_wf.get("already_unlocked"))
            rel_ag = dashboardctl.agent_release("SIM-REQ-1")
            self.assertTrue(rel_ag.get("already_released"))

        # Lock stealing by a different active owner is still blocked
        with patch.dict(os.environ, {"DSH_SESSION_ID": "auditor-sess-87654321"}, clear=False):
            dashboardctl.agent_claim("SIM-REQ-1", rel_ag["revision"], agent_name="auditor-b")
        with patch.dict(os.environ, {"AGY_CONVERSATION_ID": "dev-sess-12345678"}, clear=False):
            with self.assertRaisesRegex(ValueError, "agent_owner_conflict"):
                dashboardctl.agent_release("SIM-REQ-1")

    def test_atomic_accept_and_stage_done_across_stages(self):
        self._seed_scenario()

        # 1. Dev uses atomic accept -> receives launch_bundle + fresh revision + stage lock + claimed followup
        accepted = dashboardctl.agent_accept("SIM-REQ-1", actor="dev-one", session_id="dev-session-11112222")
        self.assertEqual(accepted["role"], "dev")
        self.assertEqual(len(accepted["claimed_followup_ids"]), 1)
        self.assertEqual(accepted["record"]["current_agent_session_id"], "dev-session-11112222")
        self.assertEqual(accepted["record"]["workflow"]["lock"]["role"], "dev")
        self.assertEqual(accepted["launch_bundle"]["record_summary"]["revision"], accepted["revision"])

        # 2. Dev finishes development stage atomically via stage_done --advance
        dev_done = dashboardctl.agent_stage_done(
            "SIM-REQ-1",
            summary="开发自测完成并闭环字体追问，待审计",
            message="已完成 3x 倍速与 #2A7FFF 波形配色方案",
            actor="dev-one",
            session_id="dev-session-11112222",
            outputs={"dev_summary": "方案完整", "branch": "local/sim-99", "self_check": "已核对全套资料"},
            handoff_patch={"verified": "开发阶段已验证", "next_step": "进入静态审计"},
            default_followup_result="已按要求确认 15px 约束",
            advance=True,
        )
        self.assertTrue(dev_done["advanced"])
        self.assertTrue(dev_done["lock_released"])
        self.assertTrue(dev_done["lease_released"])
        self.assertEqual(len(dev_done["handled_followup_ids"]), 1)
        self.assertEqual(dev_done["record"]["workflow"]["stage"], "audit_response")
        self.assertEqual(dev_done["record"]["workflow"]["substage"], "audit")
        self.assertEqual(dev_done["record"]["status_line"], "开发自测完成并闭环字体追问，待审计")
        self.assertIsNone(dev_done["record"]["current_agent_session_id"])

        # 3. Auditor accepts audit_response (4a) -> stage_done submits audit_report without advance -> moves to substage response
        audit_acc = dashboardctl.agent_accept("SIM-REQ-1", actor="auditor-two", session_id="aud-session-33334444")
        self.assertEqual(audit_acc["role"], "auditor")
        audit_done = dashboardctl.agent_stage_done(
            "SIM-REQ-1",
            summary="静态审计报告已提交（ADVISORY），待开发回应",
            message="提交静态审计报告",
            role="auditor",
            actor="auditor-two",
            session_id="aud-session-33334444",
            outputs={"audit_report": "# 审计报告\n\n| 项目 | 内容 |\n| --- | --- |\n| 结论 | ADVISORY: 无阻塞 |"},
        )
        self.assertFalse(audit_done["advanced"])
        self.assertEqual(audit_done["record"]["workflow"]["stage"], "audit_response")
        self.assertEqual(audit_done["record"]["workflow"]["substage"], "response")

        # 4. Dev accepts 4b -> stage_done submits dev_response + advance -> moves to acceptance
        resp_acc = dashboardctl.agent_accept("SIM-REQ-1", role="dev", actor="dev-one", session_id="dev-session-11112222")
        dashboardctl.agent_stage_done(
            "SIM-REQ-1",
            summary="开发回应已提交，待 Lead 推进至 PM 验收",
            message="逐条采纳审计建议",
            role="dev",
            actor="dev-one",
            session_id="dev-session-11112222",
            outputs={"dev_response": "# 开发回应\n\n| 序号 | 决定 |\n| --- | --- |\n| 1 | 采纳 |"},
        )
        dashboardctl.workflow_advance("SIM-REQ-1", actor_role="lead", actor="lead")

        # 5. PM accepts & advances to delivery, then stays blocked from auto-close at delivery
        dashboardctl.agent_accept("SIM-REQ-1", role="pm", actor="pm-three", session_id="pm-session-55556666")
        pm_done = dashboardctl.agent_stage_done(
            "SIM-REQ-1",
            summary="PM 验收通过，等待用户手动交付",
            message="验收全部通过",
            role="pm",
            actor="pm-three",
            session_id="pm-session-55556666",
            outputs={"pm_acceptance": "PM 验收通过"},
            advance=True,
            outcome="success",
        )
        self.assertEqual(pm_done["record"]["workflow"]["stage"], "delivery")
        self.assertEqual(pm_done["record"]["workflow"]["stage_status"], "active")
        self.assertEqual(pm_done["record"]["status"], "pending_release")

    def test_global_fallback_paths_snapshots_keywords_bug_detail_and_sync_iteration(self):
        # 1. Global image + external doc snapshot in archive
        upload_file = dashboardctl.UPLOADS / "global-img.png"
        upload_file.parent.mkdir(parents=True, exist_ok=True)
        upload_file.write_bytes(b"fake-png")
        snap_md = dashboardctl.UPLOADS / "kdocs-snap.md"
        snap_md.write_text("# AI音乐接口摘要\n- GET /bgm/list", encoding="utf-8")

        db = dashboardctl.load_store()
        db["sources"] = [
            {
                "id": "src-global-img",
                "name": "全局参考图",
                "slot": "other",
                "scope": "global",
                "active": True,
                "filename": "global-img.png",
                "managed_file_id": "global-img.png",
            },
            {
                "id": "src-global-doc",
                "name": "背景音乐 Kdocs API",
                "slot": "api_doc",
                "scope": "global",
                "active": True,
                "url": "https://www.kdocs.cn/example",
                "snapshot_path": str(snap_md),
                "snapshot_md": "提供 BGM 列表与分类筛选字段说明",
            },
        ]
        # 2. Scope catalog with keyword match
        (self.root / "scope-catalog.json").write_text(json.dumps({
            "revision": 1,
            "scopes": [{
                "id": "SCOPE-MUSIC",
                "name": "AI音乐模块",
                "status": "confirmed",
                "version": 1,
                "in_scope": ["AICreareBackgroundMusic/*"],
                "out_of_scope": ["Payment/*"],
                "related_ids": [],
                "keywords": ["AI音乐", "BGM"],
                "evidence": [{"type": "requirement", "date": "2026-11-30", "reference": "REQ", "summary": "AI音乐"}],
            }],
        }, ensure_ascii=False), encoding="utf-8")
        # 3. Bug record without iteration_id and with dirty expected/actual prefix
        db["records"].append({
            "id": "BUG-UX-1",
            "type": "bug",
            "title": "【相册】AI音乐勾选异常",
            "status": "pending",
            "bug_detail": {"expected": "】\n2、保持选中状态", "actual": "】：未保留"},
        })
        dashboardctl.atomic_write(db)

        bundle = dashboardctl.launch_bundle("BUG-UX-1", role="dev")
        prompt = bundle["prompt_markdown"]
        self.assertIn(str(upload_file), prompt)
        self.assertIn(str(snap_md), prompt)
        self.assertIn("提供 BGM 列表与分类筛选字段说明", prompt)
        self.assertIn("AI音乐模块", prompt)
        self.assertIn("AICreareBackgroundMusic/*", prompt)
        self.assertNotIn("】\\n2、保持选中状态", prompt)
        self.assertIn("2、保持选中状态", prompt)

        # 4. cmd_sync_bugs accepts iteration_id and preserves it across subsequent refreshes
        db2 = dashboardctl.load_store()
        db2.setdefault("iterations", []).append({"id": "iter-sim-1", "title": "13.4.2", "version_tag": "13.4.2", "status": "active"})
        dashboardctl.atomic_write(db2)
        snap_ts = "2026-12-01T08:50:00+08:00"
        snap_file = Path(self.temp.name) / "bug_iter_snap.json"
        snap_file.write_text(json.dumps({
            "last_successful_snapshot_at": snap_ts,
            "stale": False,
            "last_attempt": {
                "result": "succeeded",
                "stale": False,
                "captured_at": snap_ts,
                "filter": "我负责的",
                "verification": "matched self owner, complete=true, all pages returned",
                "reported_total": 1,
                "unique_ids": 1,
                "pages_read": 1,
            },
            "bugs": [{"id": "BUG-UX-2", "title": "带版本BUG", "status": "处理中", "triage": "需我方修复", "iteration_id": "iter-sim-1"}],
        }, ensure_ascii=False), encoding="utf-8")
        dashboardctl.cmd_sync_bugs(type("Args", (), {"state": str(snap_file)})())
        synced = dashboardctl._find_record(dashboardctl.load_store(), "BUG-UX-2")
        self.assertEqual(synced.get("iteration_id"), "iter-sim-1")
        # Next snapshot omits iteration_id -> existing iteration_id must be preserved
        snap_file.write_text(json.dumps({
            "last_successful_snapshot_at": snap_ts,
            "stale": False,
            "last_attempt": {
                "result": "succeeded",
                "stale": False,
                "captured_at": snap_ts,
                "filter": "我负责的",
                "verification": "matched self owner, complete=true, all pages returned",
                "reported_total": 1,
                "unique_ids": 1,
                "pages_read": 1,
            },
            "bugs": [{"id": "BUG-UX-2", "title": "带版本BUG", "status": "处理中", "triage": "需我方修复"}],
        }, ensure_ascii=False), encoding="utf-8")
        dashboardctl.cmd_sync_bugs(type("Args", (), {"state": str(snap_file)})())
        synced_again = dashboardctl._find_record(dashboardctl.load_store(), "BUG-UX-2")
        self.assertEqual(synced_again.get("iteration_id"), "iter-sim-1")
