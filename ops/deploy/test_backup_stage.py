from unittest.mock import Mock,patch
import pytest
from ops.deploy import backup_stage as stage
from ops.deploy.test_release_component import inputs,host_lock
from ops.deploy.test_workload_step import frozen


def test_isolated_directory_cannot_escape_with_parent_segments():
    from pathlib import Path
    ns='auth-check-aabbccdd';root=Path('/root')/ns
    stage.check_isolated_directory(ns,root/'backup-artifacts')
    with pytest.raises(ValueError):stage.check_isolated_directory(ns,root/'..'/'other-run'/'backup-artifacts')


@pytest.mark.parametrize('failure',[None,'target','database','binding','program'])
def test_bound_backup_refuses_mismatched_sources_before_child(frozen,inputs,failure):
    resources=inputs['resource_config'];resources=dict(resources,MYSQL_HOST='mysql',MYSQL_DATABASE='file_platform',POD_NAMESPACE='file-platform')
    from file_platform.jobs import resource_binding
    # Use original SQLite ownership fixture binding via mocked state for wrapper checks.
    args=dict(request_id='backup',directory=inputs['directory'],release='image',resource_config=resources,
        context='trusted',cluster_uid='cluster',namespace_uid='namespace',bucket='backup-bucket')
    owned=(frozen[0],resources['JOBS_ENVIRONMENT_ID'],resource_binding(resources),'op','owner',1)
    if failure=='binding':owned=(owned[0],owned[1],'wrong',*owned[3:])
    with patch.object(stage,'private_directory'),patch.object(stage,'private_file',side_effect=ValueError if failure=='program' else None),patch.object(stage,'verify_target',side_effect=ValueError if failure=='target' else None),patch.object(stage,'database_state',return_value={'db_revision':'0007_maintenance'}),patch.object(stage,'database_identity',return_value=('other' if failure=='database' else 'file_platform','aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')),patch.object(stage,'run_backup_step',return_value={'status':'SUCCEEDED'}) as child:
        if failure:
            with pytest.raises(ValueError):stage.run_bound_backup(*owned,**args)
            child.assert_not_called()
        else:
            assert stage.run_bound_backup(*owned,**args)['status']=='SUCCEEDED'
            assert child.call_args.kwargs['target']['context']=='trusted'
            child.call_args.kwargs['check_target']()


@pytest.mark.parametrize('change',['namespace_uid','server_uuid'])
def test_wrapper_rechecks_source_after_child(change,frozen,inputs):
    from file_platform.jobs import resource_binding
    resources=dict(inputs['resource_config'],MYSQL_HOST='mysql',MYSQL_DATABASE='file_platform',POD_NAMESPACE='file-platform')
    owned=(frozen[0],resources['JOBS_ENVIRONMENT_ID'],resource_binding(resources),'op','owner',1)
    identity=('file_platform','aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')
    def child(*args,**kwargs):
        if change=='namespace_uid':stage.verify_target.side_effect=ValueError('namespace replaced')
        else:stage.database_identity.return_value=(identity[0],'ffffffff-bbbb-cccc-dddd-eeeeeeeeeeee')
        kwargs['check_target']()
        raise AssertionError('Changed target accepted')
    with patch.object(stage,'private_directory'),patch.object(stage,'private_file'),patch.object(stage,'verify_target'),patch.object(stage,'database_state',return_value={'db_revision':'0007_maintenance'}),patch.object(stage,'database_identity',return_value=identity),patch.object(stage,'run_backup_step',side_effect=child):
        with pytest.raises(ValueError):stage.run_bound_backup(*owned,request_id='backup',directory=inputs['directory'],release='image',resource_config=resources,context='trusted',cluster_uid='cluster',namespace_uid='namespace',bucket='backup-bucket')

