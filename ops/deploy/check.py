"""Local recovery check; connection inventory and trust files stay in .secrets."""
import argparse
import concurrent.futures
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import uuid


def strict_client(paramiko, known_hosts):
    client = paramiko.SSHClient()
    client.load_host_keys(str(known_hosts))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    return client


def boot_record(node, output, previous):
    lines = output.splitlines()
    if len(lines) != 4:
        raise ValueError('Incomplete boot response')
    uuid.UUID(lines[2])
    uptime = float(lines[3].split()[0])
    if uptime < 0:
        raise ValueError('Invalid uptime')
    old = previous.get('output', '').splitlines()
    rebooted = len(old) < 3 or lines[2] != old[2]
    return dict(node=node, output=output, exit_code=0, rebooted=rebooted,
                uptime_seconds=uptime, full_recovery_required=rebooted or uptime < 600)


def main():
    import paramiko
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inventory', type=Path, required=True, help='Private JSON: control/compute01/compute02 host mapping')
    parser.add_argument('--known-hosts', type=Path, required=True)
    parser.add_argument('--certificate', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    hosts = json.loads(args.inventory.read_text(encoding='utf-8'))
    if set(hosts) != {'control', 'compute01', 'compute02'}:
        parser.error('Inventory must contain exactly three named nodes')
    password = os.environ.get('FP_SSH_PASSWORD')
    if not password:
        parser.error('FP_SSH_PASSWORD must be provided to this process')
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    last = args.output_dir / 'last-boot-check.json'
    previous = json.loads(last.read_text()) if last.exists() else {'nodes': []}
    if last.exists():
        (args.output_dir / ('boot-before-' + stamp + '.json')).write_bytes(last.read_bytes())

    def connect(node):
        client = strict_client(paramiko, args.known_hosts)
        try:
            client.connect(hosts[node], username='root', password=password,
                           look_for_keys=False, allow_agent=False,
                           timeout=15, auth_timeout=15, banner_timeout=15)
            return client
        except Exception:
            client.close()
            raise

    def boot(node):
        try:
            with connect(node) as client:
                _, out, err = client.exec_command(
                    'date -Iseconds; uptime -s; cat /proc/sys/kernel/random/boot_id; cat /proc/uptime', timeout=20)
                value = out.read().decode()
                if out.channel.recv_exit_status() != 0:
                    raise RuntimeError('Boot check failed')
            old = next((x for x in previous['nodes'] if x['node'] == node), {})
            return boot_record(node, value, old)
        except Exception as exc:
            return dict(node=node, exit_code=1, error_type=type(exc).__name__)

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        nodes = list(pool.map(boot, ('control', 'compute01', 'compute02')))
    boots = dict(checked_at=datetime.now(timezone.utc).isoformat(), nodes=nodes)
    encoded = json.dumps(boots, indent=2)
    (args.output_dir / ('boot-' + stamp + '.json')).write_text(encoded, encoding='utf-8')
    # An interrupted write must not truncate the comparison record.
    temporary = last.with_suffix('.tmp')
    temporary.write_text(encoded, encoding='utf-8')
    temporary.replace(last)
    report = {'boot': boots, 'problems': []}
    if any(x['exit_code'] for x in nodes):
        report['problems'].append('ssh_or_boot_check_failed')
    else:
        try:
            source = Path(__file__).with_name('inventory.py').read_text(encoding='utf-8')
            with connect('control') as client:
                stdin, stdout, stderr = client.exec_command('python3 -c ' + shlex.quote(source), timeout=300)
                stdin.write(args.certificate.read_text(encoding='utf-8'))
                stdin.channel.shutdown_write()
                observed = json.loads(stdout.read().decode())
                code = stdout.channel.recv_exit_status()
                report['cluster'] = observed
                report['problems'].extend(observed.get('problems', ['missing_check_result']))
                if code and not report['problems']:
                    report['problems'].append('remote_check_failed')
        except Exception as exc:
            report['problems'].append('cluster_check:' + type(exc).__name__)
    evidence = args.output_dir / ('recovery-' + stamp + '.json')
    evidence.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'status': 'FAILED' if report['problems'] else 'RECOVERY_CHECKED',
                      'evidence': str(evidence), 'problems': report['problems'],
                      'rebooted': [x['node'] for x in nodes if x.get('rebooted')]}))
    return int(bool(report['problems']))


if __name__ == '__main__':
    raise SystemExit(main())
