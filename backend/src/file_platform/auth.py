"""Same-origin cookie authentication. No public registration or default credentials."""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import re
import secrets
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, field_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from .identity import token_digest
from .models import User, SessionRecord, normalize_username
from .passwords import verify_password

router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])
SESSION_COOKIE = "__Host-fp-session"
PREAUTH_COOKIE = "__Host-fp-preauth"
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")
logger = logging.getLogger("file_platform.auth")

# One atomic operation for both limits; rejected requests do not keep extending TTLs.
RATE_SCRIPT = """
local blocked = 0
for i = 1, 2 do
  if tonumber(redis.call('GET', KEYS[i]) or '0') >= tonumber(ARGV[i]) then
    blocked = math.max(blocked, redis.call('TTL', KEYS[i]), 1)
  end
end
if blocked > 0 then return blocked end
for i = 1, 2 do
  local count = redis.call('INCR', KEYS[i])
  if count == 1 then redis.call('EXPIRE', KEYS[i], ARGV[3]) end
end
return 0
"""


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str, headers=None):
        self.status, self.code, self.message = status, code, message
        self.headers = headers or {}


def unauthorized():
    return AuthError(401, "unauthenticated", "请登录后重试")


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def cookie_token(request: Request, name: str) -> str | None:
    value = request.cookies.get(name, "")
    return value if TOKEN_PATTERN.fullmatch(value) else None


def csrf_value(token: str) -> str:
    # Session-bound value; neither the database token hash nor the bearer token is exposed.
    return hmac.new(token.encode("ascii"), b"file-platform:csrf:v1", hashlib.sha256).hexdigest()


def check_origin(request: Request):
    if (request.headers.get("origin") != request.app.state.auth.public_origin
            or request.headers.get("sec-fetch-site") == "cross-site"):
        raise AuthError(403, "csrf_rejected", "请求来源或安全校验不通过")


def check_csrf(request: Request, token: str | None):
    check_origin(request)
    value = request.headers.get("x-csrf-token", "")
    if (token is None or len(value) != 64 or not value.isascii()
            or not hmac.compare_digest(value, csrf_value(token))):
        raise AuthError(403, "csrf_rejected", "请求来源或安全校验不通过")


def set_cookie(response: Response, name: str, token: str, lifetime: int):
    response.set_cookie(name, token, max_age=lifetime, secure=True, httponly=True,
                        samesite="strict", path="/")


def clear_cookie(response: Response, name: str):
    response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="strict")


def user_payload(user: User):
    return {"id": user.id, "username": user.username, "display_name": user.display_name,
            "must_change_password": user.must_change_password}


def enforce_rate_limit(request: Request, username_key: str):
    config = request.app.state.auth
    # Only ASGI's client address is trusted, never arbitrary X-Forwarded-For headers.
    source = request.client.host if request.client else "unknown"
    keys = ["auth:login:account:" + token_digest(username_key),
            "auth:login:source:" + token_digest(source)]
    retry = int(request.app.state.redis.eval(RATE_SCRIPT, 2, *keys,
                config.account_attempts, config.source_attempts, config.rate_window_seconds))
    if retry:
        raise AuthError(429, "login_rate_limited", "登录尝试过于频繁，请稍后重试",
                        {"Retry-After": str(retry)})


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    username: str
    password: SecretStr

    @field_validator("username")
    @classmethod
    def valid_username(cls, value):
        normalize_username(value)
        return value

    @field_validator("password")
    @classmethod
    def valid_password(cls, value):
        if not 1 <= len(value.get_secret_value()) <= 128:
            raise ValueError("Invalid password length")
        return value


async def login_body(request: Request) -> LoginBody:
    token = cookie_token(request, SESSION_COOKIE) or cookie_token(request, PREAUTH_COOKIE)
    check_csrf(request, token)
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
        raise AuthError(415, "json_required", "请使用 JSON 请求")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4096:
            raise AuthError(413, "request_too_large", "请求内容过大")
    try:
        return LoginBody.model_validate(json.loads(body))
    except (ValueError, ValidationError):
        # Never include Pydantic input/error objects: they may contain the password.
        raise AuthError(422, "invalid_login_request", "登录请求格式不正确") from None


