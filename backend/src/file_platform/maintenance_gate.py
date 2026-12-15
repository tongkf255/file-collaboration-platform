"""ASGI admission holds execution through streaming; uncertain work stays registered."""
from contextvars import ContextVar
from contextlib import contextmanager
import logging
import os
import re
import socket
import uuid

from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from . import maintenance

current_execution = ContextVar('maintenance_execution', default=None)
logger = logging.getLogger(__name__)


def configuration():
    enabled = os.environ.get('MAINTENANCE_ENABLED', '0')
    if enabled == '0':
        return None
    from .config import ConfigurationError, required
    if enabled != '1':
        raise ConfigurationError('Invalid MAINTENANCE_ENABLED')
    environment_id, binding = required('JOBS_ENVIRONMENT_ID'), required('JOBS_ENVIRONMENT_BINDING')
    if not re.fullmatch(r'[a-z0-9-]{1,64}', environment_id) or not re.fullmatch(r'[a-f0-9]{64}', binding):
        raise ConfigurationError('Invalid maintenance environment binding')
    return environment_id, binding


def install_guard(engine, environment_id, binding):
    """Call once at configured engine creation, before any business transaction."""
    engine._fp_maintenance = (environment_id, binding)
    @event.listens_for(engine, 'begin')
    def before_transaction(connection):
        options = connection.get_execution_options()
        if options.get('fp_maintenance_control') or options.get('fp_readiness_probe'):
            return
        maintenance.guard(connection, environment_id, binding, current_execution.get())
    return before_transaction


def check_maintenance_binding(conn, settings):
    """Read only binding probe, including when jobs are disabled or state is FROZEN."""
    from .config import ConfigurationError
    if settings is None:
        return
    row = conn.execute(select(maintenance.environment_controls).where(
        maintenance.environment_controls.c.environment_id == settings[0]
    )).mappings().one_or_none()
    if row is None or row['binding'] != settings[1]:
        raise ConfigurationError('Maintenance environment is unbound')


def check_startup_environment(engine, config):
    """Read only binding validation; restarting during maintenance must stay possible."""
    from .config import ConfigurationError
    from .models import JobEnvironment
    settings = getattr(engine, '_fp_maintenance', None)
    if config is None and settings is None:
        return
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        check_maintenance_binding(conn, settings)
        if config is None:
            return
        if settings is not None:
            if settings != (config.environment_id, config.binding):
                raise ConfigurationError('Maintenance and job bindings differ')
        row = conn.execute(select(JobEnvironment.__table__).where(
            JobEnvironment.id == config.environment_id
        )).mappings().one_or_none()
        if row is None or row['binding'] != config.binding or row['recovery_mode']:
            raise ConfigurationError('Job environment is unbound or in recovery mode')


@contextmanager
def background_execution(engine, kind, ttl=300):
    settings = getattr(engine, '_fp_maintenance', None)
    if settings is None:
        yield
        return
    owner = socket.gethostname()[:64]
    execution = maintenance.admit(engine, *settings, kind, owner, ttl=ttl)
    token = current_execution.set(execution)
    try:
        yield
    except BaseException:
        # An expired lease or a process exit does not prove external I/O stopped.
        raise
    else:
        maintenance.finish(engine, *settings, execution, owner=owner)
    finally:
        current_execution.reset(token)


class MaintenanceMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        settings = getattr(scope['app'].state, 'maintenance', None)
        if settings is None or scope['path'] in ('/livez', '/readyz'):
            return await self.app(scope, receive, send)
        engine = scope['app'].state.database
        environment_id, binding = settings
        request_id = str(uuid.uuid4())
        owner = socket.gethostname()[:64]
        execution = None
        token = None
        started, completed, status = False, False, 500
        returned = False

        async def observe(message):
            nonlocal started, completed, status
            if message['type'] == 'http.response.start':
                started, status = True, message['status']
            await send(message)
            if message['type'] == 'http.response.body' and not message.get('more_body', False):
                completed = True

        try:
            execution = await run_in_threadpool(maintenance.admit, engine, environment_id,
                binding, 'http', owner, ttl=300)
            token = current_execution.set(execution)
            await self.app(scope, receive, observe)
            returned = True
        except (maintenance.MaintenanceError, SQLAlchemyError):
            if started:
                raise
            response = JSONResponse({'code': 'maintenance', 'message': '维护中，请稍后重试。',
                'request_id': request_id, 'details': []}, status_code=503,
                headers={'Retry-After': '30', 'Cache-Control': 'no-store', 'X-Request-ID': request_id})
            await response(scope, receive, send)
        finally:
            if token is not None:
                current_execution.reset(token)
            if execution is not None and returned and completed and status < 500:
                try:
                    await run_in_threadpool(maintenance.finish, engine, environment_id,
                        binding, execution, owner=owner)
                except (maintenance.MaintenanceError, SQLAlchemyError):
                    # Do not erase the durable entry on an uncertain finish.
                    logger.warning('maintenance_execution_requires_reconciliation')
