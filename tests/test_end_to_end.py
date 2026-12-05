"""端到端集成测试：CLI 子命令、HTTP 路由分发、脏数据降级、跨模块版本传播与反朴素反例。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ortho_kit_recall.catalog_recall import KitDocument, RecallBundle, RecallChannelHit
from ortho_kit_recall.cli import OrthoKitEngine, main as cli_main
from ortho_kit_recall.procedure_tagger import ProcedureRequisition, ProcedureTaggerService
from ortho_kit_recall.rank_harmonizer import RankHarmonizerService
from ortho_kit_recall.server import dispatch_request
from ortho_kit_recall.sterile_stock import SpecZScoreSummary, SterileLotRecord, StockClearance


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "e2e_ledger.sqlite3"
        self.engine = OrthoKitEngine(db_path=self.db_path)

    def tearDown(self) -> None:
        self.engine.close()
        self._tmpdir.cleanup()

    def test_cross_module_suspension_propagation_and_cache_invalidation(self) -> None:
        """TRAP-54 + SQLite WAL: 停售令经 M3 -> M4 -> M5 -> M6 -> M7 传播并作废陈旧缓存。"""
        req = {
            "requisition_id": "REQ-E2E-HIP",
            "procedure_text": "右侧股骨颈骨折初次生物型全髋关节置换术 THA 钛合金柄 52mm",
            "demand_qty": 7,
            "top_k": 3,
            "vendor_weights": {"V-AKMED": 0.5, "V-CHUNLI": 0.3, "V-WEIGAO": 0.2},
            "relevant_kit_ids": ["KIT-HIP-TI-01", "KIT-HIP-CER-02"],
        }
        r1 = self.engine.process_requisition(req)
        self.assertEqual(r1["quota_plan"]["status_code"], "OK")
        self.assertEqual(r1["quota_plan"]["cache_status"], "MISS")
        self.assertEqual(r1["quota_plan"]["allocated_total"], 7)
        self.assertTrue(r1["quota_plan"]["conserved_exact"])
        kits_before = [item["kit_id"] for item in r1["quota_plan"]["allocations"]]
        self.assertIn("KIT-HIP-TI-01", kits_before)

        r2 = self.engine.process_requisition(req)
        self.assertEqual(r2["quota_plan"]["cache_status"], "HIT")

        susp = self.engine.publish_suspension(
            {
                "rule_id": "RULE-E2E-HIP01-RECALL",
                "scope_type": "KIT",
                "target_id": "KIT-HIP-TI-01",
                "rule_type": "NATIONAL_RECALL",
                "priority": 100,
                "action": "BLOCK",
                "reason": "端到端应急召回拦截",
                "active": True,
            }
        )
        self.assertGreaterEqual(susp["invalidated_cache_entries"], 1)

        r3 = self.engine.process_requisition(req)
        self.assertEqual(r3["quota_plan"]["cache_status"], "INVALIDATED_RECOMPUTED")
        kits_after = [item["kit_id"] for item in r3["quota_plan"]["allocations"]]
        self.assertNotIn("KIT-HIP-TI-01", kits_after)
        self.assertIn("KIT-HIP-CER-02", kits_after)
        self.assertEqual(r3["quota_plan"]["allocated_total"], 7)

        blocked_ids = [b["kit_id"] for b in r3["compliance_receipt"]["blocked_kits"]]
        self.assertIn("KIT-HIP-TI-01", blocked_ids)

    def test_dirty_degraded_scenario_handles_ood_all_suspended_expired_and_offset(self) -> None:
        """涵盖 OOD 未知术式拒识、全停售空结果、灭菌过期拦截及大偏移量 Welford 与空相关集。"""
        report = self.engine.run_scenario_file("degraded_requisitions.json")
        self.assertEqual(report["processed_count"], 4)
        by_id = {item["requisition_id"]: item for item in report["results"]}

        self.assertEqual(by_id["REQ-DEG-OOD-001"]["quota_plan"]["status_code"], "OOD_REJECTED")
        self.assertEqual(by_id["REQ-DEG-OOD-001"]["compliance_receipt"]["metrics"]["evaluation_status"], "OOD_REJECTED")

        self.assertEqual(by_id["REQ-DEG-SUSP-002"]["quota_plan"]["status_code"], "ALL_SUSPENDED_EMPTY")
        self.assertEqual(
            by_id["REQ-DEG-SUSP-002"]["compliance_receipt"]["metrics"]["evaluation_status"],
            "ALL_SUSPENDED_EMPTY",
        )

        self.assertEqual(by_id["REQ-DEG-EXP-003"]["quota_plan"]["status_code"], "ZERO_STOCK_EMPTY")

        offset_res = by_id["REQ-DEG-OFFSET-004"]
        self.assertEqual(offset_res["quota_plan"]["status_code"], "OK")
        self.assertEqual(offset_res["compliance_receipt"]["metrics"]["evaluation_status"], "EMPTY_RELEVANT_SET")

    def test_http_dispatch_routes_and_optimistic_lock_conflict_409(self) -> None:
        status, health = dispatch_request(self.engine, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        status, routes = dispatch_request(self.engine, "GET", "/routes")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(routes["routes"]), 6)

        status, recall_res = dispatch_request(
            self.engine,
            "POST",
            "/api/recall",
            {
                "requisition_id": "REQ-HTTP-01",
                "procedure_text": "L4-L5腰椎滑脱后路椎弓根螺钉内固定 TLIF",
                "demand_qty": 4,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(recall_res["quota_plan"]["status_code"], "OK")

        # 第一次乐观锁更新成功 (v1 -> v2)
        status, ok_upd = dispatch_request(
            self.engine,
            "POST",
            "/api/licenses/update",
            {
                "license_id": "GXZZ-20233130519",
                "expected_version": 1,
                "new_status": "SUSPENDED",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(ok_upd["license"]["version"], 2)

        # 使用陈旧版本 v1 再次提交返回 409 Conflict
        status, conflict = dispatch_request(
            self.engine,
            "POST",
            "/api/licenses/update",
            {
                "license_id": "GXZZ-20233130519",
                "expected_version": 1,
                "new_status": "ACTIVE",
            },
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"], "OPTIMISTIC_LOCK_CONFLICT")

        status, audit_data = dispatch_request(self.engine, "GET", "/api/audit?limit=10")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(audit_data["audit_summary"]["total_receipts"], 1)

    def test_cli_subcommands_demo_degraded_recall_suspend_audit(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--db", str(self.db_path), "recall", "--procedure", "全膝置换 TKA", "--demand-qty", "3"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["quota_plan"]["status_code"], "OK")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(
                [
                    "--db",
                    str(self.db_path),
                    "suspend",
                    "--rule-id",
                    "RULE-CLI-01",
                    "--scope-type",
                    "KIT",
                    "--target-id",
                    "KIT-KNEE-PS-01",
                    "--priority",
                    "90",
                    "--reason",
                    "CLI 应急停售",
                ]
            )
        self.assertEqual(rc2, 0)

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = cli_main(["--db", str(self.db_path), "audit"])
        self.assertEqual(rc3, 0)
        audit_json = json.loads(buf3.getvalue())
        self.assertGreaterEqual(audit_json["audit_summary"]["total_receipts"], 1)

    def test_composite_lumbar_fusion_set_quota_and_suspension_recall_entry(self) -> None:
        """腰椎融合术成套配额：螺钉+融合器互补成套，组件停售时整套同步改判且召回入口可见。"""
        req = {
            "requisition_id": "REQ-E2E-LUMBAR-SET",
            "procedure_text": "L4-L5腰椎滑脱后路椎弓根螺钉内固定及TLIF椎间融合术",
            "demand_qty": 4,
            "top_k": 5,
            "scheduled_date": "2026-07-05",
        }
        r1 = self.engine.process_requisition(req)
        plan1 = r1["quota_plan"]
        self.assertEqual(plan1["status_code"], "OK")
        # 最终配额以能完整成台的套数为准：4 台 = 4 螺钉 + 4 融合器，而非替代品拆分
        self.assertEqual(plan1["allocated_total"], 4)
        set_plan1 = plan1["set_plan"]
        self.assertIsNotNone(set_plan1)
        self.assertEqual(set_plan1["status"], "SET_COMPLETE")
        self.assertEqual(set_plan1["complete_sets"], 4)
        by_role = {role["role_id"]: role for role in set_plan1["roles"]}
        self.assertEqual(by_role["pedicle_screw"]["allocated_qty"], 4)
        self.assertEqual(by_role["interbody_cage"]["allocated_qty"], 4)

        r2 = self.engine.process_requisition(req)
        self.assertEqual(r2["quota_plan"]["cache_status"], "HIT")
        self.assertEqual(r2["quota_plan"]["set_plan"]["status"], "SET_COMPLETE")

        # 任一组件停售 -> 整套状态同步改判，召回入口可见，配额改派备选融合器
        self.engine.publish_suspension(
            {
                "rule_id": "RULE-E2E-CAGE02-RECALL",
                "scope_type": "KIT",
                "target_id": "KIT-SPINE-CAGE-02",
                "rule_type": "NATIONAL_RECALL",
                "priority": 100,
                "action": "BLOCK",
                "reason": "融合器涂层应急召回",
                "active": True,
            }
        )
        r3 = self.engine.process_requisition(req)
        plan3 = r3["quota_plan"]
        self.assertEqual(plan3["cache_status"], "INVALIDATED_RECOMPUTED")
        set_plan3 = plan3["set_plan"]
        self.assertEqual(set_plan3["status"], "SET_REASSIGNED")
        self.assertEqual(set_plan3["complete_sets"], 4)
        recall_kits = [entry["kit_id"] for entry in set_plan3["recall_entries"]]
        self.assertIn("KIT-SPINE-CAGE-02", recall_kits)
        allocated_kits = [item["kit_id"] for item in plan3["allocations"]]
        self.assertIn("KIT-SPINE-CAGE-05", allocated_kits)
        self.assertNotIn("KIT-SPINE-CAGE-02", allocated_kits)

    def test_composite_shortage_hold_or_release_depends_on_schedule(self) -> None:
        """短缺组件排程内可补齐则占住互补组件，无法补齐则释放并改派成套配额。"""
        base_req = {
            "requisition_id": "REQ-E2E-LUMBAR-BIG",
            "procedure_text": "L4-L5腰椎滑脱后路椎弓根螺钉内固定及TLIF椎间融合术",
            "demand_qty": 20,
            "top_k": 5,
        }
        early = self.engine.process_requisition({**base_req, "scheduled_date": "2026-06-15"})
        early_set = early["quota_plan"]["set_plan"]
        self.assertEqual(early_set["status"], "SET_REASSIGNED")
        self.assertEqual(early_set["complete_sets"], 16)
        self.assertEqual(early_set["released_sets"], 4)
        early_roles = {role["role_id"]: role for role in early_set["roles"]}
        self.assertEqual(early_roles["pedicle_screw"]["released_qty"], 4)
        self.assertEqual(early_roles["interbody_cage"]["status"], "ROLE_SHORT_BOTTLENECK")

        late = self.engine.process_requisition({**base_req, "scheduled_date": "2026-07-05"})
        late_set = late["quota_plan"]["set_plan"]
        self.assertEqual(late_set["status"], "SET_PARTIAL_HOLD")
        self.assertEqual(late_set["complete_sets"], 20)
        self.assertEqual(late_set["held_sets"], 4)
        late_roles = {role["role_id"]: role for role in late_set["roles"]}
        self.assertEqual(late_roles["pedicle_screw"]["held_qty"], 4)
        self.assertEqual(late_roles["pedicle_screw"]["status"], "ROLE_HOLD_PENDING_RESTOCK")
        # 排程日属于缓存指纹：不同排程各自重算而非误命中
        self.assertEqual(early["quota_plan"]["cache_status"], "MISS")
        self.assertEqual(late["quota_plan"]["cache_status"], "MISS")

    def test_composite_role_coverage_survives_top_k_truncation(self) -> None:
        """复合术式召回须识别全部互补组件角色：top_k=3 截断不得挤占必需组件角色。"""
        req = {
            "requisition_id": "REQ-E2E-LUMBAR-TOPK",
            "procedure_text": "L4-L5腰椎滑脱后路椎弓根螺钉内固定及TLIF椎间融合术",
            "demand_qty": 6,
            "top_k": 3,
            "scheduled_date": "2026-06-15",
        }
        res = self.engine.process_requisition(req)
        plan = res["quota_plan"]
        self.assertEqual(plan["status_code"], "OK")
        set_plan = plan["set_plan"]
        self.assertEqual(set_plan["status"], "SET_COMPLETE")
        self.assertEqual(set_plan["complete_sets"], 6)
        covered_roles = {role["role_id"] for role in set_plan["roles"] if role["kit_ids"]}
        self.assertEqual(covered_roles, {"pedicle_screw", "interbody_cage"})

    def test_anti_naive_counterexample_linear_sum_fails_under_scale_while_rrf_holds(self) -> None:
        """反朴素反例（TRAP-50）：朴素线性加权在 BM25 放大 50 倍时发生排序翻转，而 RRF/分位数融合稳健不变。"""
        docs = {
            "KIT-VEC-BEST": KitDocument("KIT-VEC-BEST", "主荐全髋包", "hip", "arthroplasty", "titanium", "V-AKMED", "L1", ("全髋",), (1.0,)),
            "KIT-LEX-NOISY": KitDocument("KIT-LEX-NOISY", "次荐全髋包", "hip", "arthroplasty", "ceramic", "V-CHUNLI", "L2", ("全髋",), (1.0,)),
        }
        lex_base = (
            RecallChannelHit("KIT-LEX-NOISY", "bm25", 1.20, 1),
            RecallChannelHit("KIT-VEC-BEST", "bm25", 1.00, 2),
        )
        vec_hits = (
            RecallChannelHit("KIT-VEC-BEST", "vector", 0.98, 1),
            RecallChannelHit("KIT-LEX-NOISY", "vector", 0.45, 2),
        )
        # 朴素线性加权（0.5*bm25 + 0.5*vector）：原始尺度下 KIT-VEC-BEST 胜，BM25 放大 50 倍后被劫持翻转
        naive_base_vec = 0.5 * 1.00 + 0.5 * 0.98
        naive_base_lex = 0.5 * 1.20 + 0.5 * 0.45
        self.assertGreater(naive_base_vec, naive_base_lex)

        naive_amp_vec = 0.5 * (1.00 * 50.0) + 0.5 * 0.98
        naive_amp_lex = 0.5 * (1.20 * 50.0) + 0.5 * 0.45
        self.assertGreater(naive_amp_lex, naive_amp_vec)

        # 本引擎 RRF/分位数融合在放大 50 倍前后排序完全一致
        harm = RankHarmonizerService()
        tagged = ProcedureTaggerService().tag_requisition(
            ProcedureRequisition(requisition_id="REQ-ANTI", procedure_text="全髋关节置换")
        )
        clearances = {
            kid: StockClearance(
                kid,
                True,
                10,
                (SterileLotRecord(f"L-{kid}", kid, "2027-06-01", 10, "A", 52.0),),
                (),
                SpecZScoreSummary(1, 52.0, 0.0, 0.0, 0.0, True, True),
                None,
                None,
            )
            for kid in docs
        }
        b1 = RecallBundle("REQ-ANTI", lex_base, vec_hits, docs, 0.98, 1.0)
        b2 = RecallBundle(
            "REQ-ANTI",
            tuple(RecallChannelHit(h.kit_id, h.channel, h.raw_score * 50.0, h.rank) for h in lex_base),
            vec_hits,
            docs,
            0.98,
            1.0,
        )
        r1 = harm.harmonize(tagged, b1, clearances, top_k=2)
        r2 = harm.harmonize(tagged, b2, clearances, top_k=2)
        self.assertEqual([c.kit_id for c in r1.ranked_kits], [c.kit_id for c in r2.ranked_kits])


if __name__ == "__main__":
    unittest.main()
