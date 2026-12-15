import base64
import copy
import json
import tempfile
import unittest
from unittest.mock import patch

import provision_redis as target


def state():
    return {'metadata': {'name': 'redis', 'namespace': 'auth-check-redis', 'uid': 'uid-1',
                         'resourceVersion': '8'}, 'spec': {'template': {'spec': {
        'containers': [{'name': 'redis', 'command': ['sh', '-ec'], 'args': [
            'mkdir -p /tmp/redis-runtime\nprintf "requirepass x\\n" > /tmp/redis-runtime/redis.conf\n'
            'exec docker-entrypoint.sh redis-server /tmp/redis-runtime/redis.conf'],
            'volumeMounts': [{'name': 'redis-auth', 'mountPath': '/run/redis-auth', 'readOnly': True}]}],
        'volumes': [{'name': 'redis-auth', 'secret': {'secretName': 'redis-auth'}}]}}}}


class ProvisionTests(unittest.TestCase):
    def test_ondelete_replaces_only_old_revision(self):
        original = state()
        original['spec']['updateStrategy'] = {'type': 'OnDelete'}
        original['metadata']['generation'] = 2
        original['status'] = {'observedGeneration': 2, 'updateRevision': 'new'}
        pod = {'metadata': {'name': 'redis-0', 'labels': {'controller-revision-hash': 'old'},
                            'ownerReferences': [{'uid': 'uid-1', 'controller': True}]},
               'status': {'conditions': [{'type': 'Ready', 'status': 'True'}]}}
        calls = []
        def kube(*args):
            calls.append(args)
            if args[:2] == ('get', 'statefulset'):
                return json.dumps(original).encode()
            if args[:2] == ('get', 'pods'):
                return json.dumps({'items': [pod]}).encode()
            if args[0] == 'delete':
                pod['metadata']['labels']['controller-revision-hash'] = 'new'
                return b''
            raise AssertionError(args)
        with patch.object(target.time, 'sleep'):
            target.finish_rollout(kube, 'redis', original)
            target.finish_rollout(kube, 'redis', original)
        self.assertEqual(sum(c[0] == 'delete' for c in calls), 1)

    def test_patch_is_idempotent_and_preserves_existing_settings(self):
        original = state()
        updated = target.desired_template(original)
        original['spec']['template'] = updated
        self.assertEqual(target.desired_template(original), updated)
        spec = updated['spec']
        self.assertEqual(len(spec['volumes']), 2)
        script = spec['containers'][0]['args'][0]
        self.assertIn('requirepass x', script)
        self.assertIn('~auth:login:*', script)
        self.assertIn('-@all +ping +eval +get +ttl +incr +expire +client|setinfo', script)
        self.assertIn('user default on #', script)
        self.assertIn('aclfile /tmp/redis-runtime/users.acl', script)

    def test_unknown_startup_fails_closed(self):
        original = state()
        original['spec']['template']['spec']['containers'][0]['args'] = ['redis-server']
        with self.assertRaises(ValueError):
            target.desired_template(original)

    def test_inline_command_and_absolute_entrypoint(self):
        original = state()
        container = original['spec']['template']['spec']['containers'][0]
        script = container.pop('args')[0].replace('exec docker-entrypoint.sh', 'exec /usr/local/bin/docker-entrypoint.sh')
        container['command'].append(script)
        desired = target.desired_template(original)
        modified = desired['spec']['containers'][0]
        self.assertNotIn('args', modified)
        self.assertIn(target.ACL_STARTUP, modified['command'][2])
        self.assertTrue(modified['command'][2].endswith('exec /usr/local/bin/docker-entrypoint.sh redis-server /tmp/redis-runtime/redis.conf'))
        original['spec']['template'] = desired
        self.assertEqual(target.desired_template(original), desired)

    def test_replay_reuses_secret_and_does_not_patch_twice(self):
        original = state()
        calls = []
        secret = None
        def run(args, data=None):
            nonlocal secret
            calls.append(args)
            action = args[3]
            if action == 'get':
                if args[4] == 'statefulset':
                    return json.dumps(original).encode()
                return json.dumps(secret).encode() if secret else b''
            if action == 'create':
                obj = json.loads(data)
                secret = {'data': {'password': base64.b64encode(obj['stringData']['password'].encode()).decode()}}
            if action == 'patch':
                operations = json.loads(data)
                self.assertEqual(operations[0], {'op': 'test', 'path': '/metadata/resourceVersion', 'value': '8'})
                original['spec']['template'] = operations[1]['value']
            return b''
        with tempfile.TemporaryDirectory() as folder, patch.object(target, 'run', side_effect=run), \
                patch.object(target, 'save_original') as backup:
            target.provision('auth-check-redis', backup_dir=folder)
            first_secret = copy.deepcopy(secret)
            target.provision('auth-check-redis', backup_dir=folder)
        self.assertEqual(first_secret, secret)
        self.assertEqual(sum(c[3] == 'create' for c in calls), 1)
        self.assertEqual(sum(c[3] == 'patch' for c in calls), 1)
        self.assertEqual(backup.call_count, 2)

    def test_managed_state_without_secret_refuses_rotation(self):
        original = state()
        original['spec']['template'] = target.desired_template(original)
        with patch.object(target, 'run', side_effect=[json.dumps(original).encode(), b'']), \
                patch.object(target, 'save_original'):
            with self.assertRaises(RuntimeError):
                target.provision('auth-check-redis')

    def test_retry_after_secret_created_reuses_password(self):
        original = state()
        secret = {'data': {'password': base64.b64encode(b'a' * 64).decode()}}
        calls = []
        def run(args, data=None):
            calls.append(args)
            if args[3:5] == ['get', 'statefulset']:
                return json.dumps(original).encode()
            if args[3:5] == ['get', 'secret']:
                return json.dumps(secret).encode()
            return b''
        with patch.object(target, 'run', side_effect=run), patch.object(target, 'save_original'):
            target.provision('auth-check-redis')
        self.assertFalse(any(c[3] == 'create' for c in calls))
        self.assertTrue(any(c[3] == 'patch' for c in calls))

    def test_drifted_acl_fails_closed(self):
        original = state()
        original['spec']['template'] = target.desired_template(original)
        container = original['spec']['template']['spec']['containers'][0]
        container['args'][0] = container['args'][0].replace('~auth:login:*', '~*')
        with self.assertRaises(ValueError):
            target.desired_template(original)

    def test_invalid_secret_fails_before_any_mutation(self):
        secret = {'data': {'password': base64.b64encode(b'bad').decode()}}
        with patch.object(target, 'run', side_effect=[json.dumps(state()).encode(), json.dumps(secret).encode()]) as run, \
                patch.object(target, 'save_original') as backup:
            with self.assertRaises(RuntimeError):
                target.provision('auth-check-redis')
        self.assertEqual(run.call_count, 2)
        backup.assert_not_called()

    def test_other_namespace_rejected_before_commands(self):
        with patch.object(target, 'run') as run:
            with self.assertRaises(ValueError):
                target.provision('kube-system')
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
