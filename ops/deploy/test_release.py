import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

@pytest.mark.parametrize('digest', [None, '', 'x'*64, 'a'*63])
def test_archive_identity_rejects_invalid_digest(digest):
    from ops.deploy.release import validate_manifest
    value = manifest()
    value['source'] = dict(kind='archive', archive_sha256=digest,
                           git_baseline=value['git_sha'])
    with pytest.raises(ValueError):
        validate_manifest(value)

def test_archive_identity_accepts_digest_and_matching_baseline():
    from ops.deploy.release import validate_manifest
    value = manifest()
    value['source'] = dict(kind='archive', archive_sha256='a'*64,
                           git_baseline=value['git_sha'])
    validate_manifest(value)
    value['source']['git_baseline'] = 'b'*40
    with pytest.raises(ValueError):
        validate_manifest(value)

PATH = Path(__file__).with_name('release.py')
spec = importlib.util.spec_from_file_location('release', PATH)
release = importlib.util.module_from_spec(spec)
if PATH.exists():
    spec.loader.exec_module(release)


def manifest(name='new'):
    image = 'registry.example/app@sha256:' + ('a' if name == 'new' else 'b') * 64
    return dict(release_id=name, git_sha='c' * 40,
                images=dict(frontend=image, api=image, worker=image),
                backend_code_version=name, api_contract_version='v1',
                produced_task_schema_version='v1', consumed_task_schema_versions=['v1'],
                migration_head='0006_image_jobs', db_schema_compatibility=['0006_image_jobs'],
                migration_kind='none', previous_compatible_release='old' if name == 'new' else None,
                rollback_allowed=True)


def pair(current, candidate):
    return dict(from_manifest_sha256=release.manifest_hash(current),
                to_manifest_sha256=release.manifest_hash(candidate),
                db_revision='0006_image_jobs', task_schema_versions=['v1'],
                scope='all_mixed_components', evidence_ref='test-fixture-only')


def check(candidate=None, current=None, **kwargs):
    candidate, current = candidate or manifest(), current or manifest('old')
    args = dict(candidate=candidate, current=current, db_revision='0006_image_jobs',
                retained_task_formats=['v1'], verified_pairs=[pair(current, candidate)])
    args.update(kwargs)
    return release.preflight(**args)


def test_accepts_explicit_verified_compatible_rollout():
    assert check() is None


@pytest.mark.parametrize('key,value', [
    ('git_sha', 'short'), ('release_id', ''), ('rollback_allowed', 'true'),
    ('db_schema_compatibility', ['0005', '0007']), ('migration_head', 'missing'),
    ('migration_kind', 'unknown'), ('consumed_task_schema_versions', []),
    ('produced_task_schema_version', 'v2'), ('api_contract_version', None),
    ('backend_code_version', None), ('previous_compatible_release', 2),
    ('images', {'frontend': 'latest', 'api': 'latest', 'worker': 'latest'}),
])
def test_rejects_invalid_manifest(key, value):
    candidate = manifest()
    candidate[key] = value
    with pytest.raises(ValueError):
        check(candidate)


def test_requires_every_manifest_field():
    for key in manifest():
        candidate = manifest()
        del candidate[key]
        with pytest.raises(ValueError):
            release.validate_manifest(candidate)


def test_requires_same_api_worker_image():
    candidate = manifest()
    candidate['images']['worker'] = manifest('old')['images']['worker']
    with pytest.raises(ValueError, match='same'):
        check(candidate)


@pytest.mark.parametrize('value', [None, [], 'text', 1])
def test_rejects_non_object_manifest(value):
    with pytest.raises(ValueError):
        release.validate_manifest(value)


def test_rejects_destructive_candidate():
    with pytest.raises(ValueError, match='destructive'):
        check(dict(manifest(), migration_kind='destructive'))


@pytest.mark.parametrize('changes', [
    {'verified_pairs': []}, {'db_revision': '00060_image_jobs'},
    {'retained_task_formats': ['v0']}, {'retained_task_formats': 'v1'},
    {'verified_pairs': [None]},
])
def test_rejects_missing_evidence_or_incompatible_state(changes):
    with pytest.raises(ValueError):
        check(**changes)


def test_old_worker_must_consume_new_format():
    candidate = manifest()
    candidate.update(produced_task_schema_version='v2', consumed_task_schema_versions=['v1', 'v2'])
    with pytest.raises(ValueError, match='task'):
        check(candidate)


def test_evidence_bound_to_manifest_and_schema():
    old, new = manifest('old'), manifest()
    evidence = pair(old, new)
    for key, value in [('to_manifest_sha256', 'f'*64), ('db_revision', 'wrong'),
                       ('scope', 'api-only'), ('evidence_ref', ''), ('task_schema_versions', [])]:
        bad = dict(evidence, **{key: value})
        with pytest.raises(ValueError):
            check(verified_pairs=[bad])


def test_safe_rollback_and_rejections():
    old, new = manifest('old'), manifest()
    assert check(old, new, rollback=True) is None
    for key, value in [('rollback_allowed', False), ('migration_kind', 'destructive'),
                       ('previous_compatible_release', 'other')]:
        unsafe = dict(new, **{key: value})
        with pytest.raises(ValueError, match='rollback'):
            check(old, unsafe, rollback=True)


def test_rejects_current_schema_incompatible_and_id_reuse():
    current = manifest('old')
    current.update(migration_head='different', db_schema_compatibility=['different'])
    with pytest.raises(ValueError):
        check(current=current)
    with pytest.raises(ValueError):
        check(current=dict(manifest(), git_sha='d'*40))


def test_cli_success_and_malformed_input(tmp_path):
    old, new = manifest('old'), manifest()
    paths = {}
    for name, data in [('candidate', new), ('current', old), ('retained-task-formats', ['v1']),
                       ('verified-pairs', [pair(old, new)])]:
        paths[name] = tmp_path / (name + '.json')
        paths[name].write_text(json.dumps(data), encoding='utf-8')
    cmd = [sys.executable, str(PATH), '--db-revision', '0006_image_jobs']
    for name, path in paths.items():
        cmd += ['--' + name, str(path)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode == 0 and 'OFFLINE_PREFLIGHT_OK' in result.stdout
    paths['candidate'].write_text('{bad', encoding='utf-8')
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode == 2 and 'PREFLIGHT_REJECTED' in result.stderr
    assert 'Traceback' not in result.stderr
    paths['candidate'].write_text('{"release_id":"a","release_id":"b"}', encoding='utf-8')
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode == 2 and 'duplicate JSON key' in result.stderr
