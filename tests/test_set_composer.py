"""M6 复合术式互补组件成套配额编排单元测试（短板制约 / 占住释放 / 停售联动改判）。"""

from __future__ import annotations

import unittest

from ortho_kit_recall.core import ImplantLedger, default_data_dir, load_json_file
from ortho_kit_recall.license_sentinel import LicenseSentinelService
from ortho_kit_recall.license_sentinel.contracts import LicenseVerdict
from ortho_kit_recall.quota_selector import (
    CompositeContext,
    CompositeSetAllocator,
    CompositeSetSpec,
    QuotaSelectorService,
    RestockInfo,
)
from ortho_kit_recall.rank_harmonizer import HarmonizedRanking, RankedKitCandidate


def _lumbar_spec(screw_units: int = 1, cage_units: int = 1) -> CompositeSetSpec:
    return CompositeSetSpec.from_dict(
        {
            "set_id": "SET-LUMBAR-FUSION",
            "procedure_family": "spinal_fixation",
            "anatomy": "lumbar",
            "roles": [
                {
                    "role_id": "pedicle_screw",
                    "units_per_case": screw_units,
                    "required": True,
                    "kit_ids": ["KIT-SPINE-PED-01", "KIT-SPINE-PED-04"],
                },
                {
                    "role_id": "interbody_cage",
                    "units_per_case": cage_units,
                    "required": True,
                    "kit_ids": ["KIT-SPINE-CAGE-02", "KIT-SPINE-CAGE-05"],
                },
            ],
        }
    )


def _make_candidate(kit_id: str, vendor_id: str, available_qty: int, fused_score: float) -> RankedKitCandidate:
    return RankedKitCandidate(
        kit_id=kit_id,
        title=f"手术包 {kit_id}",
        vendor_id=vendor_id,
        anatomy="lumbar",
        bm25_rank=1,
        vector_rank=1,
        bm25_raw=5.0,
        vector_raw=0.9,
        rrf_score=0.9,
        quantile_score=0.9,
        fused_score=fused_score,
        raw_fit_prob=0.85,
        calibrated_prob=0.75,
        available_qty=available_qty,
        spec_z_score=0.1,
    )


def _make_verdict(kit_id: str, allowed: bool = True, action: str = "ALLOW") -> LicenseVerdict:
    return LicenseVerdict(
        kit_id=kit_id,
        license_id=f"LIC-{kit_id}",
        allowed=allowed,
        verdict_action=action,
        winning_rule_id=None if allowed else "RULE-RECALL-01",
        winning_priority=0 if allowed else 100,
        reason="资质有效" if allowed else "国家药监局应急召回令",
        matched_rule_ids=(),
        blocked_lot_ids=(),
        license_version=1,
    )


def _allowed_verdicts(*kit_ids: str) -> dict[str, LicenseVerdict]:
    return {kid: _make_verdict(kid) for kid in kit_ids}


