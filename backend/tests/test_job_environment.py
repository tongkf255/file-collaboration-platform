import importlib.util
import pytest
from sqlalchemy.orm import Session
from test_auth import auth_engine
from file_platform.models import JobEnvironment
from file_platform.models import AuthorizationScope
from sqlalchemy import select
from file_platform.jobs import JobSettings, check_environment
from file_platform.config import ConfigurationError


def test_binding_recomputed_from_actual_resources(monkeypatch):
    from file_platform import jobs
    assert hasattr(jobs,'environment_binding'), 'actual resource binding is missing'
    values=dict(JOBS_ENABLED='1',JOBS_ENVIRONMENT_ID='test',MYSQL_HOST='db',MYSQL_PORT='3306',MYSQL_DATABASE='test',
        JOBS_REDIS_HOST='queue',OBS_ENDPOINT='https://obs.example.test',OBS_BUCKET='bucket',JOBS_CLUSTER_ID='cluster-uuid',POD_NAMESPACE='test')
    for key,value in values.items():monkeypatch.setenv(key,value)
    monkeypatch.setenv('JOBS_ENVIRONMENT_BINDING',jobs.environment_binding())
    assert JobSettings.from_env()
    for key in ('MYSQL_HOST','MYSQL_PORT','MYSQL_DATABASE','JOBS_REDIS_HOST','OBS_ENDPOINT','OBS_BUCKET','JOBS_CLUSTER_ID','POD_NAMESPACE'):
        monkeypatch.setenv(key,values[key]+'changed')
        with pytest.raises(ConfigurationError):JobSettings.from_env()
        monkeypatch.setenv(key,values[key])


def test_pure_resource_binding_preserves_original_digest(monkeypatch):
    import hashlib
    import json
    from file_platform import jobs
    values = dict(JOBS_ENVIRONMENT_ID='test', MYSQL_HOST=' db ', MYSQL_PORT='3306',
        MYSQL_DATABASE='test', JOBS_REDIS_HOST='queue', OBS_ENDPOINT='https://obs.example.test',
        OBS_BUCKET='bucket', JOBS_CLUSTER_ID='cluster-uuid', POD_NAMESPACE='test')
    original = dict(values)
    expected = dict(values, source_prefix='m2/objects/', result_prefix='m3/jobs/', queue='test.images.v1')
    digest = hashlib.sha256(json.dumps(expected, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    for key, value in values.items(): monkeypatch.setenv(key, value)
    assert jobs.environment_binding() == jobs.resource_binding(values) == digest
    assert values == original
    for field in jobs.RESOURCE_FIELDS:
        altered = dict(values, **{field: values[field] + 'changed'})
        assert jobs.resource_binding(altered) != digest
        with pytest.raises(ConfigurationError): jobs.resource_binding(dict(values, **{field: ''}))


def test_environment_binding_requires_explicit_matching_deployment_and_recovery_off(auth_engine):
    assert importlib.util.find_spec('file_platform.job_admin') is not None, 'environment registration missing'
    from file_platform.job_admin import register_environment, set_recovery
    with Session(auth_engine) as db, db.begin():
        if not db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key=='platform')):
            db.add(AuthorizationScope(scope_type='PLATFORM',platform_key='platform'))
    cfg=JobSettings('environment-test','b'*64)
    register_environment(auth_engine,cfg)
    with Session(auth_engine) as db,pytest.raises(ConfigurationError):check_environment(db,cfg)
    set_recovery(auth_engine,cfg,False)
    with Session(auth_engine) as db:check_environment(db,cfg)
    with pytest.raises(ConfigurationError):register_environment(auth_engine,JobSettings(cfg.environment_id,'c'*64))
    set_recovery(auth_engine,cfg,True)
    with Session(auth_engine) as db,pytest.raises(ConfigurationError):check_environment(db,cfg)
    with Session(auth_engine) as db,db.begin():db.delete(db.get(JobEnvironment,cfg.environment_id))
