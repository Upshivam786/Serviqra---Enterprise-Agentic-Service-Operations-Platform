"""Importing this package registers every model on `Base.metadata`."""

from app.models.approval import ApprovalRequest, ApprovalStatus
from app.models.audit import AuditEvent
from app.models.base import Base
from app.models.customer import Customer
from app.models.order import Order, OrderStatus
from app.models.user import Role, RoleName, User, UserRole

__all__ = [
    "ApprovalRequest",
    "ApprovalStatus",
    "AuditEvent",
    "Base",
    "Customer",
    "Order",
    "OrderStatus",
    "Role",
    "RoleName",
    "User",
    "UserRole",
]
