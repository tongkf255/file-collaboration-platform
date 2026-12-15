"""Offline compatibility preflight only; never deploys or authorizes a release."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys


def require(condition, message):
    if not condition:
        raise ValueError(message)


def token(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[A-Za-z0-9_.-]+', value))


def string_set(value, label, allow_empty=False):
    require(isinstance(value, list), label + ' must be an explicit list')
    require(all(token(item) for item in value), label + ' contains invalid values')
    require(len(set(value)) == len(value), label + ' contains duplicates')
    require(allow_empty or bool(value), label + ' must not be empty')
    return set(value)


def manifest_hash(manifest):
    """Hash the complete JSON object, independent of whitespace or key order."""
    encoded = json.dumps(manifest, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=True, allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def validate_manifest(manifest):
    require(isinstance(manifest, dict), 'manifest must be an object')
    for field in ('release_id', 'backend_code_version', 'api_contract_version',
                  'produced_task_schema_version', 'migration_head'):
        require(token(manifest.get(field)), field + ' is required and must be a token')
    require(isinstance(manifest.get('git_sha'), str) and
            re.fullmatch(r'[0-9a-f]{40}', manifest['git_sha']), 'git_sha must be a full Git SHA')
    images = manifest.get('images')
    if 'source' in manifest:
        source = manifest['source']
        require(isinstance(source, dict) and
                set(source) == {'kind', 'archive_sha256', 'git_baseline'},
                'archive source requires exact identity fields')
        require(source['kind'] == 'archive', 'unsupported source identity kind')
        require(isinstance(source['archive_sha256'], str) and
                re.fullmatch(r'[0-9a-f]{64}', source['archive_sha256']),
                'archive source requires SHA256')
        require(source['git_baseline'] == manifest['git_sha'],
                'archive git_sha must identify its declared baseline')
    require(isinstance(images, dict) and set(images) == {'frontend', 'api', 'worker'},
            'images must contain frontend, api and worker')
    for image in images.values():
        require(isinstance(image, str) and re.fullmatch(
            r'[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}', image),
            'images must be digest-pinned OCI references')
    require(images['api'] == images['worker'], 'API and Worker must use the same image')
    schemas = string_set(manifest.get('db_schema_compatibility'), 'db_schema_compatibility')
    require(manifest['migration_head'] in schemas, 'migration_head must be explicitly compatible')
    consumed = string_set(manifest.get('consumed_task_schema_versions'), 'consumed_task_schema_versions')
    require(manifest['produced_task_schema_version'] in consumed,
            'Worker must consume its own produced task format')
    require(manifest.get('migration_kind') in ('none', 'additive', 'destructive'),
            'migration_kind must be none, additive or destructive')
    require(type(manifest.get('rollback_allowed')) is bool, 'rollback_allowed must be boolean')
    require('previous_compatible_release' in manifest, 'previous_compatible_release is required')
    previous = manifest['previous_compatible_release']
    require(previous is None or token(previous), 'previous_compatible_release must be token or null')
    require(previous != manifest['release_id'], 'previous_compatible_release cannot refer to itself')


def preflight(candidate, current, db_revision, retained_task_formats, verified_pairs, rollback=False):
    validate_manifest(candidate)
    validate_manifest(current)
    require(token(db_revision), 'db_revision must be an explicit revision')
    retained = string_set(retained_task_formats, 'retained_task_formats', allow_empty=True)
    require(type(rollback) is bool, 'rollback must be boolean')
    for manifest in (current, candidate):
        require(db_revision in manifest['db_schema_compatibility'],
                'current database revision is not explicitly compatible; maintenance required')
    require(candidate['migration_kind'] != 'destructive',
            'destructive migration requires a separate maintenance/recovery procedure')
    if rollback:
        require(current['rollback_allowed'] and current['migration_kind'] != 'destructive',
                'rollback is disabled or unsafe after a destructive migration')
        require(current['previous_compatible_release'] == candidate['release_id'],
                'rollback target is not the registered previous compatible release')
    required_tasks = retained | {current['produced_task_schema_version'],
                                 candidate['produced_task_schema_version']}
    for manifest in (current, candidate):
        require(required_tasks <= set(manifest['consumed_task_schema_versions']),
                'mixed rollout Worker cannot consume all retained/produced task formats')
    source_hash, target_hash = manifest_hash(current), manifest_hash(candidate)
    require(current['release_id'] != candidate['release_id'] or source_hash == target_hash,
            'release_id reused for different manifest content')
    require(isinstance(verified_pairs, list), 'verified_pairs must be a list')
    matched = False
    for pair in verified_pairs:
        require(isinstance(pair, dict), 'verified pair must be an object')
        for key in ('from_manifest_sha256', 'to_manifest_sha256'):
            require(isinstance(pair.get(key), str) and re.fullmatch(r'[0-9a-f]{64}', pair[key]),
                    key + ' must be a SHA256')
        require(token(pair.get('db_revision')), 'verified pair db_revision is required')
        require(pair.get('scope') == 'all_mixed_components',
                'verified pair must cover all mixed frontend/API/Worker combinations')
        require(isinstance(pair.get('evidence_ref'), str) and bool(pair['evidence_ref'].strip()),
                'verified pair evidence_ref is required')
        formats = string_set(pair.get('task_schema_versions'), 'verified task_schema_versions')
        if (pair['from_manifest_sha256'] == source_hash and
                pair['to_manifest_sha256'] == target_hash and pair['db_revision'] == db_revision and
                required_tasks <= formats):
            matched = True
    require(matched, 'no explicit verified compatibility pair for this transition and database/task state')


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate JSON key')
        result[key] = value
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('candidate', 'current', 'retained-task-formats', 'verified-pairs'):
        parser.add_argument('--' + option, required=True, type=Path)
    parser.add_argument('--db-revision', required=True)
    parser.add_argument('--rollback', action='store_true')
    args = parser.parse_args(argv)
    try:
        inputs = {name: json.loads(getattr(args, name).read_text(encoding='utf-8-sig'),
                                  object_pairs_hook=unique_object)
                  for name in ('candidate', 'current', 'retained_task_formats', 'verified_pairs')}
        preflight(**inputs, db_revision=args.db_revision, rollback=args.rollback)
    except (ValueError, OSError, UnicodeError, RecursionError) as exc:
        # Do not echo arbitrary file content or filesystem details from parse errors.
        message = str(exc) if type(exc) is ValueError else type(exc).__name__
        print('PREFLIGHT_REJECTED: ' + message, file=sys.stderr)
        return 2
    print('OFFLINE_PREFLIGHT_OK: declared compatibility only; no deployment or authorization')
    return 0


if __name__ == '__main__':
    sys.exit(main())
