#!/usr/bin/env python3
"""Prove that a recorded backup can be restored, WITHOUT touching the live database.

Reads a local dump and its manifest, checks size and SHA-256 against the
manifest, restores it into a throwaway `restore_*` database inside postgres-0, reads the
data back and drops that database. The live `houdini` database is never written; replacing
it is a separate, manual and explicit procedure (docs/operations.md).
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lablib  # noqa: E402

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--dump', required=True, help='local dump file (its .json manifest must sit next to it)')
parser.add_argument('--kubeconfig')
parser.add_argument('--keep', action='store_true', help='keep the scratch database for inspection')
args = parser.parse_args()

cfg = lablib.load_config()
kubeconfig = args.kubeconfig or cfg['CP_KUBECONFIG']
base = ['kubectl', '--kubeconfig', kubeconfig, '--context', 'default', '-n', 'clubpenguin', 'exec']

dump = Path(args.dump)
manifest = json.loads(dump.with_suffix('.json').read_text())
data = dump.read_bytes()
if len(data) != manifest['bytes'] or hashlib.sha256(data).hexdigest() != manifest['sha256']:
    raise SystemExit('FAIL: the dump does not match its manifest (size or SHA-256)')
print('Dump matches its manifest (size and SHA-256).')

scratch = 'restore_' + time.strftime('%Y%m%dt%H%M%S', time.gmtime())
if scratch == 'houdini' or not scratch.startswith('restore_'):
    raise SystemExit('Refusing to use a non-scratch database name')

def postgres(command, **kwargs):
    return subprocess.run(base + ['postgres-0', '--'] + command, check=True, capture_output=True, timeout=900, **kwargs)

postgres(['createdb', '-U', 'houdini', scratch])
try:
    with dump.open('rb') as handle:
        subprocess.run(base + ['-i', 'postgres-0', '--', 'pg_restore', '-U', 'houdini', '--no-owner', '--no-acl',
                               '--exit-on-error', '-d', scratch], stdin=handle, check=True, capture_output=True, timeout=900)
    accounts = int(postgres(['psql', '-U', 'houdini', '-d', scratch, '-At', '-v', 'ON_ERROR_STOP=1',
                             '-c', 'SELECT count(*) FROM penguin;']).stdout.decode().strip())
finally:
    if not args.keep:
        postgres(['dropdb', '-U', 'houdini', '--if-exists', scratch])
print(f'PASS: restored into scratch database {scratch}; {accounts} accounts read back '
      f'(manifest recorded {manifest.get("restored_accounts")}).')
print('The live database was not touched.' + (f' Scratch database kept: {scratch}.' if args.keep else ''))
