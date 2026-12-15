"""Pin one observed migration Job, Pod, container and immutable source object."""
from copy import deepcopy


def _contains(actual,expected):
    if isinstance(expected,dict):
        return isinstance(actual,dict) and all(k in actual and _contains(actual[k],v) for k,v in expected.items())
    if isinstance(expected,list):
        return isinstance(actual,list) and len(actual)==len(expected) and all(_contains(a,b) for a,b in zip(actual,expected))
    return type(actual) is type(expected) and actual==expected


class MigrationJobIdentity:
    def __init__(self,rendered,job,pod,config_map):
        self.expected=deepcopy(rendered)
        self.job_uid=job['metadata']['uid']
        self.pod_uid=pod['metadata']['uid']
        self.config_uid=config_map['metadata']['uid']
        self.node=pod['spec']['nodeName']
        self.container_id=self._container_id(pod)
        if not all((self.job_uid,self.pod_uid,self.config_uid,self.node,self.container_id)):
            raise ValueError('Observed migration runtime identity required')
        self.validate([job],[pod],config_map)

    @staticmethod
    def _container_id(pod):
        statuses=pod.get('status',{}).get('containerStatuses',[])
        if (len(statuses)!=1 or statuses[0].get('name')!='migration'
                or statuses[0].get('restartCount')!=0 or 'running' not in statuses[0].get('state',{})):
            raise ValueError('Migration container not uniquely running')
        value=statuses[0].get('containerID','')
        if not value.startswith('containerd://') or not value.removeprefix('containerd://'):
            raise ValueError('Unexpected migration runtime')
        return value.removeprefix('containerd://')

    def validate(self,jobs,pods,config_map):
        expected=self.expected['job'];meta=expected['metadata']
        jobs=[j for j in jobs if j['metadata']['name']==meta['name']]
        if len(jobs)!=1:raise ValueError('Migration Job missing')
        job=jobs[0]
        if (job['metadata']['uid']!=self.job_uid or job['metadata'].get('deletionTimestamp')
                or job['metadata'].get('namespace')!=meta['namespace']
                or not _contains(job['spec'],expected['spec']) or job['spec'].get('suspend',False)
                or job.get('status',{}).get('failed',0) or job.get('status',{}).get('succeeded',0)):
            raise ValueError('Migration Job changed or stopped')
        owned=[p for p in pods if any(o.get('uid')==self.job_uid for o in p['metadata'].get('ownerReferences',[]))]
        if len(owned)!=1:raise ValueError('Migration Job has missing or duplicate Pods')
        pod=owned[0];spec=pod['spec']
        owners=pod['metadata'].get('ownerReferences',[])
        if (pod['metadata']['uid']!=self.pod_uid or pod['metadata'].get('deletionTimestamp')
                or pod['metadata'].get('namespace')!=meta['namespace'] or len(owners)!=1
                or owners[0].get('kind')!='Job' or owners[0].get('name')!=meta['name']
                or owners[0].get('controller') is not True
                or not _contains(pod['metadata'].get('labels',{}),expected['spec']['template']['metadata']['labels'])
                or spec.get('nodeName')!=self.node or pod.get('status',{}).get('phase')!='Running'
                or not _contains(spec,expected['spec']['template']['spec'])
                or any(spec.get(k) for k in ('hostPID','hostIPC','hostNetwork','initContainers','ephemeralContainers'))
                or self._container_id(pod)!=self.container_id):
            raise ValueError('Migration Pod changed or restarted')
        container=spec['containers'][0]
        if (any(container.get(k) for k in ('args','envFrom','lifecycle'))
                or container.get('tty',False) is not False
                or container.get('securityContext',{}).get('privileged',False)):
            raise ValueError('Unexpected migration container behavior')
        cm=self.expected['config_map']
        if (config_map['metadata']['uid']!=self.config_uid
                or config_map['metadata'].get('name')!=cm['metadata']['name']
                or config_map['metadata'].get('namespace')!=cm['metadata']['namespace']
                or config_map['metadata'].get('deletionTimestamp') or config_map.get('immutable') is not True
                or config_map.get('data')!=cm['data'] or config_map.get('binaryData')):
            raise ValueError('Migration source changed')
        return self.job_uid,self.pod_uid,self.container_id
