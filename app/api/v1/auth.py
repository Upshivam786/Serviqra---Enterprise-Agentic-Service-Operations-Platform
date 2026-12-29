from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import User
from app.schemas.auth import LoginRequest, TokenResponse
from app.schemas.error import error_responses
from app.schemas.user import UserResponse
from app.security import browser
from app.security.dependencies import CurrentUser, SessionDep, SettingsDep
from app.security.tokens import create_access_token
from app.services import sign_in_limit
from app.services.auth import InvalidCredentialsError, authenticate
from app.services.errors import ForeignOriginError, SignInLimitError

router = APIRouter(prefix="/auth", tags=["auth"])


def _sign_in(
    request: Request,
    session: Session,
    settings: Settings,
    body: LoginRequest,
    known: str | None = None,
) -> User:
    """The user, if email and password are right. Counts and limits what fails."""
    attempt = sign_in_limit.start(
        session,
        settings.sign_in_key,
        request.app.state.sign_in_limits,
        email=body.email,
        address=request.client.host if request.client else "",
        browser=known,
    )
    try:
        user = authenticate(session, body.email, body.password.get_secret_value())
    except InvalidCredentialsError:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    sign_in_limit.succeeded(session, attempt)
    return user


@router.post("/login", responses=error_responses(SignInLimitError))
def login(
    body: LoginRequest, request: Request, session: SessionDep, settings: SettingsDep
) -> TokenResponse:
    """For programs: a token for the `Authorization` header. Browsers use `/auth/session`."""
    user = _sign_in(request, session, settings, body)
    return TokenResponse(
        access_token=create_access_token(user.id, settings),
        expires_in=settings.access_token_expire_minutes * 60,
    )


@router.post("/session", responses=error_responses(ForeignOriginError, SignInLimitError))
def start_session(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
) -> UserResponse:
    """Sign in with a browser. The session is in a cookie that no script can read."""
    browser.check_origin(request, settings)
    known = browser.known(request, body.email, settings)
    user = _sign_in(request, session, settings, body, known)
    browser.start(response, user.id, settings)
    browser.remember(response, request, body.email, settings)
    return UserResponse.from_user(user)


@router.delete(
    "/session",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(ForeignOriginError),
)
def end_session(request: Request, response: Response, settings: SettingsDep) -> None:
    """Sign out: the browser forgets the session. Also works when it has already ended."""
    browser.check_origin(request, settings)
    browser.end(response)


@router.get("/me")
def me(user: CurrentUser) -> UserResponse:
    return UserResponse.from_user(user)
