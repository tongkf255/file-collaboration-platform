"""HTTP contracts locally; the same suite can use isolated real MySQL and Redis."""
from dataclasses import replace
from datetime import timedelta
import os
from types import SimpleNamespace
from unittest.mock import MagicMock
import uuid
import pytest
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine, event, select, delete
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.exc import OperationalError
from argon2 import PasswordHasher
from file_platform import auth
from file_platform.config import Settings, DatabaseSettings, AuthSettings, ConfigurationError
from file_platform.database import Base, create_database
from file_platform.main import create_app
from file_platform.models import User, SessionRecord
from file_platform.passwords import hash_password, verify_password, HASHER
from file_platform.identity import token_digest

PASSWORD = "integration-test-password-only"
ORIGIN = "https://files.example.test"


class LocalLimiter:
    """HTTP unit-test double. Actual Lua, TTL and concurrency are tested separately."""
    def __init__(self):
        self.counts = {}

    def eval(self, script, number, account, source, account_max, source_max, window):
        if self.counts.get(account, 0) >= account_max or self.counts.get(source, 0) >= source_max:
            return window
        for key in (account, source):
            self.counts[key] = self.counts.get(key, 0) + 1
        return 0

    def close(self):
        pass


@pytest.fixture(scope="module")
def auth_engine():
    if os.environ.get("RUN_MYSQL_INTEGRATION") == "1":
        settings = DatabaseSettings.from_env()
        assert settings.database.startswith("test_")
        engine = create_database(settings)
    else:
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        @event.listens_for(engine, "connect")
        def configure(connection, _):
            connection.create_function("CHAR_LENGTH", 1, len)
            connection.execute("PRAGMA foreign_keys=ON")
        Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def password_hash():
    return hash_password(PASSWORD)


@pytest.fixture
def account(auth_engine, password_hash):
    with Session(auth_engine) as db, db.begin():
        user = User(username="auth_" + uuid.uuid4().hex[:16], display_name="测试成员", password_hash=password_hash)
        db.add(user); db.flush()
        result = SimpleNamespace(id=user.id, username=user.username)
    yield result
    with Session(auth_engine) as db, db.begin():
        db.execute(delete(SessionRecord).where(SessionRecord.user_id == result.id))
        db.execute(delete(User).where(User.id == result.id))


@pytest.fixture
def cache():
    if os.environ.get("RUN_AUTH_REDIS_INTEGRATION") == "1":
        assert os.environ.get("RUN_MYSQL_INTEGRATION") == "1"
        assert os.environ["MYSQL_DATABASE"].startswith("test_")
        result = Redis(host="127.0.0.1", port=int(os.environ["AUTH_TEST_REDIS_PORT"]),
                       socket_timeout=2, socket_connect_timeout=2)
        # This is the isolated, disposable Redis started by the test runner.
        result.flushdb()
    else:
        result = LocalLimiter()
    yield result
    result.close()


@pytest.fixture
def client(monkeypatch, auth_engine, cache, account):
    settings = Settings(DatabaseSettings("unused", 3306, "test_unused", "test", "test"),
                        "unused", 6379, "test", "https://obs.example.test", "test", "test", "test", "test",
                        AuthSettings(public_origin=ORIGIN))
    # Prevent lifespan disposal of the shared test engine.
    proxy = MagicMock(wraps=auth_engine)
    proxy._fp_maintenance = getattr(auth_engine, '_fp_maintenance', None)
    proxy.dispose = lambda: None
    monkeypatch.setattr("file_platform.main.create_database", lambda _: proxy)
    monkeypatch.setattr("file_platform.main.Redis", lambda **_: cache)
    with TestClient(create_app(settings), base_url=ORIGIN) as result:
        result.app.state.database = auth_engine
        yield result


def csrf_headers(client):
    response = client.get("/api/v1/auth/csrf")
    assert response.status_code == 200
    return {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}


def login(client, account, password=PASSWORD, headers=None):
    return client.post("/api/v1/auth/login", headers=headers or csrf_headers(client),
                       json={"username": account.username, "password": password})


def test_login_me_logout_and_stolen_cookie_replay(client, account, auth_engine):
    assert client.get("/api/v1/auth/me").status_code == 401
    response = login(client, account)
    assert response.status_code == 200
    assert response.json()["user"] == {"id": account.id, "username": account.username, "display_name": "测试成员", "must_change_password": False}
    raw = client.cookies.get(auth.SESSION_COOKIE)
    assert raw and len(raw) == 43
    assert raw not in response.text and PASSWORD not in response.text
    with Session(auth_engine) as db:
        row = db.scalar(select(SessionRecord).where(SessionRecord.user_id == account.id))
        assert row.token_hash == token_digest(raw) and row.token_hash != raw
        assert row.expires_at - row.created_at == timedelta(hours=8)
    assert client.get("/api/v1/auth/me").status_code == 200
    logout = client.post("/api/v1/auth/logout", headers=csrf_headers(client))
    assert logout.status_code == 204 and logout.content == b""
    assert client.cookies.get(auth.SESSION_COOKIE) is None
    client.cookies.set(auth.SESSION_COOKIE, raw)
    assert client.get("/api/v1/auth/me").status_code == 401
    assert client.post("/api/v1/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": auth.csrf_value(raw)}).status_code == 204


