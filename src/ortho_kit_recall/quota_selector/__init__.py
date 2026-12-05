"""M6 主副厂商配额最大余额法精确分配、复合术式成套配额与版本感知召回缓存模块。"""

from .contracts import (
    CompositeContext,
    CompositeRoleSpec,
    CompositeSetSpec,
    KitAllocation,
    QuotaPlan,
    RestockInfo,
    SetComponentAllocation,
    SetQuotaPlan,
    SetRecallEntry,
    SetRolePlan,
)
from .service import QuotaSelectorService
from .set_composer import CompositeSetAllocator

__all__ = [
    "CompositeContext",
    "CompositeRoleSpec",
    "CompositeSetAllocator",
    "CompositeSetSpec",
    "KitAllocation",
    "QuotaPlan",
    "QuotaSelectorService",
    "RestockInfo",
    "SetComponentAllocation",
    "SetQuotaPlan",
    "SetRecallEntry",
    "SetRolePlan",
]