@router.get("/csrf")
def get_csrf(request: Request, response: Response):
    if (request.headers.get("sec-fetch-site") == "cross-site" or
        (request.headers.get("origin") is not None and
         request.headers["origin"] != request.app.state.auth.public_origin)):
        raise AuthError(403, "csrf_rejected", "请求来源或安全校验不通过")
    token = cookie_token(request, SESSION_COOKIE)
    if token is None:
        token = cookie_token(request, PREAUTH_COOKIE) or secrets.token_urlsafe(32)
        set_cookie(response, PREAUTH_COOKIE, token, 600)
    return {"csrf_token": csrf_value(token)}


@router.post("/login")
def login(request: Request, response: Response, body: LoginBody = Depends(login_body)):
    key = normalize_username(body.username)
    enforce_rate_limit(request, key)
    with Session(request.app.state.database) as db:
        candidate = db.scalar(select(User).where(User.username_key == key))
        snapshot = ((candidate.id, candidate.password_hash, candidate.auth_version)
                    if candidate is not None else None)
    # Expensive hashing is done outside the database transaction and row lock.
    valid, replacement = verify_password(snapshot[1] if snapshot else None,
                                          body.password.get_secret_value())
    if not valid:
        logger.info("login_rejected", extra={"request_id": request.state.request_id})
        raise AuthError(401, "invalid_credentials", "账号或密码不正确")
    with Session(request.app.state.database) as db, db.begin():
        user = db.scalar(select(User).where(User.id == snapshot[0]).with_for_update())
        if (user is None or user.deleted_at is not None or user.status != "ACTIVE" or user.password_hash != snapshot[1]
                or user.auth_version != snapshot[2]):
            raise AuthError(401, "invalid_credentials", "账号或密码不正确")
        instant = now_utc()
        if replacement:
            user.password_hash = replacement
        previous = cookie_token(request, SESSION_COOKIE)
        if previous:
            db.execute(update(SessionRecord).where(SessionRecord.token_hash == token_digest(previous),
                         SessionRecord.revoked_at.is_(None)).values(revoked_at=instant))
        token = secrets.token_urlsafe(32)
        lifetime = request.app.state.auth.absolute_seconds
        db.add(SessionRecord(user_id=user.id, token_hash=token_digest(token),
                            auth_version=user.auth_version, created_at=instant,
                            last_seen_at=instant, expires_at=instant+timedelta(seconds=lifetime)))
        payload = user_payload(user)
    set_cookie(response, SESSION_COOKIE, token, lifetime)
    clear_cookie(response, PREAUTH_COOKIE)
    logger.info("login_succeeded", extra={"request_id": request.state.request_id, "user_id": payload["id"]})
    return {"user": payload, "csrf_token": csrf_value(token)}


def locked_session(db: Session, token: str | None, config):
    if token is None:
        raise unauthorized()
    # Read and update under a row lock so concurrent requests cannot undo revocation
    # or revive idle-expired sessions. Each HTTP call owns a fresh transaction.
    digest = token_digest(token)
    user_id = db.scalar(select(SessionRecord.user_id).where(SessionRecord.token_hash == digest))
    if user_id is None:
        raise unauthorized()
    # Match login's user-before-session lock order. Locking reads see committed changes.
    user = db.scalar(select(User).where(User.id == user_id).with_for_update())
    session = db.scalar(select(SessionRecord).where(SessionRecord.token_hash == digest).with_for_update())
    if user is None or session is None:
        raise unauthorized()
    instant = now_utc()
    if (session.revoked_at is not None or user.deleted_at is not None or user.status != "ACTIVE"
            or session.auth_version != user.auth_version or session.expires_at <= instant
            or session.last_seen_at + timedelta(seconds=config.idle_seconds) <= instant
            or session.created_at > instant or session.last_seen_at > instant):
        raise unauthorized()
    return session, user, instant


@router.get("/me")
def me(request: Request):
    token = cookie_token(request, SESSION_COOKIE)
    with Session(request.app.state.database) as db, db.begin():
        session, user, instant = locked_session(db, token, request.app.state.auth)
        session.last_seen_at = instant
        return {"user": user_payload(user)}


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response):
    token = cookie_token(request, SESSION_COOKIE)
    check_csrf(request, token)
    with Session(request.app.state.database) as db, db.begin():
        # Idempotent even if the session has already expired or been revoked.
        db.execute(update(SessionRecord).where(SessionRecord.token_hash == token_digest(token),
                    SessionRecord.revoked_at.is_(None)).values(revoked_at=now_utc()))
    clear_cookie(response, SESSION_COOKIE)
    clear_cookie(response, PREAUTH_COOKIE)
    logger.info("logout", extra={"request_id": request.state.request_id})
