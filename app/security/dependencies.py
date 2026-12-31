"""Centralized authentication and authorization dependencies."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db import get_session
from app.models import RoleName, User
from app.repositories import users as user_repository
from app.security import browser
from app.security.tokens import InvalidTokenError, decode_access_token, decode_session_token
from app.services.approval_policy import ApprovalRules
from app.services.caller import build_caller_context
from app.services.case_policy import CallerContext
from app.services.draft_limits import DraftLimits
from app.services.drafts import DraftModel
from app.services.knowledge_search import SearchEngine
from app.services.payment_provider import PaymentProvider

_bearer = HTTPBearer(auto_error=False, description="Token from POST /api/v1/auth/login")


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


def get_approval_rules(settings: SettingsDep) -> ApprovalRules:
    return ApprovalRules.of(settings)


ApprovalRulesDep = Annotated[ApprovalRules, Depends(get_approval_rules)]


def get_payment_provider(request: Request) -> PaymentProvider:
    return request.app.state.payment_provider


PaymentProviderDep = Annotated[PaymentProvider, Depends(get_payment_provider)]


def get_search_engine(request: Request) -> SearchEngine | None:
    return request.app.state.search_engine


SearchEngineDep = Annotated[SearchEngine | None, Depends(get_search_engine)]


def get_draft_model(request: Request) -> DraftModel | None:
    return request.app.state.draft_model


def get_draft_limits(request: Request) -> DraftLimits:
    return request.app.state.draft_limits


DraftModelDep = Annotated[DraftModel | None, Depends(get_draft_model)]
DraftLimitsDep = Annotated[DraftLimits, Depends(get_draft_limits)]


def get_refund_model(request: Request) -> DraftModel | None:
    return request.app.state.refund_model


def get_refund_rules(request: Request) -> ApprovalRules | None:
    """None while the AI may not ask for refunds."""
    return request.app.state.refund_rules


RefundModelDep = Annotated[DraftModel | None, Depends(get_refund_model)]
RefundRulesDep = Annotated[ApprovalRules | None, Depends(get_refund_rules)]


def get_current_user(
    request: Request,
    response: Response,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: SessionDep,
    settings: SettingsDep,
) -> User:
    """Who asks: by the token in the header, or else by the cookie of a browser.

    A wrong token in the header is never made good by a cookie.
    """
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "Invalid or missing credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    cookie = request.cookies.get(browser.SESSION_COOKIE)
    found = None
    try:
        if credentials is not None:
            user_id = decode_access_token(credentials.credentials, settings)
        elif cookie:
            found = decode_session_token(cookie, settings)
            user_id = found.user_id
        else:
            raise unauthorized
    except InvalidTokenError:
        raise unauthorized from None
    if found:
        browser.check_origin(request, settings)
    user = user_repository.get_by_id(session, user_id)
    if user is None or not user.is_active:
        raise unauthorized
    if found:
        browser.renew(response, found, settings)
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
