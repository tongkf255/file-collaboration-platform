"""Bounded-body internal Service observation; not business health or authority.

Run from a trusted probe pod in the intended cluster. Caller verifies namespace,
Service/endpoints and current FROZEN ownership separately and imposes an outer
process deadline. No auth, credentials, proxies, redirects or request retries.
"""
import json
import math
import re
import urllib.error
import urllib.request


def service_url(namespace):
    if namespace!='file-platform' and (not isinstance(namespace,str) or not re.fullmatch(r'auth-check-[a-f0-9]{8}',namespace)):
        raise ValueError('Unexpected probe namespace')
    return 'http://file-platform-api.'+namespace+'.svc.cluster.local:8000'


def validate_response(path,status,headers,body):
    if len(body)>4096 or headers.get('content-type','').split(';')[0].strip().lower()!='application/json':
        raise ValueError('Unexpected HTTP response type or size')
    try:obj=json.loads(body)
    except (ValueError,UnicodeError):raise ValueError('Invalid HTTP JSON response') from None
    if path in ('/livez','/readyz'):
        if status!=200 or obj!={'status':'alive' if path=='/livez' else 'ready'}:
            raise ValueError('API dependency or liveness check failed')
    elif path in ('/api/v1/auth/me','/api/v1/auth/login'):
        if (status!=503 or not isinstance(obj,dict) or obj.get('code')!='maintenance'
                or not isinstance(obj.get('request_id'),str) or not obj['request_id']
                or 'no-store' not in [x.strip().lower() for x in headers.get('cache-control','').split(',')]
                or headers.get('retry-after')!='30'):
            raise ValueError('Expected fail-closed maintenance response')
    else:raise ValueError('Unexpected probe route')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        return None


def probe_frozen_http(namespace, *, timeout=5):
    base=service_url(namespace)
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0<timeout<=10:
        raise ValueError('Bounded socket timeout required')
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),_NoRedirect())
    results=[]
    for method,path in (('GET','/livez'),('GET','/readyz'),('GET','/api/v1/auth/me'),('POST','/api/v1/auth/login')):
        request=urllib.request.Request(base+path,data=b'{}' if method=='POST' else None,method=method,
            headers={'Accept':'application/json','Content-Type':'application/json'})
        try:response=opener.open(request,timeout=timeout)
        except urllib.error.HTTPError as exc:response=exc
        try:
            status=response.getcode()
            headers={k.lower():v for k,v in response.headers.items()}
            validate_response(path,status,headers,response.read(4097))
        finally:response.close()
        results.append(dict(method=method,path=path,status=status))
    return dict(status='FROZEN_HTTP_OBSERVED',namespace=namespace,requests=results,business_verified=False)
