"""Create local-only identity, TLS leaf and reviewable deployment artifacts."""
import hashlib,ipaddress,json,tarfile
from datetime import datetime,timedelta,timezone
from pathlib import Path
from cryptography import x509
from cryptography.x509.oid import NameOID,ExtendedKeyUsageOID
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa,ed25519

root=Path(__file__).resolve().parents[2]
private=root/'.secrets/private-access';private.mkdir(parents=True,exist_ok=True)
certpath=private/'localhost.crt'
if not certpath.exists():
 key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
 name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'File Platform localhost')]);now=datetime.now(timezone.utc)
 cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
   .not_valid_before(now-timedelta(minutes=5)).not_valid_after(now+timedelta(days=365))
   .add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
   .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost'),x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
   .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
   .sign(key,hashes.SHA256()))
 (private/'localhost.key').write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
 certpath.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
 (private/'localhost.cer').write_bytes(cert.public_bytes(serialization.Encoding.DER))
 (private/'certificate.json').write_text(json.dumps({'thumbprint':cert.fingerprint(hashes.SHA1()).hex().upper(),'expires':cert.not_valid_after_utc.isoformat()}))
if not (private/'tunnel-key').exists():
 key=ed25519.Ed25519PrivateKey.generate()
 (private/'tunnel-key').write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.OpenSSH,serialization.NoEncryption()))
 (private/'tunnel-key.pub').write_bytes(key.public_key().public_bytes(serialization.Encoding.OpenSSH,serialization.PublicFormat.OpenSSH)+b' file-platform-private-access\n')
dist=root/'frontend-vben/apps/web-antd/dist';cfg=Path(__file__).parent/'nginx.conf'
h=hashlib.sha256(cfg.read_bytes())
for p in sorted(dist.rglob('*')):
 if p.is_file():h.update(str(p.relative_to(dist)).encode());h.update(p.read_bytes())
release='web-'+h.hexdigest()[:12];image='localhost/file-platform-web:'+release
out=root/'.deployment-work/releases'/release;out.mkdir(exist_ok=True,parents=True)
base=json.loads((root/'.deployment-work/nginx-base-record.json').read_text())
docker=f"FROM {base['reference']}\nCOPY dist/ /usr/share/nginx/html/\nCOPY nginx.conf /etc/nginx/nginx.conf\nUSER 101:101\nENTRYPOINT [\"nginx\",\"-g\",\"daemon off;\"]\n"
(out/'Dockerfile').write_text(docker)
with tarfile.open(out/'context.tar.gz','w:gz') as t:
 t.add(dist,arcname='dist');t.add(cfg,arcname='nginx.conf');t.add(out/'Dockerfile',arcname='Dockerfile')
def res(kind,name,spec,api='v1'):return {'apiVersion':api,'kind':kind,'metadata':{'name':name,'namespace':'file-platform'},'spec':spec}
labels={'app':'file-platform-web'}
container={'name':'web','image':image,'imagePullPolicy':'Never','ports':[{'name':'https','containerPort':8443}],
 'resources':{'requests':{'cpu':'50m','memory':'64Mi'},'limits':{'cpu':'500m','memory':'192Mi'}},
 'securityContext':{'allowPrivilegeEscalation':False,'readOnlyRootFilesystem':True,'capabilities':{'drop':['ALL']}},
 'volumeMounts':[{'name':'tmp','mountPath':'/tmp'},{'name':'tls','mountPath':'/run/web-tls','readOnly':True}],
 'readinessProbe':{'httpGet':{'scheme':'HTTPS','path':'/healthz','port':'https'},'periodSeconds':5},
 'livenessProbe':{'httpGet':{'scheme':'HTTPS','path':'/healthz','port':'https'},'periodSeconds':15}}
pod={'nodeSelector':{'kubernetes.io/hostname':'node-03'},'automountServiceAccountToken':False,
 'securityContext':{'runAsNonRoot':True,'runAsUser':101,'runAsGroup':101,'fsGroup':101,'seccompProfile':{'type':'RuntimeDefault'}},
 'containers':[container],'volumes':[{'name':'tmp','emptyDir':{'sizeLimit':'64Mi'}},{'name':'tls','secret':{'secretName':'file-platform-web-tls','defaultMode':288}}]}
deploy=res('Deployment','file-platform-web',{'replicas':1,'revisionHistoryLimit':3,'selector':{'matchLabels':labels},'template':{'metadata':{'labels':labels},'spec':pod}},'apps/v1')
svc=res('Service','file-platform-web',{'type':'ClusterIP','selector':labels,'ports':[{'name':'https','port':8443,'targetPort':'https'}]})
net='networking.k8s.io/v1'
webpol=res('NetworkPolicy','file-platform-web-private',{'podSelector':{'matchLabels':labels},'policyTypes':['Ingress','Egress'],'ingress':[], 'egress':[
 {'to':[{'podSelector':{'matchLabels':{'app':'file-platform-api'}}}],'ports':[{'protocol':'TCP','port':8000}]},
 {'to':[{'namespaceSelector':{'matchLabels':{'kubernetes.io/metadata.name':'kube-system'}},'podSelector':{'matchLabels':{'k8s-app':'kube-dns'}}}],'ports':[{'protocol':'UDP','port':53},{'protocol':'TCP','port':53}]}]},net)
apipol=res('NetworkPolicy','file-platform-api-from-web',{'podSelector':{'matchLabels':{'app':'file-platform-api'}},'policyTypes':['Ingress'],'ingress':[{'from':[{'podSelector':{'matchLabels':labels}}],'ports':[{'protocol':'TCP','port':8000}]}]},net)
(out/'web.json').write_text(json.dumps({'apiVersion':'v1','kind':'List','items':[webpol,apipol,deploy,svc]},indent=2))
record={'release':release,'image':image,'origin':'https://localhost:18443','base':base['reference'],'output':str(out)}
(root/'.deployment-work/private-web-release.json').write_text(json.dumps(record,indent=2));print(json.dumps(record))
