"""Create a deterministic source-only controller archive; no deployment or secrets."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile


def build(root, output):
    root=Path(root).resolve();output=Path(output)
    files=[]
    for directory in ('backend/src','backend/migrations','backend/deploy','ops/deploy','ops/backup','ops/iam'):
        files.extend(p for p in (root/directory).rglob('*.py') if '__pycache__' not in p.parts and not p.name.startswith('test_'))
    files.extend(root/p for p in ('backend/pyproject.toml','backend/alembic.ini'))
    files=sorted(set(files))
    if any(p.is_symlink() or root not in p.resolve().parents for p in files):raise ValueError('Unsafe source path')
    payload={p.relative_to(root).as_posix():p.read_bytes() for p in files}
    manifest={name:hashlib.sha256(data).hexdigest() for name,data in payload.items()}
    with output.open('xb') as raw,gzip.GzipFile(fileobj=raw,mode='wb',filename='',mtime=0) as gz,tarfile.open(fileobj=gz,mode='w') as archive:
        for name,data in list(payload.items())+[('controller-manifest.json',json.dumps(manifest,sort_keys=True).encode())]:
            info=tarfile.TarInfo(name);info.size=len(data);info.mode=0o600;info.mtime=0
            archive.addfile(info,io.BytesIO(data))
    return dict(archive_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),files=len(files),scope='CONTROLLER_SOURCE_ONLY')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',required=True)
    args=parser.parse_args();print(json.dumps(build(Path(__file__).resolve().parents[2],args.output)))
