import copy
import pytest
from ops.deploy.test_initial_activation_cli import config as initial
from ops.deploy.test_release import manifest
from ops.deploy.config_set import validate_set

@pytest.fixture
def configs(initial,tmp_path):
 a=initial;candidate=a['migration_job']['image'];m=manifest()
 m.update(images=dict(api=candidate,worker=candidate,frontend=candidate),migration_head='0007_maintenance',db_schema_compatibility=['0007_maintenance'],produced_task_schema_version='1',consumed_task_schema_versions=['1'])
 r=dict(activation=copy.deepcopy(a),server_uuid='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',bootstrap_password_file=str(tmp_path/'bootstrap'),maintenance_password_file=str(tmp_path/'maintenance'),runtime_directory=str(tmp_path/'runtime'),runtime_backup_directory=str(tmp_path/'runtime-backup'),request_id='runtime')
 o={k:a[k] for k in ('resources','binding','operation_id','context','cluster_uid','namespace_uid','backup_bucket')}
 o.update(epoch=1,server_uuid=r['server_uuid'],mysql={k:a['mysql'][k] for k in ('host','port','database')},password_file=r['maintenance_password_file'],directory=str(tmp_path/'opening'),backup_directory=str(tmp_path/'opening-backup'),manifest=m,snapshots={k:{} for k in ('api','web','worker','dispatcher')},schedules={})
 s=dict(resource_config=a['resources'],binding=a['binding'],mysql={**o['mysql'],'user':'filemaintenance','password_file':o['password_file']},release=candidate,backup_bucket=a['backup_bucket'],directory=o['backup_directory'],obs_read_credentials=str(tmp_path/'reader.json'))
 return copy.deepcopy(dict(initial=a,release=r,opening=o,schedule=s))

def test_consistent_four_configs(configs):
 assert validate_set(configs)['live_target_verified'] is False

@pytest.mark.parametrize('section,field,value',[
 ('opening','server_uuid','bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'),
 ('opening','epoch',2),('opening','operation_id','other'),
 ('opening','context','other'),('opening','namespace_uid','other'),
 ('schedule','release','other'),('schedule','directory','/other'),
 ('release','maintenance_password_file','/other')])
def test_individually_valid_but_cross_config_drift(configs,section,field,value):
 configs[section][field]=value
 with pytest.raises(ValueError):validate_set(configs)

def test_initial_and_nested_release_differ(configs):
 configs['release']['activation']['operation_id']='other'
 with pytest.raises(ValueError):validate_set(configs)

def test_nested_stage_directories_rejected(configs):
 configs['opening']['directory']=configs['release']['runtime_directory']+'/child'
 with pytest.raises(ValueError):validate_set(configs)

@pytest.mark.parametrize('matching',[True,False])
def test_cli_checks_exact_schedule_file_hash(configs,monkeypatch,matching,capsys):
 import json,hashlib,sys
 from ops.deploy import config_set as gate
 schedule=json.dumps(configs['schedule']).encode()
 configs['opening']['schedules']={'files':{gate.SCHEDULE_PATH:hashlib.sha256(schedule).hexdigest() if matching else '0'*64}}
 raw={n:json.dumps(v).encode() for n,v in configs.items()}
 monkeypatch.setattr(gate,'private_file',lambda path,**kw:raw[path.stem])
 monkeypatch.setattr(sys,'argv',['config_set','--directory','/private'])
 assert gate.main()==(0 if matching else 1)
 output=json.loads(capsys.readouterr().out)
 assert output['status']==('CONFIG_SET_CONSISTENT' if matching else 'CONFIG_SET_REJECTED')
