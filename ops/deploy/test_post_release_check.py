import pytest
from ops.deploy.post_release_check import opened_snapshots
from ops.deploy.test_entry_gate import web,apply_lists
from ops.deploy.entry_gate import gate_patch
from ops.deploy.post_release_check import check_registered_revision


@pytest.mark.parametrize('revision', ['0007_maintenance', '0008_file_actions'])
def test_revision_matches_registered_release(revision):
 check_registered_revision(dict(migration_head=revision,db_schema_compatibility=[revision]),revision)


def test_known_but_unregistered_schema_is_not_healthy():
 with pytest.raises(ValueError):
  check_registered_revision(dict(migration_head='0007_maintenance',db_schema_compatibility=['0007_maintenance']), '0008_file_actions')

def test_final_expected_template_removes_only_reviewed_gate():
 original=web();closed=apply_lists(original,gate_patch(original,'original','7',close=True))
 snapshots={'web':closed,'api':{'expected':'same'}}
 result=opened_snapshots(snapshots)
 assert result['web']==original and result['api']==snapshots['api']
 assert snapshots['web']==closed

def test_unknown_gate_refused():
 with pytest.raises(ValueError):opened_snapshots({'web':web()})