def test_cookie_flags_rotation_and_no_store(client, account, auth_engine):
    pre = client.get("/api/v1/auth/csrf")
    assert "Secure" in pre.headers["set-cookie"] and "HttpOnly" in pre.headers["set-cookie"]
    response = login(client, account)
    old_token = client.cookies.get(auth.SESSION_COOKIE)
    old_csrf = response.json()["csrf_token"]
    cookies = response.headers.get_list("set-cookie")
    session_cookie = next(c for c in cookies if c.startswith(auth.SESSION_COOKIE+"="))
    for expected in ("Secure", "HttpOnly", "SameSite=strict", "Path=/", "Max-Age=28800"):
        assert expected in session_cookie
    assert "Domain=" not in session_cookie
    assert client.cookies.get(auth.PREAUTH_COOKIE) is None
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-request-id"]
    second = login(client, account)
    assert second.status_code == 200
    assert client.cookies.get(auth.SESSION_COOKIE) != old_token
    assert second.json()["csrf_token"] != old_csrf
    with Session(auth_engine) as db:
        assert db.scalar(select(SessionRecord).where(SessionRecord.token_hash == token_digest(old_token))).revoked_at
    assert client.post("/api/v1/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": old_csrf}).status_code == 403


@pytest.mark.parametrize("kind", ["wrong_password", "missing_user", "disabled"])
def test_generic_credentials_failure(client, account, auth_engine, kind):
    username = account.username
    if kind == "missing_user": username = "nonexistent_account"
    if kind == "disabled":
        with Session(auth_engine) as db, db.begin(): db.get(User, account.id).status = "DISABLED"
    response = client.post("/api/v1/auth/login", headers=csrf_headers(client),
                           json={"username": username, "password": "wrong-password" if kind == "wrong_password" else PASSWORD})
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"
    assert response.json()["message"] == "账号或密码不正确"
    assert not client.cookies.get(auth.SESSION_COOKIE)


@pytest.mark.parametrize("kind", ["no_origin", "wrong_origin", "null_origin", "no_csrf", "wrong_csrf", "cross_site"])
def test_login_csrf_required(client, account, kind):
    headers = csrf_headers(client)
    if kind == "no_origin": headers.pop("Origin")
    if kind == "wrong_origin": headers["Origin"] = "https://evil.example.test"
    if kind == "null_origin": headers["Origin"] = "null"
    if kind == "no_csrf": headers.pop("X-CSRF-Token")
    if kind == "wrong_csrf": headers["X-CSRF-Token"] = "f" * 64
    if kind == "cross_site": headers["Sec-Fetch-Site"] = "cross-site"
    assert login(client, account, headers=headers).status_code == 403


