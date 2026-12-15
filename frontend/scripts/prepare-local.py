"""Create loopback-only TLS and disposable test credentials. Never touches production."""
import ipaddress,json,secrets
from datetime import datetime,timedelta,timezone
from pathlib import Path
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa

root=Path(__file__).resolve().parents[1]/'.local'
root.mkdir(exist_ok=True)
key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'File Platform local test')])
now=datetime.now(timezone.utc)
cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
      .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5))
      .not_valid_after(now+timedelta(days=7)).add_extension(x509.SubjectAlternativeName([
          x509.DNSName('localhost'),x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
      .sign(key,hashes.SHA256()))
(root/'localhost.key').write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
(root/'localhost.crt').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
(root/'test-account.json').write_text(json.dumps({'username':'ui_tester','password':secrets.token_urlsafe(24),'control':secrets.token_hex(24)}))
print('Local test certificate and disposable account prepared; no system trust settings changed.')
