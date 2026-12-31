from fastapi import APIRouter

from app.api.v1 import (
    approvals,
    auth,
    cases,
    documents,
    drafts,
    knowledge,
    orders,
    refund_runs,
    support_teams,
)

router = APIRouter(prefix="/api/v1")
router.include_router(auth.router)
router.include_router(cases.router)
router.include_router(drafts.router)
router.include_router(refund_runs.router)
router.include_router(approvals.router)
router.include_router(orders.router)
router.include_router(support_teams.router)
router.include_router(documents.router)
router.include_router(knowledge.router)
