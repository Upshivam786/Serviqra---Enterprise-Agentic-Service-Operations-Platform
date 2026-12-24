"""Importing this package registers every model on `Base.metadata`."""

from app.models.approval import (
    ApprovalAction,
    ApprovalRequest,
    ApprovalStatus,
    RefundReason,
    SimulatedRefund,
)
from app.models.audit import AuditEvent
from app.models.base import Base
from app.models.case import (
    Case,
    CaseCategory,
    CaseContentKind,
    CaseEvent,
    CaseEventContent,
    CaseEventType,
    CaseNote,
    CasePriority,
    CaseStatus,
    CaseVisibility,
)
from app.models.customer import Customer
from app.models.order import Order, OrderStatus
from app.models.support_team import SupportTeam, SupportTeamMember
from app.models.tool_call import ToolCall
from app.models.user import Role, RoleName, User, UserRole

__all__ = [
    "ApprovalAction",
    "ApprovalRequest",
    "ApprovalStatus",
    "AuditEvent",
    "Base",
    "Case",
    "CaseCategory",
    "CaseContentKind",
    "CaseEvent",
    "CaseEventContent",
    "CaseEventType",
    "CaseNote",
    "CasePriority",
    "CaseStatus",
    "CaseVisibility",
    "Customer",
    "Order",
    "OrderStatus",
    "RefundReason",
    "Role",
    "RoleName",
    "SimulatedRefund",
    "SupportTeam",
    "SupportTeamMember",
    "ToolCall",
    "User",
    "UserRole",
]
