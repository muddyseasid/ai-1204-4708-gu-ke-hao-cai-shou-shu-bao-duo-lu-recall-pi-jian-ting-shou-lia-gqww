"""复合术式互补组件成套配额编排引擎。

将召回候选按互补组件角色（如腰椎融合术的椎弓根螺钉 + 椎间融合器）编组，
以"能完整成台的套数"为最终配额并受短板库存制约：

- 整套齐备才放行：任一必需角色缺件时，其余组件不被单独放行；
- 短缺占住/释放：短板角色在排程内可补齐则占住互补组件等待齐套，
  无法补齐则释放占住组件并把成套配额改派给可用组合；
- 停售联动：任一组件停售/撤回时整套状态同步改判，召回入口可见。
"""

from __future__ import annotations

from typing import Mapping, Sequence

from ortho_kit_recall.license_sentinel.contracts import LicenseVerdict
from ortho_kit_recall.rank_harmonizer.contracts import RankedKitCandidate

from .contracts import (
    CompositeSetSpec,
    RestockInfo,
    SetComponentAllocation,
    SetQuotaPlan,
    SetRecallEntry,
    SetRolePlan,
)


class _RoleState:
    """单个组件角色的中间计算状态（内部使用）。"""

    __slots__ = (
        "role_id",
        "units_per_case",
        "required",
        "kits",
        "stock_qty",
        "restock_qty",
        "capacity_now",
        "capacity_final",
        "is_bottleneck",
        "has_recall_entry",
    )

    def __init__(self, role_id: str, units_per_case: int, required: bool) -> None:
        self.role_id = role_id
        self.units_per_case = units_per_case
        self.required = required
        self.kits: list[RankedKitCandidate] = []
        self.stock_qty = 0
        self.restock_qty = 0
        self.capacity_now = 0
        self.capacity_final = 0
        self.is_bottleneck = False
        self.has_recall_entry = False


