"""Centralized authentication and authorization dependencies."""

from collections.abc import Callable
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db import get_session
from app.models import RoleName, User
from app.repositories import users as user_repository
from app.security.tokens import InvalidTokenError, decode_access_token
from app.services.approval_policy import ApprovalRules
from app.services.caller import build_caller_context
from app.services.case_policy import CallerContext
from app.services.payment_provider import PaymentProvider

_bearer = HTTPBearer(auto_error=False, description="Token from POST /api/v1/auth/login")


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


def get_approval_rules(settings: SettingsDep) -> ApprovalRules:
    return ApprovalRules(
        agent_limit=settings.refund_agent_limit,
        manager_limit=settings.refund_manager_limit,
        overdue_after=timedelta(hours=settings.approval_overdue_hours),
        expires_after=timedelta(hours=settings.approval_expiry_hours),
        start_within=timedelta(hours=settings.approval_start_hours),
    )


ApprovalRulesDep = Annotated[ApprovalRules, Depends(get_approval_rules)]


def get_payment_provider(request: Request) -> PaymentProvider:
    return request.app.state.payment_provider


PaymentProviderDep = Annotated[PaymentProvider, Depends(get_payment_provider)]


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: SessionDep,
    settings: SettingsDep,
) -> User:
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "Invalid or missing credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise unauthorized
    try:
        user_id = decode_access_token(credentials.credentials, settings)
    except InvalidTokenError:
        raise unauthorized from None
    user = user_repository.get_by_id(session, user_id)
    if user is None or not user.is_active:
        raise unauthorized
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_caller(user: CurrentUser, session: SessionDep) -> CallerContext:
    return build_caller_context(session, user)


CurrentCaller = Annotated[CallerContext, Depends(get_caller)]


def require_roles(*allowed: RoleName) -> Callable[[User], User]:
    """Build a dependency that admits users holding any of the given roles."""
    if not allowed:
        raise ValueError("require_roles needs at least one role")

    def check_roles(user: CurrentUser) -> User:
        if user.role_names.isdisjoint(allowed):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        return user

    return check_roles
