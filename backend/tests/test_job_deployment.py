import importlib.util
import runpy
from pathlib import Path


def test_job_deployment_separates_broker_and_storage_identities():
    path = Path(__file__).resolve().parents[1]/'deploy/render_jobs.py'
    assert path.exists(), 'M3 deployment renderer missing'
    render = runpy.run_path(str(path))['render_jobs']
    resources = render('localhost/file-platform-api:auth-123456789abc','test-env','a'*64)
    deployments = {r['metadata']['name']:r for r in resources if r['kind']=='Deployment'}
    assert set(deployments)=={'file-platform-worker','file-platform-dispatcher','redis-jobs'}
    def secrets(name):
        return {v['secret']['secretName'] for v in deployments[name]['spec']['template']['spec']['volumes'] if 'secret' in v}
    assert secrets('file-platform-worker') == {'mysql-worker-auth','redis-jobs-auth','obs-worker-auth'}
    assert secrets('file-platform-dispatcher') == {'mysql-dispatcher-auth','redis-jobs-auth'}
    assert secrets('redis-jobs') == {'redis-jobs-auth'}
    for name in ('file-platform-worker','file-platform-dispatcher'):
        pod = deployments[name]['spec']['template']['spec']
        assert pod['automountServiceAccountToken'] is False
        assert pod['terminationGracePeriodSeconds'] >= 180
        assert pod['containers'][0]['securityContext']['readOnlyRootFilesystem']
        assert {'name': 'MAINTENANCE_ENABLED', 'value': '1'} in pod['containers'][0]['env']
    worker = deployments['file-platform-worker']['spec']['template']['spec']
    assert worker['containers'][0]['resources']['limits']['memory']=='1Gi'
    assert any(v.get('emptyDir',{}).get('sizeLimit')=='256Mi' for v in worker['volumes'])
    policies=[r for r in resources if r['kind']=='NetworkPolicy']
    broker=next(p for p in policies if p['metadata']['name']=='file-platform-job-broker')
    assert broker['spec']['egress']==[]