def test_logout_csrf_and_csrf_endpoint_origin(client, account):
    assert client.get("/api/v1/auth/csrf", headers={"Origin": "https://evil.example.test"}).status_code == 403
    assert login(client, account).status_code == 200
    assert client.post("/api/v1/auth/logout", headers={"Origin": ORIGIN}).status_code == 403
    assert client.get("/api/v1/auth/me").status_code == 200
    preflight = client.options("/api/v1/auth/login", headers={"Origin": "https://evil.example.test", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in preflight.headers


@pytest.mark.parametrize("change", ["disabled", "auth_version", "revoked", "absolute", "idle"])
def test_next_http_request_rejects_invalid_session(client, account, auth_engine, change):
    assert login(client, account).status_code == 200
    with Session(auth_engine) as db, db.begin():
        row = db.scalar(select(SessionRecord).where(SessionRecord.user_id == account.id))
        if change == "disabled": db.get(User, account.id).status = "DISABLED"
        if change == "auth_version": db.get(User, account.id).auth_version += 1
        if change == "revoked": row.revoked_at = auth.now_utc()
        if change in ("absolute", "idle"):
            row.created_at = auth.now_utc() - timedelta(hours=9)
            row.last_seen_at = auth.now_utc() - timedelta(minutes=31)
            if change == "absolute": row.expires_at = auth.now_utc() - timedelta(seconds=1)
    assert client.get("/api/v1/auth/me").status_code == 401


def test_activity_slides_idle_but_not_absolute_expiry(client, account, auth_engine):
    assert login(client, account).status_code == 200
    with Session(auth_engine) as db, db.begin():
        row = db.scalar(select(SessionRecord).where(SessionRecord.user_id == account.id))
        row.created_at -= timedelta(minutes=20)
        row.last_seen_at -= timedelta(minutes=10)
        old_seen, expiry = row.last_seen_at, row.expires_at
    assert client.get("/api/v1/auth/me").status_code == 200
    with Session(auth_engine) as db:
        row = db.scalar(select(SessionRecord).where(SessionRecord.user_id == account.id))
        assert row.last_seen_at > old_seen and row.expires_at == expiry


def test_account_limit_normalizes_username(client, account):
    client.app.state.auth = replace(client.app.state.auth, account_attempts=2)
    assert login(client, account, password="wrong").status_code == 401
    upper = SimpleNamespace(username=account.username.upper())
    assert login(client, upper, password="wrong").status_code == 401
    response = login(client, account)
    assert response.status_code == 429 and int(response.headers["retry-after"]) > 0


def test_source_limit_cannot_be_bypassed_with_forwarded_header(client, account):
    client.app.state.auth = replace(client.app.state.auth, source_attempts=2)
    for index in range(3):
        headers = csrf_headers(client); headers["X-Forwarded-For"] = f"192.0.2.{index+1}"
        result = login(client, SimpleNamespace(username="unknown_"+str(index)), headers=headers)
        assert result.status_code == (401 if index < 2 else 429)


@pytest.mark.parametrize("failure", ["redis", "database", "hash_capacity"])
def test_dependency_failure_closed_without_secrets(client, account, monkeypatch, failure):
    headers = csrf_headers(client)
    if failure == "redis":
        monkeypatch.setattr(client.app.state.redis, "eval", MagicMock(side_effect=RedisConnectionError("private-secret")))
    elif failure == "database":
        monkeypatch.setattr(client.app.state.database, "connect", MagicMock(side_effect=OperationalError("private-secret", {}, Exception())))
    else:
        from file_platform.passwords import PasswordCapacityError
        monkeypatch.setattr(auth, "verify_password", MagicMock(side_effect=PasswordCapacityError("private-secret")))
    response = login(client, account, headers=headers)
    assert response.status_code == 503 and "private-secret" not in response.text
    assert client.cookies.get(auth.SESSION_COOKIE) is None
    # Restore the connection before the account fixture deletes its test records.
    monkeypatch.undo()


@pytest.mark.parametrize("payload", [{"username": "valid", "password": "secret", "extra": "secret"},
    {"username": "valid", "password": 123}, {"username": "valid", "password": "x"*129},
    {"username": "bad!", "password": "secret"}])
def test_validation_does_not_echo_input(client, payload):
    response = client.post("/api/v1/auth/login", headers=csrf_headers(client), json=payload)
    assert response.status_code == 422
    assert response.json()["details"] == [] and "secret" not in response.text


def test_malformed_oversized_and_form_requests(client):
    headers = csrf_headers(client)
    assert client.post("/api/v1/auth/login", headers=headers, data={"password": "secret"}).status_code == 415
    headers["Content-Type"] = "application/json"
    assert client.post("/api/v1/auth/login", headers=headers, content=b"{").status_code == 422
    assert client.post("/api/v1/auth/login", headers=headers, content=b"x"*4097).status_code == 413


def test_disable_during_password_check_cannot_create_session(client, account, monkeypatch, auth_engine):
    original = auth.verify_password
    def concurrent_change(stored, password):
        result = original(stored, password)
        with Session(auth_engine) as db, db.begin(): db.get(User, account.id).status = "DISABLED"
        return result
    monkeypatch.setattr(auth, "verify_password", concurrent_change)
    assert login(client, account).status_code == 401
    with Session(auth_engine) as db:
        assert db.scalar(select(SessionRecord).where(SessionRecord.user_id == account.id)) is None


def test_password_hash_and_rehash():
    first, second = hash_password(PASSWORD), hash_password(PASSWORD)
    assert first != second and first.startswith("$argon2id$")
    assert verify_password(first, PASSWORD) == (True, None)
    assert verify_password(first, "wrong") == (False, None)
    assert verify_password(None, PASSWORD) == (False, None)
    assert verify_password("broken", PASSWORD) == (False, None)
    legacy = PasswordHasher(time_cost=1, memory_cost=8192).hash(PASSWORD)
    valid, replacement = verify_password(legacy, PASSWORD)
    assert valid and replacement and not HASHER.check_needs_rehash(replacement)
    with pytest.raises(ValueError): hash_password("short")


@pytest.mark.parametrize("origin", ["http://files.example.com", "https://files.example.com/", "https://a:b@files.example.com", "https://files.example.com?x=1"])
def test_invalid_auth_origin_rejected(origin):
    with pytest.raises(ConfigurationError): AuthSettings(public_origin=origin)


def test_invalid_timeouts_rejected():
    with pytest.raises(ConfigurationError): AuthSettings(absolute_seconds=1, idle_seconds=2)
    with pytest.raises(ConfigurationError): AuthSettings(account_attempts=0)


def test_real_redis_limiter_atomic_ttl_and_recovery(cache):
    if not isinstance(cache, Redis): pytest.skip("Disposable Redis not enabled")
    from concurrent.futures import ThreadPoolExecutor
    import time
    def attempt(_): return cache.eval(auth.RATE_SCRIPT, 2, "test:account", "test:source", 3, 50, 2)
    with ThreadPoolExecutor(max_workers=10) as pool: results = list(pool.map(attempt, range(12)))
    assert results.count(0) == 3
    assert 0 < cache.ttl("test:account") <= 2
    assert int(cache.get("test:account")) == 3
    time.sleep(2.1)
    assert attempt(0) == 0
