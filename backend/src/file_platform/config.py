"""Read mounted secrets without putting credential values into errors."""
from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.parse import urlsplit
from sqlalchemy import URL


class ConfigurationError(ValueError):
    pass


def required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value.strip():
        raise ConfigurationError(f"Missing configuration: {name}")
    return value


def secret_file(name: str) -> str:
    path = required(name)
    try:
        value = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeError):
        raise ConfigurationError(f"Cannot read secret configured by {name}") from None
    if not value:
        raise ConfigurationError(f"Empty secret configured by {name}")
    return value


def port(name: str, default: str) -> int:
    try:
        result = int(os.environ.get(name, default))
        if not 1 <= result <= 65535:
            raise ValueError
        return result
    except ValueError:
        raise ConfigurationError(f"Invalid port: {name}") from None


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    database: str
    user: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls):
        return cls(required("MYSQL_HOST"), port("MYSQL_PORT", "3306"),
                   required("MYSQL_DATABASE"), required("MYSQL_USER"),
                   secret_file("MYSQL_PASSWORD_FILE"))

    def url(self) -> URL:
        return URL.create("mysql+pymysql", username=self.user, password=self.password,
                          host=self.host, port=self.port, database=self.database,
                          query={"charset": "utf8mb4"})


@dataclass(frozen=True)
class AuthSettings:
    public_origin: str = "https://localhost"
    absolute_seconds: int = 8 * 3600
    idle_seconds: int = 30 * 60
    rate_window_seconds: int = 300
    account_attempts: int = 10
    source_attempts: int = 50

    def __post_init__(self):
        try:
            parsed = urlsplit(self.public_origin)
            valid = (parsed.scheme == "https" and parsed.hostname and not parsed.username
                     and not parsed.password and not parsed.path and not parsed.query
                     and not parsed.fragment and parsed.port != 0
                     and self.public_origin == f"https://{parsed.netloc}")
        except ValueError:
            valid = False
        if not valid:
            raise ConfigurationError("AUTH_PUBLIC_ORIGIN must be an exact HTTPS origin without a path")
        values = (self.absolute_seconds, self.idle_seconds, self.rate_window_seconds,
                  self.account_attempts, self.source_attempts)
        if any(type(value) is not int or value <= 0 for value in values):
            raise ConfigurationError("Authentication limits must be positive integers")
        if self.idle_seconds > self.absolute_seconds:
            raise ConfigurationError("Idle timeout cannot exceed absolute timeout")

    @classmethod
    def from_env(cls):
        names = ("AUTH_ABSOLUTE_SECONDS", "AUTH_IDLE_SECONDS", "AUTH_RATE_WINDOW_SECONDS",
                 "AUTH_ACCOUNT_ATTEMPTS", "AUTH_SOURCE_ATTEMPTS")
        try:
            values = [int(os.environ.get(name, default)) for name, default in
                      zip(names, (28800, 1800, 300, 10, 50))]
        except ValueError:
            raise ConfigurationError("Authentication limits must be integers") from None
        return cls(required("AUTH_PUBLIC_ORIGIN"), *values)


@dataclass(frozen=True)
class Settings:
    database: DatabaseSettings
    redis_host: str
    redis_port: int
    redis_password: str = field(repr=False)
    obs_endpoint: str
    obs_bucket: str
    obs_region: str
    obs_access_key: str = field(repr=False)
    obs_secret_key: str = field(repr=False)
    auth: AuthSettings = field(default_factory=AuthSettings)

    redis_username: str | None = None

    @classmethod
    def from_env(cls):
        endpoint = required("OBS_ENDPOINT")
        try:
            parsed = urlsplit(endpoint)
            valid = (parsed.scheme == "https" and parsed.hostname and not parsed.username
                     and not parsed.password and not parsed.query and not parsed.fragment
                     and parsed.path in ("", "/"))
        except ValueError:
            valid = False
        if not valid:
            raise ConfigurationError("OBS_ENDPOINT must be an HTTPS endpoint without credentials")
        return cls(DatabaseSettings.from_env(), required("REDIS_HOST"),
                   port("REDIS_PORT", "6379"), secret_file("REDIS_PASSWORD_FILE"),
                   endpoint, required("OBS_BUCKET"), required("OBS_REGION"),
                   secret_file("OBS_ACCESS_KEY_ID_FILE"), secret_file("OBS_SECRET_ACCESS_KEY_FILE"),
                   AuthSettings.from_env(), os.environ.get("REDIS_USERNAME") or None)

@dataclass(frozen=True)
class FileSettings:
    max_file_bytes: int = 100 * 1024 * 1024
    space_quota_bytes: int = 1024 * 1024 * 1024
    upload_seconds: int = 3600
    operation_seconds: int = 300
    cleanup_grace_seconds: int = 3600
    upload_concurrency: int = 4
    download_concurrency: int = 4
    download_per_user: int = 2
    download_seconds: int = 300

    def __post_init__(self):
        if any(type(x) is not int or x<=0 for x in vars(self).values()):
            raise ConfigurationError('File limits must be positive integers')
        if self.max_file_bytes > 100*1024*1024:
            raise ConfigurationError('M2 maximum file size is 100 MiB')

    @classmethod
    def from_env(cls):
        try: return cls(**{name:int(os.environ.get('FILES_'+name.upper(),default)) for name,default in vars(cls()).items()})
        except ValueError: raise ConfigurationError('Invalid file limits') from None
