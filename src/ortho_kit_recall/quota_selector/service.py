"""M6 配额分配与版本感知召回缓存服务门面。"""

from __future__ import annotations

from typing import Callable, Mapping

from ortho_kit_recall.core.implant_ledger import ImplantLedger
from ortho_kit_recall.license_sentinel.service import LicenseSentinelService
from ortho_kit_recall.rank_harmonizer.contracts import HarmonizedRanking

from .contracts import CompositeContext, KitAllocation, QuotaPlan, SetQuotaPlan
from .quota_allocator import LargestRemainderAllocator
from .set_composer import CompositeSetAllocator


class QuotaSelectorService:
    """结合 SQLite 策略摘要缓存与最大余额法，输出守恒配额并在停售变更后自动失效旧缓存。

    当申请单命中复合术式成套定义（如腰椎融合术的螺钉+融合器）时，切换为
    互补组件成套配额：以可完整成台套数为准、短板库存制约、短缺占住/释放，
    任一组件停售时整套状态同步改判并暴露召回入口。
    """

    def __init__(
        self,
        ledger: ImplantLedger,
        license_sentinel: LicenseSentinelService,
        default_vendor_weights: Mapping[str, float] | None = None,
    ) -> None:
        self._ledger = ledger
        self._license_sentinel = license_sentinel
        self._allocator = LargestRemainderAllocator(default_vendor_weights=default_vendor_weights)
        self._set_composer = CompositeSetAllocator()

    def allocate_shares(
        self,
        total_units: int,
        weights: Mapping[str, float],
        capacities: Mapping[str, int] | None = None,
    ) -> dict[str, int]:
        return self._allocator.allocate_integer_shares(
            total_units=total_units,
            weights=weights,
            capacities=capacities,
        )

    def select_with_cache(
        self,
        requisition_id: str,
        requisition_fingerprint: str,
        demand_qty: int,
        vendor_weights: Mapping[str, float],
        ranking_supplier: Callable[[], HarmonizedRanking],
        composite_context: CompositeContext | None = None,
    ) -> tuple[QuotaPlan, HarmonizedRanking | None]:
        """按当前注册证与库存版本摘要查询缓存；策略更新后自动作废旧缓存并重算。"""
        digest = self._license_sentinel.current_digest()
        cached_payload, invalidated_now = self._ledger.get_recall_cache(
            requisition_fingerprint=requisition_fingerprint,
            license_digest=digest.license_digest,
            stock_digest=digest.stock_digest,
        )
        total_invalidated_for_fp = self._ledger.count_invalidated_cache_entries(requisition_fingerprint)

        if cached_payload is not None:
            cached_plan = QuotaPlan.from_dict(cached_payload)
            hit_plan = QuotaPlan(
                requisition_id=requisition_id,
                status_code=cached_plan.status_code,
                demand_qty=cached_plan.demand_qty,
                allocated_total=cached_plan.allocated_total,
                conserved_exact=cached_plan.conserved_exact,
                cache_status="HIT",
                invalidated_stale_count=invalidated_now,
                license_digest=digest.license_digest,
                stock_digest=digest.stock_digest,
                allocations=cached_plan.allocations,
                note=cached_plan.note,
                set_plan=cached_plan.set_plan,
            )
            return hit_plan, None

        ranking = ranking_supplier()
        cache_status = "INVALIDATED_RECOMPUTED" if (invalidated_now > 0 or total_invalidated_for_fp > 0) else "MISS"

        if ranking.status_code != "OK" or not ranking.ranked_kits:
            empty_plan = QuotaPlan(
                requisition_id=requisition_id,
                status_code=ranking.status_code,
                demand_qty=demand_qty,
                allocated_total=0,
                conserved_exact=True,
                cache_status=cache_status,
                invalidated_stale_count=max(invalidated_now, total_invalidated_for_fp),
                license_digest=digest.license_digest,
                stock_digest=digest.stock_digest,
                allocations=(),
                note=ranking.rejection_reason or "无合规候选可分配",
            )
            self._ledger.put_recall_cache(
                requisition_fingerprint=requisition_fingerprint,
                license_digest=digest.license_digest,
                stock_digest=digest.stock_digest,
                payload=empty_plan.to_dict(),
            )
            return empty_plan, ranking

        if composite_context is not None:
            plan = self._compose_set_plan(
                requisition_id=requisition_id,
                demand_qty=demand_qty,
                cache_status=cache_status,
                invalidated_stale_count=max(invalidated_now, total_invalidated_for_fp),
                license_digest=digest.license_digest,
                stock_digest=digest.stock_digest,
                ranking=ranking,
                context=composite_context,
            )
            self._ledger.put_recall_cache(
                requisition_fingerprint=requisition_fingerprint,
                license_digest=digest.license_digest,
                stock_digest=digest.stock_digest,
                payload=plan.to_dict(),
            )
            return plan, ranking

        allocations, allocated_total, conserved = self._allocator.build_kit_allocations(
            candidates=ranking.ranked_kits,
            demand_qty=demand_qty,
            vendor_weights=vendor_weights,
        )
        note = (
            "满足全部申领数量"
            if allocated_total == demand_qty
            else f"中心库房可用库存不足，按最大可用量 {allocated_total}/{demand_qty} 精确分配"
        )
        plan = QuotaPlan(
            requisition_id=requisition_id,
            status_code="OK",
            demand_qty=demand_qty,
            allocated_total=allocated_total,
            conserved_exact=conserved,
            cache_status=cache_status,
            invalidated_stale_count=max(invalidated_now, total_invalidated_for_fp),
            license_digest=digest.license_digest,
            stock_digest=digest.stock_digest,
            allocations=allocations,
            note=note,
        )
        self._ledger.put_recall_cache(
            requisition_fingerprint=requisition_fingerprint,
            license_digest=digest.license_digest,
            stock_digest=digest.stock_digest,
            payload=plan.to_dict(),
        )
        return plan, ranking

    def _compose_set_plan(
        self,
        *,
        requisition_id: str,
        demand_qty: int,
        cache_status: str,
        invalidated_stale_count: int,
        license_digest: str,
        stock_digest: str,
        ranking: HarmonizedRanking,
        context: CompositeContext,
    ) -> QuotaPlan:
        """复合术式成套配额：互补组件编组、短板制约、占住/释放与停售同步改判。"""
        spec = context.spec
        # 成套定义内的组件若未进入召回候选，仍补充裁决以识别停售/撤回（召回入口可见）
        verdicts = dict(context.verdicts)
        for role in spec.roles:
            for kit_id in role.kit_ids:
                if kit_id not in verdicts:
                    verdicts[kit_id] = self._license_sentinel.evaluate_kit(
                        kit_id, reference_date=context.reference_date
                    )

        set_plan = self._set_composer.compose(
            spec=spec,
            candidates=ranking.ranked_kits,
            demand_sets=demand_qty,
            verdicts=verdicts,
            replenishment=context.replenishment,
            scheduled_date=context.scheduled_date,
        )
        allocations = self._build_kit_allocations_from_set_plan(set_plan)

        if set_plan.complete_sets > 0:
            status_code = "OK"
        elif set_plan.recall_entries:
            status_code = "ALL_SUSPENDED_EMPTY"
        else:
            status_code = "ZERO_STOCK_EMPTY"

        total_units = spec.total_units_per_set()
        allocated_qty_sum = sum(comp.allocated_qty for comp in set_plan.components)
        conserved = (
            allocated_qty_sum == set_plan.complete_sets * total_units
            and sum(a.allocated_qty for a in allocations) == allocated_qty_sum
        )
        return QuotaPlan(
            requisition_id=requisition_id,
            status_code=status_code,
            demand_qty=demand_qty,
            allocated_total=set_plan.complete_sets,
            conserved_exact=conserved,
            cache_status=cache_status,
            invalidated_stale_count=invalidated_stale_count,
            license_digest=license_digest,
            stock_digest=stock_digest,
            allocations=allocations,
            note=set_plan.note,
            set_plan=set_plan,
        )

    @staticmethod
    def _build_kit_allocations_from_set_plan(set_plan: SetQuotaPlan) -> tuple[KitAllocation, ...]:
        """将成套组件分配折算为 KitAllocation 列表，供合规回执统一消费。"""
        allocated_components = [comp for comp in set_plan.components if comp.allocated_qty > 0]
        total_allocated = sum(comp.allocated_qty for comp in allocated_components)
        allocations: list[KitAllocation] = []
        for comp in allocated_components:
            weight = comp.allocated_qty / total_allocated if total_allocated > 0 else 0.0
            allocations.append(
                KitAllocation(
                    kit_id=comp.kit_id,
                    vendor_id=comp.vendor_id,
                    title=comp.title,
                    target_weight=weight,
                    exact_quota=float(comp.allocated_qty),
                    allocated_qty=comp.allocated_qty,
                    available_qty=comp.available_qty,
                    calibrated_prob=comp.calibrated_prob,
                    fused_score=comp.fused_score,
                )
            )
        return tuple(allocations)