class TestCompositeSetAllocator(unittest.TestCase):
    """成套配额编排：互补组件按套分配而非替代品分台。"""

    def setUp(self) -> None:
        self.allocator = CompositeSetAllocator()

    def test_complements_form_complete_sets_not_substitute_split(self) -> None:
        """螺钉与融合器为互补组件：4 台需求 = 4 螺钉 + 4 融合器，而非 4 台在两类间拆分。"""
        spec = _lumbar_spec()
        candidates = (
            _make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),
            _make_candidate("KIT-SPINE-CAGE-02", "V-SANYOU", 8, 0.80),
        )
        plan = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=4,
            verdicts=_allowed_verdicts("KIT-SPINE-PED-01", "KIT-SPINE-CAGE-02"),
            replenishment={},
            scheduled_date="2026-06-15",
        )
        self.assertEqual(plan.status, "SET_COMPLETE")
        self.assertEqual(plan.complete_sets, 4)
        self.assertEqual(plan.complete_sets_now, 4)
        self.assertFalse(plan.restock_pending)
        by_kit = {c.kit_id: c for c in plan.components}
        self.assertEqual(by_kit["KIT-SPINE-PED-01"].allocated_qty, 4)
        self.assertEqual(by_kit["KIT-SPINE-CAGE-02"].allocated_qty, 4)
        # 成套模式整数配套，不存在替代品拆分后的舍入误差
        self.assertEqual(sum(c.allocated_qty for c in plan.components), 4 * spec.total_units_per_set())

    def test_bottleneck_role_limits_complete_sets_and_releases_complements(self) -> None:
        """最终配额以能完整成台的套数为准并受短板库存制约；无法补齐时释放占住组件。"""
        spec = _lumbar_spec()
        candidates = (
            _make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),
            _make_candidate("KIT-SPINE-CAGE-02", "V-SANYOU", 3, 0.80),
        )
        plan = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=6,
            verdicts=_allowed_verdicts("KIT-SPINE-PED-01", "KIT-SPINE-CAGE-02"),
            replenishment={},
            scheduled_date="2026-06-15",
        )
        self.assertEqual(plan.status, "SET_REASSIGNED")
        self.assertEqual(plan.complete_sets, 3)
        self.assertEqual(plan.bottleneck_role, "interbody_cage")
        self.assertEqual(plan.released_sets, 3)
        by_role = {r.role_id: r for r in plan.roles}
        self.assertEqual(by_role["interbody_cage"].status, "ROLE_SHORT_BOTTLENECK")
        self.assertEqual(by_role["pedicle_screw"].status, "ROLE_RELEASED")
        self.assertEqual(by_role["pedicle_screw"].released_qty, 3)
        by_kit = {c.kit_id: c for c in plan.components}
        self.assertEqual(by_kit["KIT-SPINE-PED-01"].allocated_qty, 3)
        self.assertEqual(by_kit["KIT-SPINE-CAGE-02"].allocated_qty, 3)

    def test_restock_within_schedule_holds_complementary_components(self) -> None:
        """短板组件排程内可补齐：其余组件占住待齐套，最终配额计入补齐后台次。"""
        spec = _lumbar_spec()
        candidates = (
            _make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),
            _make_candidate("KIT-SPINE-CAGE-02", "V-SANYOU", 3, 0.80),
        )
        plan = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=6,
            verdicts=_allowed_verdicts("KIT-SPINE-PED-01", "KIT-SPINE-CAGE-02"),
            replenishment={"KIT-SPINE-CAGE-02": RestockInfo("KIT-SPINE-CAGE-02", "2026-06-20", 5)},
            scheduled_date="2026-06-25",
        )
        self.assertEqual(plan.status, "SET_PARTIAL_HOLD")
        self.assertTrue(plan.restock_pending)
        self.assertEqual(plan.complete_sets_now, 3)
        self.assertEqual(plan.complete_sets, 6)
        self.assertEqual(plan.held_sets, 3)
        by_role = {r.role_id: r for r in plan.roles}
        self.assertEqual(by_role["pedicle_screw"].status, "ROLE_HOLD_PENDING_RESTOCK")
        self.assertEqual(by_role["pedicle_screw"].held_qty, 3)
        by_kit = {c.kit_id: c for c in plan.components}
        self.assertEqual(by_kit["KIT-SPINE-CAGE-02"].restock_qty, 3)
        self.assertEqual(by_kit["KIT-SPINE-CAGE-02"].status, "KIT_RESTOCK_PENDING")
        self.assertEqual(by_kit["KIT-SPINE-PED-01"].held_qty, 3)

    def test_restock_beyond_schedule_releases_and_reassigns(self) -> None:
        """短板组件排程内无法补齐：占住组件释放，成套配额改派可用组合。"""
        spec = _lumbar_spec()
        candidates = (
            _make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),
            _make_candidate("KIT-SPINE-CAGE-02", "V-SANYOU", 3, 0.80),
        )
        restock = {"KIT-SPINE-CAGE-02": RestockInfo("KIT-SPINE-CAGE-02", "2026-07-20", 5)}
        early = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=6,
            verdicts=_allowed_verdicts("KIT-SPINE-PED-01", "KIT-SPINE-CAGE-02"),
            replenishment=restock,
            scheduled_date="2026-06-15",
        )
        self.assertEqual(early.status, "SET_REASSIGNED")
        self.assertEqual(early.complete_sets, 3)
        self.assertFalse(early.restock_pending)
        by_role = {r.role_id: r for r in early.roles}
        self.assertEqual(by_role["pedicle_screw"].released_qty, 3)
        self.assertEqual(by_role["pedicle_screw"].held_qty, 0)

        # 同一数据仅排程日后移即转为占住：排程窗口决定占住或释放
        late = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=6,
            verdicts=_allowed_verdicts("KIT-SPINE-PED-01", "KIT-SPINE-CAGE-02"),
            replenishment=restock,
            scheduled_date="2026-07-25",
        )
        self.assertEqual(late.status, "SET_PARTIAL_HOLD")
        self.assertEqual(late.complete_sets, 6)

    def test_incomplete_set_blocks_release_of_available_components(self) -> None:
        """整套齐备才放行：融合器角色缺件时，螺钉现货不得单独放行。"""
        spec = _lumbar_spec()
        candidates = (_make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),)
        plan = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=4,
            verdicts=_allowed_verdicts("KIT-SPINE-PED-01"),
            replenishment={},
            scheduled_date="2026-06-15",
        )
        self.assertEqual(plan.status, "SET_INCOMPLETE")
        self.assertEqual(plan.complete_sets, 0)
        by_role = {r.role_id: r for r in plan.roles}
        self.assertEqual(by_role["interbody_cage"].status, "ROLE_UNCOVERED")
        by_kit = {c.kit_id: c for c in plan.components}
        self.assertEqual(by_kit["KIT-SPINE-PED-01"].allocated_qty, 0)

    def test_component_suspension_syncs_set_verdict_and_exposes_recall_entry(self) -> None:
        """任一组件停售/撤回：整套状态同步改判，召回入口可见，配额改派备选组件。"""
        spec = _lumbar_spec()
        candidates = (
            _make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),
            _make_candidate("KIT-SPINE-CAGE-05", "V-AKMED", 5, 0.70),
        )
        verdicts = _allowed_verdicts("KIT-SPINE-PED-01", "KIT-SPINE-CAGE-05")
        verdicts["KIT-SPINE-CAGE-02"] = _make_verdict("KIT-SPINE-CAGE-02", allowed=False, action="BLOCK")
        plan = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=4,
            verdicts=verdicts,
            replenishment={},
            scheduled_date="2026-06-15",
        )
        self.assertEqual(plan.status, "SET_REASSIGNED")
        self.assertEqual(plan.complete_sets, 4)
        self.assertEqual(len(plan.recall_entries), 1)
        entry = plan.recall_entries[0]
        self.assertEqual(entry.kit_id, "KIT-SPINE-CAGE-02")
        self.assertEqual(entry.role_id, "interbody_cage")
        self.assertEqual(entry.winning_rule_id, "RULE-RECALL-01")
        by_kit = {c.kit_id: c for c in plan.components}
        self.assertEqual(by_kit["KIT-SPINE-CAGE-05"].allocated_qty, 4)

    def test_suspension_without_alternative_blocks_whole_set(self) -> None:
        """组件停售且无备选：整套同步改判为停售阻断。"""
        spec = _lumbar_spec()
        candidates = (_make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),)
        verdicts = _allowed_verdicts("KIT-SPINE-PED-01")
        verdicts["KIT-SPINE-CAGE-02"] = _make_verdict("KIT-SPINE-CAGE-02", allowed=False, action="BLOCK")
        plan = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=4,
            verdicts=verdicts,
            replenishment={},
            scheduled_date="2026-06-15",
        )
        self.assertEqual(plan.status, "SET_BLOCKED_SUSPENDED")
        self.assertEqual(plan.complete_sets, 0)
        by_role = {r.role_id: r for r in plan.roles}
        self.assertEqual(by_role["interbody_cage"].status, "ROLE_SUSPENDED_BLOCKED")
        self.assertEqual(len(plan.recall_entries), 1)

    def test_units_per_case_scales_bottleneck_math(self) -> None:
        """每台多件用量角色按整数套数折算产能（9 件螺钉 / 每台 2 件 = 4 套）。"""
        spec = _lumbar_spec(screw_units=2)
        candidates = (
            _make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 9, 0.90),
            _make_candidate("KIT-SPINE-CAGE-02", "V-SANYOU", 10, 0.80),
        )
        plan = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=6,
            verdicts=_allowed_verdicts("KIT-SPINE-PED-01", "KIT-SPINE-CAGE-02"),
            replenishment={},
            scheduled_date="2026-06-15",
        )
        self.assertEqual(plan.complete_sets, 4)
        self.assertEqual(plan.bottleneck_role, "pedicle_screw")
        by_kit = {c.kit_id: c for c in plan.components}
        self.assertEqual(by_kit["KIT-SPINE-PED-01"].allocated_qty, 8)
        self.assertEqual(by_kit["KIT-SPINE-CAGE-02"].allocated_qty, 4)

    def test_role_and_component_ordering_is_deterministic(self) -> None:
        """复合术式召回按成套定义角色序与角色内融合分降序合规排序。"""
        spec = _lumbar_spec()
        candidates = (
            _make_candidate("KIT-SPINE-CAGE-05", "V-AKMED", 5, 0.60),
            _make_candidate("KIT-SPINE-PED-04", "V-DAZHOU", 6, 0.70),
            _make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),
            _make_candidate("KIT-SPINE-CAGE-02", "V-SANYOU", 8, 0.80),
        )
        plan = self.allocator.compose(
            spec=spec,
            candidates=candidates,
            demand_sets=2,
            verdicts=_allowed_verdicts(
                "KIT-SPINE-PED-01", "KIT-SPINE-PED-04", "KIT-SPINE-CAGE-02", "KIT-SPINE-CAGE-05"
            ),
            replenishment={},
            scheduled_date="2026-06-15",
        )
        self.assertEqual([r.role_id for r in plan.roles], ["pedicle_screw", "interbody_cage"])
        screw_role = plan.roles[0]
        self.assertEqual(screw_role.kit_ids, ("KIT-SPINE-PED-01", "KIT-SPINE-PED-04"))
        component_roles = [c.role_id for c in plan.components]
        self.assertEqual(component_roles, ["pedicle_screw", "pedicle_screw", "interbody_cage", "interbody_cage"])


