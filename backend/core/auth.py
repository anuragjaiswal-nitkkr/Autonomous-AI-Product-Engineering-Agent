"""Authentication: password hashing, demo users, login, and JWT access tokens.

Passwords: PBKDF2-HMAC-SHA256 from Python's standard library (hashlib), with a random
16-byte salt per user. Stored format:  pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>
Storing the iteration count lets us raise it later without breaking old hashes.

Tokens: JWT signed with HS256 using JWT_SECRET from .env. The clock is injected (`now`),
so expiry can be tested without waiting.
"""

import hashlib
import hmac
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

import jwt

from backend.core import audit
from backend.core.config import Settings

ROLES: tuple[str, ...] = ("ops_user", "pm_stakeholder", "engineer", "admin")

# DEMO ONLY. These accounts exist so reviewers can try the app; never use them in production.
DEMO_USERS: dict[str, tuple[str, str]] = {
    # username: (role, password)
    "ops_user": ("ops_user", "ops-demo-pass"),
    "pm_stakeholder": ("pm_stakeholder", "pm-demo-pass"),
    "engineer": ("engineer", "eng-demo-pass"),
    "admin": ("admin", "admin-demo-pass"),
}


@dataclass(frozen=True)
class User:
    id: int
    username: str
    role: str


class AuthError(Exception):
    """Wrong username/password."""


class InvalidToken(Exception):
    """Token is expired, tampered with, or malformed."""


# ---------------------------------------------------------------- passwords
def hash_password(password: str, iterations: int) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, iterations_text, salt_hex, digest_hex = stored_hash.split("$")
    except ValueError:
        return False
    if algorithm != "pbkdf2_sha256":
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations_text)
    )
    # compare_digest takes the same time whether the first or last byte differs (no timing leak)
    return hmac.compare_digest(candidate.hex(), digest_hex)


# ---------------------------------------------------------------- users
def create_user(conn: sqlite3.Connection, username: str, role: str, password: str, iterations: int) -> User:
    if role not in ROLES:
        raise ValueError(f"unknown role '{role}'")
    cursor = conn.execute(
        "INSERT INTO users (username, role, password_hash) VALUES (?, ?, ?)",
        (username, role, hash_password(password, iterations)),
    )
    return User(id=int(cursor.lastrowid), username=username, role=role)


def get_user(conn: sqlite3.Connection, username: str) -> User | None:
    row = conn.execute("SELECT id, username, role FROM users WHERE username = ?", (username,)).fetchone()
    return User(id=row["id"], username=row["username"], role=row["role"]) if row else None


def seed_demo_users(conn: sqlite3.Connection, settings: Settings) -> list[User]:
    """Create the 4 demo users if they don't exist yet (idempotent)."""
    users = []
    for username, (role, password) in DEMO_USERS.items():
        existing = get_user(conn, username)
        users.append(existing or create_user(conn, username, role, password, settings.password_hash_iterations))
    return users


def authenticate(conn: sqlite3.Connection, username: str, password: str) -> User:
    row = conn.execute("SELECT id, username, role, password_hash FROM users WHERE username = ?",
                       (username,)).fetchone()
    if row is None or not verify_password(password, row["password_hash"]):
        audit.log_event(conn, "login_failed", actor=username)
        raise AuthError("invalid username or password")  # same message either way: don't reveal which
    audit.log_event(conn, "login_succeeded", actor=username)
    return User(id=row["id"], username=row["username"], role=row["role"])


# ---------------------------------------------------------------- tokens
def create_access_token(user: User, settings: Settings, now: datetime) -> str:
    claims = {
        "sub": str(user.id),
        "username": user.username,
        "role": user.role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.jwt_expiry_minutes)).timestamp()),
    }
    return jwt.encode(claims, settings.jwt_secret.get_secret_value(), algorithm=settings.jwt_algorithm)


def verify_token(token: str, settings: Settings, now: datetime) -> User:
    """Check the signature, then check expiry against the injected clock."""
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=[settings.jwt_algorithm],   # pin the algorithm: never trust the token's header
            # pyjwt's own time checks use the real clock; we check expiry ourselves with `now`.
            options={"verify_exp": False, "verify_iat": False, "verify_nbf": False,
                     "require": ["exp", "sub", "role"]},
        )
    except jwt.PyJWTError as error:
        raise InvalidToken(f"invalid token: {error}") from error

    if now.timestamp() >= claims["exp"]:
        raise InvalidToken("token expired")
    if claims["role"] not in ROLES:
        raise InvalidToken("unknown role in token")
    return User(id=int(claims["sub"]), username=claims["username"], role=claims["role"])


def login(conn: sqlite3.Connection, username: str, password: str, settings: Settings, now: datetime) -> str:
    """Username + password -> signed JWT."""
    return create_access_token(authenticate(conn, username, password), settings, now)
