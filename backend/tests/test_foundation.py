from unittest.mock import MagicMock
import pytest
from fastapi.testclient import TestClient
from file_platform.config import Settings, DatabaseSettings, ConfigurationError
from file_platform.main import create_app


@pytest.fixture
def configured(monkeypatch, tmp_path):
    variables = {"MYSQL_HOST": "mysql", "MYSQL_DATABASE": "file_platform",
                 "MYSQL_USER": "fileapp", "REDIS_HOST": "redis",
                 "OBS_ENDPOINT": "https://obs.example.com", "OBS_BUCKET": "test-only",
                 "OBS_REGION": "test-region", "MYSQL_PORT": "3306", "REDIS_PORT": "6379",
                 "AUTH_PUBLIC_ORIGIN": "https://localhost"}
    for key, value in variables.items():
        monkeypatch.setenv(key, value)
    for key in ["MYSQL_PASSWORD_FILE", "REDIS_PASSWORD_FILE",
                "OBS_ACCESS_KEY_ID_FILE", "OBS_SECRET_ACCESS_KEY_FILE"]:
        path = tmp_path / key
        path.write_text("test-only-secret:@/%!\n", encoding="utf-8")
        monkeypatch.setenv(key, str(path))
    return Settings.from_env()


def test_secret_repr_and_url(configured):
    assert "test-only-secret" not in repr(configured)
    assert "test-only-secret" not in str(configured.database.url())
    assert configured.database.url().password == "test-only-secret:@/%!"


def test_missing_secret_is_not_defaulted(configured, monkeypatch):
    monkeypatch.setenv("MYSQL_PASSWORD_FILE", "/does-not-exist")
    with pytest.raises(ConfigurationError, match="MYSQL_PASSWORD_FILE"):
        Settings.from_env()


def test_empty_secret_rejected(configured, monkeypatch, tmp_path):
    path = tmp_path / "empty"
    path.write_text("")
    monkeypatch.setenv("OBS_SECRET_ACCESS_KEY_FILE", str(path))
    with pytest.raises(ConfigurationError, match="Empty secret"):
        Settings.from_env()


@pytest.mark.parametrize("endpoint", ["http://obs.example.com", "https://user:secret@obs.example.com", "https://obs.example.com/?secret=x"])
def test_endpoint_validation(configured, monkeypatch, endpoint):
    monkeypatch.setenv("OBS_ENDPOINT", endpoint)
    with pytest.raises(ConfigurationError):
        Settings.from_env()


@pytest.mark.parametrize("db_fails,redis_fails", [(False, False), (True, False), (False, True), (True, True)])
def test_dependency_failure_keeps_liveness_and_hides_errors(configured, monkeypatch, db_fails, redis_fails):
    engine = MagicMock()
    engine._fp_maintenance = None
    cache = MagicMock()
    cache.ping.return_value = True
    if db_fails:
        engine.connect.side_effect = RuntimeError("private-db-credentials")
    if redis_fails:
        cache.ping.side_effect = RuntimeError("private-redis-credentials")
    monkeypatch.setattr("file_platform.main.create_database", lambda _: engine)
    monkeypatch.setattr("file_platform.main.Redis", lambda **_: cache)
    with TestClient(create_app(configured)) as client:
        response = client.get("/readyz")
        assert response.status_code == (503 if db_fails or redis_fails else 200)
        assert "private" not in response.text
        assert client.get("/livez").status_code == 200
        assert client.get("/docs").status_code == 404
    engine.dispose.assert_called_once()
    cache.close.assert_called_once()


def test_migration_settings_do_not_require_obs(configured, monkeypatch):
    monkeypatch.delenv("OBS_SECRET_ACCESS_KEY_FILE")
    assert DatabaseSettings.from_env().database == "file_platform"


@pytest.mark.parametrize("value", ["not-a-port", "0", "65536"])
def test_invalid_database_port(configured, monkeypatch, value):
    monkeypatch.setenv("MYSQL_PORT", value)
    with pytest.raises(ConfigurationError, match="Invalid port"):
        DatabaseSettings.from_env()


def test_real_clients_report_unavailable_dependencies(configured):
    from dataclasses import replace
    settings = replace(configured,
                       database=replace(configured.database, host="127.0.0.1", port=1),
                       redis_host="127.0.0.1", redis_port=1)
    with TestClient(create_app(settings)) as client:
        assert client.get("/livez").json() == {"status": "alive"}
        response = client.get("/readyz")
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready"}
