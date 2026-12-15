"""Bound request/reply channel for a migration Job and its live parent.

Only the administrator's attached stdin supplies replies. The child never gets
cluster, SSH or OBS credentials. EOF, stale replies and timeouts stop execution;
there is no reconnect or retry. This module alone does not launch a migration.
"""
import json
import os
import secrets
import select
import time

LIMIT = 16384


def failure_summary(error):
    """Keep exception classes and code locations, never messages/locals/SQL."""
    from pathlib import Path
    import re
    def location(value):
        return re.sub(r'[^A-Za-z0-9_.<>-]','_',value)[:128] or 'unknown'
    chain=[]
    seen=set()
    while error is not None and id(error) not in seen and len(chain)<6:
        seen.add(id(error))
        frames=[]
        tb=error.__traceback__
        while tb is not None and len(frames)<12:
            frames.append(dict(file=location(Path(tb.tb_frame.f_code.co_filename).name),
                function=location(tb.tb_frame.f_code.co_name),line=tb.tb_lineno))
            tb=tb.tb_next
        chain.append(dict(error_type=type(error).__name__,frames=frames))
        error=error.__cause__ or error.__context__
    return chain


def read_line(fd, *, timeout=75):
    deadline=time.monotonic()+timeout
    result=bytearray()
    while len(result)<LIMIT:
        remaining=deadline-time.monotonic()
        if remaining<=0 or not select.select([fd],[],[],remaining)[0]:
            raise TimeoutError("Migration parent channel timed out")
        chunk=os.read(fd,1)
        if not chunk:
            raise RuntimeError("Migration parent disconnected; reconcile")
        if chunk==b"\n":
            return bytes(result)
        result.extend(chunk)
    raise ValueError("Oversized migration reply")


class ChildChannel:
    def __init__(self,operation_id,pod_uid,*,read,write):
        if not operation_id or not pod_uid:
            raise ValueError("Bound operation and Pod required")
        self.operation_id,self.pod_uid=operation_id,pod_uid
        self.read,self.write=read,write
        self.sequence=0
        self.failed=False

    def request(self,kind,payload):
        if self.failed:
            raise RuntimeError("Failed migration channel cannot be reused")
        if kind not in ("verify","bind"):
            raise ValueError("Unsupported migration request")
        self.sequence+=1
        envelope=dict(operation_id=self.operation_id,pod_uid=self.pod_uid,
            sequence=self.sequence,nonce=secrets.token_hex(32),kind=kind,payload=payload)
        try:
            self.write(json.dumps(envelope,separators=(",",":"))+"\n")
            raw=self.read()
            if len(raw)>LIMIT:
                raise ValueError("Oversized migration reply")
            reply=json.loads(raw)
            identity={key:envelope[key] for key in ("operation_id","pod_uid","sequence","nonce","kind")}
            if (not isinstance(reply,dict) or set(reply)!=set(identity)|{"result"}
                    or type(reply.get("sequence")) is not int
                    or any(reply.get(k)!=v for k,v in identity.items())):
                raise ValueError("Unbound migration reply")
            return reply["result"]
        except Exception:
            self.failed=True
            raise

    def verify(self):
        return self.request("verify",{})

    def bind(self,connection_id):
        if type(connection_id) is not int or connection_id<=0:
            raise ValueError("Actual database connection required")
        if self.request("bind",dict(connection_id=connection_id))!={"bound":True}:
            self.failed=True
            raise ValueError("Parent did not bind the migration connection")


class ParentChannel:
    """Each request calls the parent's live verifier; cached evidence is forbidden."""
    def __init__(self,operation_id,pod_uid,*,verify,bind):
        self.operation_id,self.pod_uid=operation_id,pod_uid
        self.verify,self.bind=verify,bind
        self.sequence=0
        self.bound=False
        self.failed=False

    def respond(self,raw):
        if self.failed:
            raise RuntimeError("Failed migration channel cannot be reused")
        try:
            if len(raw)>LIMIT:
                raise ValueError("Oversized migration request")
            request=json.loads(raw)
            keys={"operation_id","pod_uid","sequence","nonce","kind","payload"}
            import re
            if (not isinstance(request,dict) or set(request)!=keys
                    or request["operation_id"]!=self.operation_id or request["pod_uid"]!=self.pod_uid
                    or type(request["sequence"]) is not int or request["sequence"]!=self.sequence+1
                    or not isinstance(request["nonce"],str)
                    or not re.fullmatch(r"[a-f0-9]{64}",request["nonce"])):
                raise ValueError("Unbound migration request")
            self.sequence+=1
            if request["kind"]=="verify" and request["payload"]=={}:
                result=self.verify()
            elif request["kind"]=="bind" and not self.bound:
                payload=request["payload"]
                if (not isinstance(payload,dict) or set(payload)!={"connection_id"}
                        or type(payload["connection_id"]) is not int or payload["connection_id"]<=0):
                    raise ValueError("Invalid migration connection")
                self.bind(payload["connection_id"])
                self.bound=True
                result={"bound":True}
            else:
                raise ValueError("Unexpected migration request or repeated bind")
            reply={key:request[key] for key in keys-{"payload"}}
            reply["result"]=result
            return json.dumps(reply,separators=(",",":"))+"\n"
        except Exception:
            self.failed=True
            raise