class CompositeSetAllocator:
    """互补组件成套配额编排器：短板制约、占住/释放与停售同步改判。"""

    def compose(
        self,
        *,
        spec: CompositeSetSpec,
        candidates: Sequence[RankedKitCandidate],
        demand_sets: int,
        verdicts: Mapping[str, LicenseVerdict],
        replenishment: Mapping[str, RestockInfo],
        scheduled_date: str,
    ) -> SetQuotaPlan:
        demand = max(0, int(demand_sets))
        sched = str(scheduled_date)[:10]
        cand_by_kit = {cand.kit_id: cand for cand in candidates}

        # 1) 任一组件停售/撤回 -> 生成召回入口，整套状态随后同步改判
        recall_entries: list[SetRecallEntry] = []
        for role in spec.roles:
            for kit_id in role.kit_ids:
                verdict = verdicts.get(kit_id)
                if verdict is not None and not verdict.allowed:
                    recall_entries.append(
                        SetRecallEntry(
                            set_id=spec.set_id,
                            kit_id=kit_id,
                            role_id=role.role_id,
                            verdict_action=verdict.verdict_action,
                            winning_rule_id=verdict.winning_rule_id,
                            reason=verdict.reason,
                        )
                    )
        suspended_kits = {entry.kit_id for entry in recall_entries}

        # 2) 角色维度：合规排序（融合分降序）+ 现货/排程内补货产能
        states: list[_RoleState] = []
        for role in spec.roles:
            state = _RoleState(role.role_id, role.units_per_case, role.required)
            state.kits = [cand_by_kit[k] for k in role.kit_ids if k in cand_by_kit]
            state.kits.sort(key=lambda c: (-c.fused_score, c.kit_id))
            state.stock_qty = sum(max(0, c.available_qty) for c in state.kits)
            restock_qty = 0
            for cand in state.kits:
                if cand.kit_id in suspended_kits:
                    continue
                info = replenishment.get(cand.kit_id)
                if info is not None and info.in_schedule(sched):
                    restock_qty += info.qty
            state.restock_qty = restock_qty
            state.capacity_now = state.stock_qty // state.units_per_case
            state.capacity_final = (state.stock_qty + state.restock_qty) // state.units_per_case
            state.has_recall_entry = any(
                entry.role_id == role.role_id for entry in recall_entries
            )
            states.append(state)

        # 3) 短板制约：可完整成台套数 = 各必需角色产能下限
        required_states = [s for s in states if s.required] or states
        if required_states:
            min_now = min(s.capacity_now for s in required_states)
            min_final = min(s.capacity_final for s in required_states)
        else:
            min_now = min_final = 0
        complete_now = min(demand, min_now)
        complete_final = min(demand, min_final)
        held_sets = max(0, complete_final - complete_now)
        unformable_sets = max(0, demand - complete_final)
        restock_pending = held_sets > 0

        bottleneck_role_id: str | None = None
        for state in required_states:
            if state.capacity_final == min_final:
                state.is_bottleneck = True
                if bottleneck_role_id is None:
                    bottleneck_role_id = state.role_id

        # 4) 整套状态改判
        if complete_final == 0 and recall_entries:
            set_status = "SET_BLOCKED_SUSPENDED"
        elif complete_final == 0:
            set_status = "SET_INCOMPLETE"
        elif restock_pending:
            set_status = "SET_PARTIAL_HOLD"
        elif recall_entries or unformable_sets > 0:
            set_status = "SET_REASSIGNED"
        else:
            set_status = "SET_COMPLETE"

        # 5) 角色内逐组件分配：现货优先、排程内补货兜底；互补角色占住/释放
        components: list[SetComponentAllocation] = []
        role_plans: list[SetRolePlan] = []
        for state in states:
            target_qty = complete_final * state.units_per_case
            stock_alloc = self._greedy_fill(state.kits, target_qty, lambda c: max(0, c.available_qty))
            allocated_so_far = sum(stock_alloc.values())
            restock_alloc: dict[str, int] = {}
            if allocated_so_far < target_qty:
                restock_alloc = self._greedy_fill(
                    [
                        c
                        for c in state.kits
                        if c.kit_id not in suspended_kits
                        and replenishment.get(c.kit_id) is not None
                        and replenishment[c.kit_id].in_schedule(sched)
                    ],
                    target_qty - allocated_so_far,
                    lambda c: replenishment[c.kit_id].qty,
                )

            held_alloc: dict[str, int] = {}
            if not state.is_bottleneck and held_sets > 0:
                held_target = held_sets * state.units_per_case
                held_alloc = self._greedy_fill(
                    state.kits,
                    held_target,
                    lambda c: stock_alloc.get(c.kit_id, 0) + restock_alloc.get(c.kit_id, 0),
                )

            released_alloc: dict[str, int] = {}
            if not state.is_bottleneck and unformable_sets > 0:
                hypothetical = self._greedy_fill(
                    state.kits,
                    demand * state.units_per_case,
                    lambda c: max(0, c.available_qty),
                )
                for cand in state.kits:
                    actual = stock_alloc.get(cand.kit_id, 0) + restock_alloc.get(cand.kit_id, 0)
                    freed = max(0, hypothetical.get(cand.kit_id, 0) - actual)
                    if freed > 0:
                        released_alloc[cand.kit_id] = freed

            role_status = self._role_status(
                state, held_alloc, released_alloc, shortage_active=(held_sets > 0 or unformable_sets > 0)
            )
            role_plans.append(
                SetRolePlan(
                    role_id=state.role_id,
                    units_per_case=state.units_per_case,
                    required=state.required,
                    stock_qty=state.stock_qty,
                    restock_in_schedule_qty=state.restock_qty,
                    capacity_sets_now=state.capacity_now,
                    capacity_sets_final=state.capacity_final,
                    allocated_sets=complete_final,
                    allocated_qty=sum(stock_alloc.values()) + sum(restock_alloc.values()),
                    held_qty=sum(held_alloc.values()),
                    released_qty=sum(released_alloc.values()),
                    is_bottleneck=state.is_bottleneck,
                    status=role_status,
                    kit_ids=tuple(c.kit_id for c in state.kits),
                )
            )
            for cand in state.kits:
                allocated = stock_alloc.get(cand.kit_id, 0) + restock_alloc.get(cand.kit_id, 0)
                components.append(
                    SetComponentAllocation(
                        role_id=state.role_id,
                        kit_id=cand.kit_id,
                        vendor_id=cand.vendor_id,
                        title=cand.title,
                        allocated_qty=allocated,
                        available_qty=cand.available_qty,
                        held_qty=held_alloc.get(cand.kit_id, 0),
                        released_qty=released_alloc.get(cand.kit_id, 0),
                        restock_qty=restock_alloc.get(cand.kit_id, 0),
                        status=self._component_status(
                            cand.kit_id,
                            suspended_kits,
                            allocated,
                            restock_alloc.get(cand.kit_id, 0),
                            held_alloc.get(cand.kit_id, 0),
                            released_alloc.get(cand.kit_id, 0),
                        ),
                        fused_score=cand.fused_score,
                        calibrated_prob=cand.calibrated_prob,
                    )
                )

        note = self._build_note(
            spec=spec,
            status=set_status,
            demand=demand,
            complete_final=complete_final,
            held_sets=held_sets,
            unformable_sets=unformable_sets,
            bottleneck_role_id=bottleneck_role_id,
            recall_entries=recall_entries,
        )
        return SetQuotaPlan(
            set_id=spec.set_id,
            procedure_family=spec.procedure_family,
            anatomy=spec.anatomy,
            status=set_status,
            demanded_sets=demand,
            complete_sets=complete_final,
            complete_sets_now=complete_now,
            held_sets=held_sets,
            released_sets=unformable_sets,
            bottleneck_role=bottleneck_role_id,
            restock_pending=restock_pending,
            scheduled_date=sched,
            roles=tuple(role_plans),
            components=tuple(components),
            recall_entries=tuple(recall_entries),
            note=note,
        )

    @staticmethod
    def _greedy_fill(
        kits: Sequence[RankedKitCandidate],
        target_qty: int,
        capacity_of,
    ) -> dict[str, int]:
        """按合规排序（融合分降序）依次占用组件产能，直至满足目标数量。"""
        alloc: dict[str, int] = {}
        remaining = max(0, int(target_qty))
        for cand in kits:
            if remaining <= 0:
                break
            take = min(max(0, int(capacity_of(cand))), remaining)
            if take > 0:
                alloc[cand.kit_id] = alloc.get(cand.kit_id, 0) + take
                remaining -= take
        return alloc

    @staticmethod
    def _role_status(
        state: _RoleState,
        held_alloc: Mapping[str, int],
        released_alloc: Mapping[str, int],
        *,
        shortage_active: bool,
    ) -> str:
        if not state.kits:
            return "ROLE_SUSPENDED_BLOCKED" if state.has_recall_entry else "ROLE_UNCOVERED"
        if state.is_bottleneck and shortage_active:
            return "ROLE_SHORT_BOTTLENECK"
        if sum(held_alloc.values()) > 0:
            return "ROLE_HOLD_PENDING_RESTOCK"
        if sum(released_alloc.values()) > 0:
            return "ROLE_RELEASED"
        return "ROLE_OK"

    @staticmethod
    def _component_status(
        kit_id: str,
        suspended_kits: set[str],
        allocated: int,
        restock: int,
        held: int,
        released: int,
    ) -> str:
        if kit_id in suspended_kits:
            return "KIT_SUSPENDED"
        if restock > 0:
            return "KIT_RESTOCK_PENDING"
        if held > 0:
            return "KIT_HELD"
        if released > 0:
            return "KIT_RELEASED"
        if allocated > 0:
            return "KIT_ALLOCATED"
        return "KIT_IDLE"

    @staticmethod
    def _build_note(
        *,
        spec: CompositeSetSpec,
        status: str,
        demand: int,
        complete_final: int,
        held_sets: int,
        unformable_sets: int,
        bottleneck_role_id: str | None,
        recall_entries: Sequence[SetRecallEntry],
    ) -> str:
        role_desc = "+".join(f"{r.role_id}×{r.units_per_case}" for r in spec.roles)
        if status == "SET_COMPLETE":
            return f"成套齐备：{complete_final}/{demand} 台按 {role_desc} 配套放行"
        if status == "SET_PARTIAL_HOLD":
            return (
                f"短板角色 {bottleneck_role_id} 排程内可补齐，互补组件占住 {held_sets} 台待齐套，"
                f"最终可成台 {complete_final}/{demand}"
            )
        if status == "SET_REASSIGNED":
            parts = []
            if recall_entries:
                parts.append(f"{len(recall_entries)} 个组件停售/撤回")
            if unformable_sets > 0:
                parts.append(f"{unformable_sets} 台无法补齐")
            detail = "、".join(parts)
            return (
                f"{detail}，成套配额改派可用组合，占住组件已释放，"
                f"最终可成台 {complete_final}/{demand}（短板 {bottleneck_role_id}）"
            )
        if status == "SET_BLOCKED_SUSPENDED":
            return f"组件命中停售/召回令，整套同步改判停放行，召回入口 {len(recall_entries)} 条"
        return f"组件短缺且排程内无法补齐，整套不可放行（短板 {bottleneck_role_id}）"
