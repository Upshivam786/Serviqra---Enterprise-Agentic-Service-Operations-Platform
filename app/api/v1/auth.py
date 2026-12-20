from fastapi import APIRouter, HTTPException, Response, status

from app.schemas.auth import LoginRequest, TokenResponse
from app.schemas.user import UserResponse
from app.security.dependencies import CurrentUser, SessionDep, SettingsDep
from app.security.tokens import create_access_token
from app.services.auth import InvalidCredentialsError, authenticate

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login")
def login(
    body: LoginRequest, response: Response, session: SessionDep, settings: SettingsDep
) -> TokenResponse:
    try:
        user = authenticate(session, body.email, body.password.get_secret_value())
    except InvalidCredentialsError:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(
        access_token=create_access_token(user.id, settings),
        expires_in=settings.access_token_expire_minutes * 60,
    )


@router.get("/me")
def me(user: CurrentUser) -> UserResponse:
    return UserResponse.from_user(user)
