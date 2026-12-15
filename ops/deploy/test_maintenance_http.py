import json
import pytest
from ops.deploy import maintenance_http as probe


def headers():return {'content-type':'application/json','cache-control':'no-store','retry-after':'30','x-request-id':'a1'}


@pytest.mark.parametrize('path,code,body',[('/livez',200,{'status':'alive'}),('/readyz',200,{'status':'ready'}),('/api/v1/auth/me',503,{'code':'maintenance','request_id':'a1'})])
def test_expected_contract(path,code,body):
    probe.validate_response(path,code,headers(),json.dumps(body).encode())


@pytest.mark.parametrize('failure',['status','body','cache','request_id','retry','large','html'])
def test_misleading_maintenance_response_rejected(failure):
    h=headers();body={'code':'maintenance','request_id':'a1'};status=503
    if failure=='status':status=200
    if failure=='body':body['code']='service_unavailable'
    if failure=='cache':h['cache-control']='public'
    if failure=='request_id':body.pop('request_id')
    if failure=='retry':h.pop('retry-after')
    if failure=='html':h['content-type']='text/html'
    data=b'x'*4097 if failure=='large' else json.dumps(body).encode()
    with pytest.raises(ValueError):probe.validate_response('/api/v1/auth/me',status,h,data)


@pytest.mark.parametrize('namespace',['kube-system','file-platform.attacker','auth-check-xyz','http://localhost'])
def test_target_is_fixed_internal_service(namespace):
    with pytest.raises(ValueError):probe.service_url(namespace)


def test_service_address():
    assert probe.service_url('auth-check-aabbccdd')=='http://file-platform-api.auth-check-aabbccdd.svc.cluster.local:8000'


@pytest.mark.parametrize('timeout',[0,-1,11,float('inf'),float('nan'),True,'5'])
def test_invalid_timeout_refused_before_network(timeout):
    with pytest.raises(ValueError):probe.probe_frozen_http('file-platform',timeout=timeout)


@pytest.mark.parametrize('redirect',[False,True])
def test_real_http_get_post_and_redirect_refusal(monkeypatch,redirect):
    import threading
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    seen=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            assert self.rfile.read(int(self.headers['Content-Length']))==b'{}'
            self.do_GET()
        def do_GET(self):
            seen.append((self.command,self.path))
            if redirect:
                self.send_response(302);self.send_header('Location','/unexpected');self.end_headers();return
            body={'status':'alive' if self.path=='/livez' else 'ready'} if self.path in ('/livez','/readyz') else {'code':'maintenance','request_id':'test'}
            self.send_response(200 if self.path in ('/livez','/readyz') else 503)
            for k,v in headers().items():self.send_header(k,v)
            self.end_headers();self.wfile.write(json.dumps(body).encode())
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    monkeypatch.setattr(probe,'service_url',lambda ns:'http://127.0.0.1:'+str(server.server_port))
    monkeypatch.setenv('HTTP_PROXY','http://127.0.0.1:1')
    try:
        if redirect:
            with pytest.raises(ValueError):probe.probe_frozen_http('file-platform')
            assert seen==[('GET','/livez')]
        else:
            result=probe.probe_frozen_http('file-platform')
            assert [v['status'] for v in result['requests']]==[200,200,503,503]
            assert seen[-1]==('POST','/api/v1/auth/login')
    finally:server.shutdown();server.server_close();thread.join(timeout=5)
