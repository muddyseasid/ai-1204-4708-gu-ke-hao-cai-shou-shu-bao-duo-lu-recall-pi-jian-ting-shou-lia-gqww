"""M6 主副厂商配额分配、复合术式成套配额与缓存状态的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from ortho_kit_recall.license_sentinel.contracts import LicenseVerdict


@dataclass(frozen=True)
class RestockInfo:
    """组件手术包在排程窗口内的预期补货信息。"""

    kit_id: str
    eta_date: str
    qty: int

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RestockInfo":
        return cls(
            kit_id=str(payload["kit_id"]),
            eta_date=str(payload["eta_date"]),
            qty=int(payload["qty"]),
        )

    def in_schedule(self, scheduled_date: str) -> bool:
        """补货预计到货日不晚于手术排程日即视为排程内可补齐。"""
        return self.qty > 0 and self.eta_date[:10] <= str(scheduled_date)[:10]

    def to_dict(self) -> dict[str, Any]:
        return {"kit_id": self.kit_id, "eta_date": self.eta_date, "qty": self.qty}


@dataclass(frozen=True)
class CompositeRoleSpec:
    """复合术式中单个互补组件角色：每台手术的用量与可履职组件包清单。"""

    role_id: str
    units_per_case: int
    required: bool
    kit_ids: tuple[str, ...]

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CompositeRoleSpec":
        return cls(
            role_id=str(payload["role_id"]),
            units_per_case=max(1, int(payload.get("units_per_case", 1))),
            required=bool(payload.get("required", True)),
            kit_ids=tuple(str(k) for k in payload.get("kit_ids", [])),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "units_per_case": self.units_per_case,
            "required": self.required,
            "kit_ids": list(self.kit_ids),
        }


@dataclass(frozen=True)
class CompositeSetSpec:
    """复合术式成套定义：同一术式必须同时齐备的互补组件角色集合。"""

    set_id: str
    procedure_family: str
    anatomy: str
    roles: tuple[CompositeRoleSpec, ...]

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CompositeSetSpec":
        return cls(
            set_id=str(payload["set_id"]),
            procedure_family=str(payload["procedure_family"]),
            anatomy=str(payload["anatomy"]),
            roles=tuple(CompositeRoleSpec.from_dict(r) for r in payload.get("roles", [])),
        )

    def matches(self, procedure_family: str, anatomy: str) -> bool:
        return self.procedure_family == procedure_family and self.anatomy == anatomy

    def role_for_kit(self, kit_id: str) -> CompositeRoleSpec | None:
        for role in self.roles:
            if kit_id in role.kit_ids:
                return role
        return None

    def total_units_per_set(self) -> int:
        return sum(role.units_per_case for role in self.roles if role.required)

    def to_dict(self) -> dict[str, Any]:
        return {
            "set_id": self.set_id,
            "procedure_family": self.procedure_family,
            "anatomy": self.anatomy,
            "roles": [role.to_dict() for role in self.roles],
        }


@dataclass(frozen=True)
class CompositeContext:
    """触发成套配额编排所需的上下文：成套定义、补货台账、排程日与组件资质裁决。"""

    spec: CompositeSetSpec
    replenishment: Mapping[str, RestockInfo]
    scheduled_date: str
    reference_date: str
    verdicts: Mapping[str, LicenseVerdict] = field(default_factory=dict)


@dataclass(frozen=True)
class SetRecallEntry:
    """召回入口：任一组件停售/撤回时整套同步改判的可见记录。"""

    set_id: str
    kit_id: str
    role_id: str
    verdict_action: str
    winning_rule_id: str | None
    reason: str

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SetRecallEntry":
        return cls(
            set_id=str(payload["set_id"]),
            kit_id=str(payload["kit_id"]),
            role_id=str(payload["role_id"]),
            verdict_action=str(payload["verdict_action"]),
            winning_rule_id=(
                str(payload["winning_rule_id"]) if payload.get("winning_rule_id") is not None else None
            ),
            reason=str(payload["reason"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "set_id": self.set_id,
            "kit_id": self.kit_id,
            "role_id": self.role_id,
            "verdict_action": self.verdict_action,
            "winning_rule_id": self.winning_rule_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SetComponentAllocation:
    """角色内单个组件手术包的成套分配、占住与释放明细。"""

    role_id: str
    kit_id: str
    vendor_id: str
    title: str
    allocated_qty: int
    available_qty: int
    held_qty: int
    released_qty: int
    restock_qty: int
    status: str
    fused_score: float
    calibrated_prob: float

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SetComponentAllocation":
        return cls(
            role_id=str(payload["role_id"]),
            kit_id=str(payload["kit_id"]),
            vendor_id=str(payload["vendor_id"]),
            title=str(payload["title"]),
            allocated_qty=int(payload["allocated_qty"]),
            available_qty=int(payload["available_qty"]),
            held_qty=int(payload["held_qty"]),
            released_qty=int(payload["released_qty"]),
            restock_qty=int(payload["restock_qty"]),
            status=str(payload["status"]),
            fused_score=float(payload["fused_score"]),
            calibrated_prob=float(payload["calibrated_prob"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "kit_id": self.kit_id,
            "vendor_id": self.vendor_id,
            "title": self.title,
            "allocated_qty": self.allocated_qty,
            "available_qty": self.available_qty,
            "held_qty": self.held_qty,
            "released_qty": self.released_qty,
            "restock_qty": self.restock_qty,
            "status": self.status,
            "fused_score": round(self.fused_score, 6),
            "calibrated_prob": round(self.calibrated_prob, 4),
        }


@dataclass(frozen=True)
class SetRolePlan:
    """单个互补组件角色的成套产能、占住/释放与合规排序结果。"""

    role_id: str
    units_per_case: int
    required: bool
    stock_qty: int
    restock_in_schedule_qty: int
    capacity_sets_now: int
    capacity_sets_final: int
    allocated_sets: int
    allocated_qty: int
    held_qty: int
    released_qty: int
    is_bottleneck: bool
    status: str
    kit_ids: tuple[str, ...]

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SetRolePlan":
        return cls(
            role_id=str(payload["role_id"]),
            units_per_case=int(payload["units_per_case"]),
            required=bool(payload["required"]),
            stock_qty=int(payload["stock_qty"]),
            restock_in_schedule_qty=int(payload["restock_in_schedule_qty"]),
            capacity_sets_now=int(payload["capacity_sets_now"]),
            capacity_sets_final=int(payload["capacity_sets_final"]),
            allocated_sets=int(payload["allocated_sets"]),
            allocated_qty=int(payload["allocated_qty"]),
            held_qty=int(payload["held_qty"]),
            released_qty=int(payload["released_qty"]),
            is_bottleneck=bool(payload["is_bottleneck"]),
            status=str(payload["status"]),
            kit_ids=tuple(str(k) for k in payload.get("kit_ids", [])),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "units_per_case": self.units_per_case,
            "required": self.required,
            "stock_qty": self.stock_qty,
            "restock_in_schedule_qty": self.restock_in_schedule_qty,
            "capacity_sets_now": self.capacity_sets_now,
            "capacity_sets_final": self.capacity_sets_final,
            "allocated_sets": self.allocated_sets,
            "allocated_qty": self.allocated_qty,
            "held_qty": self.held_qty,
            "released_qty": self.released_qty,
            "is_bottleneck": self.is_bottleneck,
            "status": self.status,
            "kit_ids": list(self.kit_ids),
        }


@dataclass(frozen=True)
class SetQuotaPlan:
    """复合术式成套配额方案：以可完整成台套数为准并受短板库存制约。"""

    set_id: str
    procedure_family: str
    anatomy: str
    status: str
    demanded_sets: int
    complete_sets: int
    complete_sets_now: int
    held_sets: int
    released_sets: int
    bottleneck_role: str | None
    restock_pending: bool
    scheduled_date: str
    roles: tuple[SetRolePlan, ...]
    components: tuple[SetComponentAllocation, ...]
    recall_entries: tuple[SetRecallEntry, ...]
    note: str = ""

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SetQuotaPlan":
        return cls(
            set_id=str(payload["set_id"]),
            procedure_family=str(payload["procedure_family"]),
            anatomy=str(payload["anatomy"]),
            status=str(payload["status"]),
            demanded_sets=int(payload["demanded_sets"]),
            complete_sets=int(payload["complete_sets"]),
            complete_sets_now=int(payload["complete_sets_now"]),
            held_sets=int(payload["held_sets"]),
            released_sets=int(payload["released_sets"]),
            bottleneck_role=(
                str(payload["bottleneck_role"]) if payload.get("bottleneck_role") is not None else None
            ),
            restock_pending=bool(payload["restock_pending"]),
            scheduled_date=str(payload["scheduled_date"]),
            roles=tuple(SetRolePlan.from_dict(r) for r in payload.get("roles", [])),
            components=tuple(SetComponentAllocation.from_dict(c) for c in payload.get("components", [])),
            recall_entries=tuple(SetRecallEntry.from_dict(e) for e in payload.get("recall_entries", [])),
            note=str(payload.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "set_id": self.set_id,
            "procedure_family": self.procedure_family,
            "anatomy": self.anatomy,
            "status": self.status,
            "demanded_sets": self.demanded_sets,
            "complete_sets": self.complete_sets,
            "complete_sets_now": self.complete_sets_now,
            "held_sets": self.held_sets,
            "released_sets": self.released_sets,
            "bottleneck_role": self.bottleneck_role,
            "restock_pending": self.restock_pending,
            "scheduled_date": self.scheduled_date,
            "roles": [role.to_dict() for role in self.roles],
            "components": [comp.to_dict() for comp in self.components],
            "recall_entries": [entry.to_dict() for entry in self.recall_entries],
            "note": self.note,
        }


@dataclass(frozen=True)
class KitAllocation:
    """单个手术包按最大余额法分得的精确台次配额。"""

    kit_id: str
    vendor_id: str
    title: str
    target_weight: float
    exact_quota: float
    allocated_qty: int
    available_qty: int
    calibrated_prob: float
    fused_score: float

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "KitAllocation":
        return cls(
            kit_id=str(payload["kit_id"]),
            vendor_id=str(payload["vendor_id"]),
            title=str(payload["title"]),
            target_weight=float(payload["target_weight"]),
            exact_quota=float(payload["exact_quota"]),
            allocated_qty=int(payload["allocated_qty"]),
            available_qty=int(payload["available_qty"]),
            calibrated_prob=float(payload["calibrated_prob"]),
            fused_score=float(payload["fused_score"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kit_id": self.kit_id,
            "vendor_id": self.vendor_id,
            "title": self.title,
            "target_weight": round(self.target_weight, 6),
            "exact_quota": round(self.exact_quota, 6),
            "allocated_qty": self.allocated_qty,
            "available_qty": self.available_qty,
            "calibrated_prob": round(self.calibrated_prob, 4),
            "fused_score": round(self.fused_score, 6),
        }


@dataclass(frozen=True)
class QuotaPlan:
    """最终履约配额方案（含缓存状态与策略版本摘要）。"""

    requisition_id: str
    status_code: str
    demand_qty: int
    allocated_total: int
    conserved_exact: bool
    cache_status: str
    invalidated_stale_count: int
    license_digest: str
    stock_digest: str
    allocations: tuple[KitAllocation, ...]
    note: str = ""
    set_plan: SetQuotaPlan | None = None

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "QuotaPlan":
        raw_set_plan = payload.get("set_plan")
        return cls(
            requisition_id=str(payload["requisition_id"]),
            status_code=str(payload["status_code"]),
            demand_qty=int(payload["demand_qty"]),
            allocated_total=int(payload["allocated_total"]),
            conserved_exact=bool(payload["conserved_exact"]),
            cache_status=str(payload["cache_status"]),
            invalidated_stale_count=int(payload.get("invalidated_stale_count", 0)),
            license_digest=str(payload["license_digest"]),
            stock_digest=str(payload["stock_digest"]),
            allocations=tuple(KitAllocation.from_dict(item) for item in payload.get("allocations", [])),
            note=str(payload.get("note", "")),
            set_plan=SetQuotaPlan.from_dict(raw_set_plan) if raw_set_plan else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "requisition_id": self.requisition_id,
            "status_code": self.status_code,
            "demand_qty": self.demand_qty,
            "allocated_total": self.allocated_total,
            "conserved_exact": self.conserved_exact,
            "cache_status": self.cache_status,
            "invalidated_stale_count": self.invalidated_stale_count,
            "license_digest": self.license_digest,
            "stock_digest": self.stock_digest,
            "allocations": [item.to_dict() for item in self.allocations],
            "note": self.note,
            "set_plan": self.set_plan.to_dict() if self.set_plan is not None else None,
        }
