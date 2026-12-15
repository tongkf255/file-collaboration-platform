from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from redis.exceptions import RedisError
import uuid
from .auth import router, AuthError
from .passwords import PasswordCapacityError
from .m1 import router as m1_router
from .m2 import router as m2_router
from .jobs import router as jobs_router, JobSettings
from .object_store import ObsObjectStore, StorageError
from .config import FileSettings, ConfigurationError
from fastapi.exceptions import RequestValidationError
from .config import Settings
from .database import create_database
from .maintenance_gate import MaintenanceMiddleware, check_maintenance_binding, check_startup_environment, configuration as maintenance_configuration


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        config = settings or Settings.from_env()
        engine = create_database(config.database)
        cache = Redis(host=config.redis_host, port=config.redis_port,
                      password=config.redis_password, username=config.redis_username, socket_connect_timeout=2,
                      socket_timeout=2, retry=Retry(NoBackoff(), 0))
        app.state.database = engine
        app.state.maintenance = maintenance_configuration()
        app.state.redis = cache
        app.state.auth = config.auth
        app.state.files = FileSettings.from_env()
        app.state.jobs = JobSettings.from_env()
        app.state.object_store = ObsObjectStore(config)
        try:
            check_startup_environment(engine, app.state.jobs)
            yield
        finally:
            cache.close()
            engine.dispose()

    app = FastAPI(title="File Platform API", version="0.1.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(MaintenanceMiddleware)

    @app.middleware("http")
    async def response_headers(request, call_next):
        request.state.request_id = str(uuid.uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
            response.headers["Pragma"] = "no-cache"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(AuthError)
    async def auth_error(request, exc):
        return JSONResponse({"code": exc.code, "message": exc.message,
                             "request_id": request.state.request_id, "details": []},
                            status_code=exc.status, headers=exc.headers)

    async def unavailable(request, exc):
        return await auth_error(request, AuthError(503, "service_unavailable", "服务暂不可用，请稍后重试"))

    for error_type in (SQLAlchemyError, RedisError, PasswordCapacityError, StorageError, ConfigurationError):
        app.add_exception_handler(error_type, unavailable)
    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return await auth_error(request, AuthError(422, "invalid_request", "请求格式不正确"))

    app.include_router(router)
    app.include_router(m1_router)
    app.include_router(m2_router)
    app.include_router(jobs_router)

    @app.get("/livez")
    def live():
        # Dependency outages must not cause an application restart loop.
        return {"status": "alive"}

    @app.get("/readyz")
    def ready():
        healthy = True
        try:
            with app.state.database.connect().execution_options(fp_readiness_probe=True) as connection:
                connection.execute(text("SELECT 1"))
                check_maintenance_binding(connection, app.state.maintenance)
        except Exception:
            healthy = False
        try:
            if app.state.redis.ping() is not True:
                healthy = False
        except Exception:
            healthy = False
        # Do not expose database errors, credentials, or connection URLs.
        return JSONResponse({"status": "ready" if healthy else "not_ready"},
                            status_code=200 if healthy else 503)

    return app