class TestCompositeQuotaService(unittest.TestCase):
    """成套配额经服务门面与 SQLite 缓存的端到端行为。"""

    def setUp(self) -> None:
        self.ledger = ImplantLedger(":memory:")
        catalog = load_json_file(default_data_dir() / "ortho_kit_catalog.json")
        suspensions = load_json_file(default_data_dir() / "suspension_orders.json")
        self.ledger.seed_from_catalog(catalog, suspensions)
        self.sentinel = LicenseSentinelService(self.ledger)
        self.service = QuotaSelectorService(self.ledger, self.sentinel)

    def tearDown(self) -> None:
        self.ledger.close()

    def _ranking(self, req_id: str, candidates: tuple[RankedKitCandidate, ...]) -> HarmonizedRanking:
        return HarmonizedRanking(
            requisition_id=req_id,
            status_code="OK",
            ood_rejected=False,
            rejection_reason=None,
            temperature=1.5,
            ranked_kits=candidates,
            filtered_out_reasons={},
        )

    def _context(self, scheduled_date: str = "2026-06-15") -> CompositeContext:
        return CompositeContext(
            spec=_lumbar_spec(),
            replenishment={},
            scheduled_date=scheduled_date,
            reference_date="2026-06-15",
            verdicts=_allowed_verdicts(
                "KIT-SPINE-PED-01", "KIT-SPINE-PED-04", "KIT-SPINE-CAGE-02", "KIT-SPINE-CAGE-05"
            ),
        )

    def test_set_plan_round_trips_through_recall_cache(self) -> None:
        """成套配额方案随召回缓存持久化，命中时完整还原（含角色与召回入口）。"""
        candidates = (
            _make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),
            _make_candidate("KIT-SPINE-CAGE-02", "V-SANYOU", 8, 0.80),
        )
        calls = {"count": 0}

        def supplier() -> HarmonizedRanking:
            calls["count"] += 1
            return self._ranking("REQ-SET-CACHE", candidates)

        plan1, _ = self.service.select_with_cache(
            requisition_id="REQ-SET-CACHE",
            requisition_fingerprint="fp-set-001",
            demand_qty=4,
            vendor_weights={},
            ranking_supplier=supplier,
            composite_context=self._context(),
        )
        self.assertEqual(plan1.cache_status, "MISS")
        self.assertIsNotNone(plan1.set_plan)
        self.assertEqual(plan1.allocated_total, 4)
        self.assertTrue(plan1.conserved_exact)
        self.assertEqual(plan1.set_plan.status, "SET_COMPLETE")

        plan2, _ = self.service.select_with_cache(
            requisition_id="REQ-SET-CACHE",
            requisition_fingerprint="fp-set-001",
            demand_qty=4,
            vendor_weights={},
            ranking_supplier=supplier,
            composite_context=self._context(),
        )
        self.assertEqual(plan2.cache_status, "HIT")
        self.assertEqual(calls["count"], 1)
        self.assertIsNotNone(plan2.set_plan)
        self.assertEqual(plan2.set_plan.complete_sets, 4)
        self.assertEqual([r.role_id for r in plan2.set_plan.roles], ["pedicle_screw", "interbody_cage"])

    def test_incomplete_set_maps_to_explicit_status_code(self) -> None:
        """整套不齐不放行：缺件时计划状态显式置空且配额为 0。"""
        candidates = (_make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),)
        plan, _ = self.service.select_with_cache(
            requisition_id="REQ-SET-EMPTY",
            requisition_fingerprint="fp-set-002",
            demand_qty=4,
            vendor_weights={},
            ranking_supplier=lambda: self._ranking("REQ-SET-EMPTY", candidates),
            composite_context=self._context(),
        )
        self.assertEqual(plan.status_code, "ZERO_STOCK_EMPTY")
        self.assertEqual(plan.allocated_total, 0)
        self.assertEqual(plan.allocations, ())
        self.assertIsNotNone(plan.set_plan)
        self.assertEqual(plan.set_plan.status, "SET_INCOMPLETE")

    def test_suspended_component_maps_to_all_suspended_status(self) -> None:
        """组件停售且无备选可成套：计划状态置为全停售空命中。"""
        candidates = (_make_candidate("KIT-SPINE-PED-01", "V-WEIGAO", 10, 0.90),)
        context = CompositeContext(
            spec=_lumbar_spec(),
            replenishment={},
            scheduled_date="2026-06-15",
            reference_date="2026-06-15",
            verdicts={
                "KIT-SPINE-PED-01": _make_verdict("KIT-SPINE-PED-01"),
                "KIT-SPINE-CAGE-02": _make_verdict("KIT-SPINE-CAGE-02", allowed=False, action="BLOCK"),
            },
        )
        plan, _ = self.service.select_with_cache(
            requisition_id="REQ-SET-SUSP",
            requisition_fingerprint="fp-set-003",
            demand_qty=4,
            vendor_weights={},
            ranking_supplier=lambda: self._ranking("REQ-SET-SUSP", candidates),
            composite_context=context,
        )
        self.assertEqual(plan.status_code, "ALL_SUSPENDED_EMPTY")
        self.assertEqual(plan.allocated_total, 0)
        self.assertEqual(plan.set_plan.status, "SET_BLOCKED_SUSPENDED")
        self.assertEqual(len(plan.set_plan.recall_entries), 1)


if __name__ == "__main__":
    unittest.main()
