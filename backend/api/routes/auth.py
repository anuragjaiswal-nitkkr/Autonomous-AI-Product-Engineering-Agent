"""POST /auth/login: username + password -> JWT. Reuses the existing PBKDF2 check and token code."""

from fastapi import APIRouter

from backend.api.dependencies import Conn, Svc
from backend.api.schemas import LoginIn, TokenOut
from backend.core import auth

router = APIRouter(tags=["auth"])


@router.post("/auth/login", response_model=TokenOut)
def login(body: LoginIn, conn: Conn, services: Svc) -> TokenOut:
    user = auth.authenticate(conn, body.username, body.password)   # wrong login -> AuthError -> 401 (audited)
    token = auth.create_access_token(user, services.settings, services.now())
    return TokenOut(access_token=token, expires_in_minutes=services.settings.jwt_expiry_minutes,
                    username=user.username, role=user.role)
