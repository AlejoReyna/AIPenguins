#!/usr/bin/env python3
"""Create an SES SMTP credential for an existing IAM user and store it in the cluster.

The access key goes from AWS to the external Secret `ses-smtp` in memory: it is never printed or
written to disk. Sends no mail. Requires --execute, AWS credentials and the open tunnel to the Pi.
"""
import argparse
import base64
import hashlib
import hmac
import json
from pathlib import Path
import subprocess


def smtp_password(secret_key, region):
    """AWS's documented conversion of a secret access key into an SES SMTP password."""
    signature = ('AWS4' + secret_key).encode()
    for part in ('11111111', region, 'ses', 'aws4_request', 'SendRawEmail'):
        signature = hmac.new(signature, part.encode(), hashlib.sha256).digest()
    return base64.b64encode(b'\x04' + signature).decode()


def run(argv, payload=None):
    result = subprocess.run(argv, input=payload, capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise SystemExit(f'{argv[0]} failed; private output omitted.')
    return result.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--iam-user', required=True)
    parser.add_argument('--region', required=True)
    parser.add_argument('--expected-node', required=True)
    parser.add_argument('--kubeconfig', default='~/.kube/clubpenguin-pi.yaml')
    args = parser.parse_args()
    if not args.execute:
        print(f'Preview: new access key for {args.iam_user}, stored in Secret ses-smtp. No changes. Use --execute.')
        return
    path = Path(args.kubeconfig).expanduser()
    if path.stat().st_mode & 0o077:
        raise SystemExit('Dedicated kubeconfig must have mode 0600.')
    kube = ['kubectl', '--kubeconfig', str(path), '--context=default', '--request-timeout=15s']
    cfg = json.loads(run(kube + ['config', 'view', '-o', 'json']))
    if len(cfg['clusters']) != 1 or cfg['clusters'][0]['cluster']['server'] != 'https://127.0.0.1:16443':
        raise SystemExit('Unexpected Kubernetes destination. Use the dedicated Pi tunnel.')
    nodes = json.loads(run(kube + ['get', 'nodes', '-o', 'json']))['items']
    if len(nodes) != 1 or nodes[0]['metadata']['name'] != args.expected_node:
        raise SystemExit('Unexpected node; no key created.')
    aws = ['aws', 'iam', '--output', 'json']
    user = ['--user-name', args.iam_user]
    old = [k['AccessKeyId'] for k in json.loads(run(aws + ['list-access-keys'] + user))['AccessKeyMetadata']]
    if len(old) > 1:
        raise SystemExit('The user already has two access keys; delete the unused one first.')
    key = json.loads(run(aws + ['create-access-key'] + user))['AccessKey']
    values = {'host': f'email-smtp.{args.region}.amazonaws.com', 'username': key['AccessKeyId'],
              'password': smtp_password(key['SecretAccessKey'], args.region)}
    secret = {'apiVersion': 'v1', 'kind': 'Secret', 'type': 'Opaque',
              'metadata': {'name': 'ses-smtp', 'namespace': 'clubpenguin'},
              'data': {name: base64.b64encode(value.encode()).decode() for name, value in values.items()}}
    try:
        run(kube + ['apply', '--server-side', '--field-manager=clubpenguin-mail-operator', '-f', '-'], json.dumps(secret))
    except BaseException:
        run(aws + ['delete-access-key', '--access-key-id', key['AccessKeyId']] + user)
        print('The Secret was not stored; the new access key was deleted.')
        raise
    print('Secret ses-smtp stored; the key was not printed. Restart dash to load it.')
    if old:
        print(f'Once mail works, delete the previous access key: {old[0]}')


if __name__ == '__main__':
    main()
