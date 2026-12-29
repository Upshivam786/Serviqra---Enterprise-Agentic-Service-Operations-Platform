"""What the AI drafts once a request for a refund has ended. Written by code, never a model.

The words are fixed, and the amount and the order come from the saved request. The
note of the manager is not even a parameter here, so it can never reach the customer.
"""

from decimal import Decimal

from app.models import ApprovalStatus, HandoverReason

HANDOVERS = {
    ApprovalStatus.EXPIRED: HandoverReason.APPROVAL_EXPIRED,
    ApprovalStatus.CANCELLED: HandoverReason.APPROVAL_CANCELLED,
    ApprovalStatus.FAILED: HandoverReason.REFUND_FAILED,
}


def message(
    status: ApprovalStatus, *, order_number: str, amount: Decimal, currency: str
) -> str | None:
    """One sentence on each line. None if the support agent has to decide what to write."""
    if status is ApprovalStatus.EXECUTED:
        return (
            f"Your refund of {currency} {amount:,.2f} for order {order_number} was made.\n"
            "If you have any questions, please reply to this message."
        )
    if status is ApprovalStatus.REJECTED:
        return (
            f"We checked your request and cannot refund order {order_number}.\n"
            "If you have any questions, please reply to this message."
        )
    return None
