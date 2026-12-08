#!/usr/bin/env python3
"""Configure main-only GitHub deployment environments using the operator's gh login."""
import json
import subprocess

import lablib

REPO = 'AlejoReyna/AIPenguins'
# GHCR packages keep the name they were created with when the repository is renamed, so the
# prefix is fixed here instead of being derived from REPO (that would point CD at empty packages).
REGISTRY = 'ghcr.io/alejoreyna/clubpenguinfork'


def run(command, data=None):
    result = subprocess.run(command, input=json.dumps(data) if data is not None else None,
                            capture_output=True, text=True)
    if result.returncode:
        raise SystemExit('Configuration failed: ' + ' '.join(command[:3]) + ' (credential details withheld)')
    return json.loads(result.stdout) if result.stdout.strip() else None


def main():
    cfg = lablib.load_config(keys=('CP_PUBLIC_HOSTNAME',))
    run(['gh', 'api', '-X', 'PUT', f'repos/{REPO}/actions/permissions/fork-pr-contributor-approval',
         '-f', 'approval_policy=all_external_contributors'])
    for environment in ('clubpenguin-lab', 'clubpenguin-backup'):
        endpoint = f'repos/{REPO}/environments/{environment}'
        run(['gh', 'api', '-X', 'PUT', endpoint, '--input', '-'],
            {'deployment_branch_policy': {'protected_branches': False, 'custom_branch_policies': True}})
        policies = run(['gh', 'api', endpoint + '/deployment-branch-policies'])
        if not any(x['name'] == 'main' for x in policies['branch_policies']):
            run(['gh', 'api', '-X', 'POST', endpoint + '/deployment-branch-policies', '-f', 'name=main', '-f', 'type=branch'])
    values = {'CP_AUTO_DEPLOY_ENABLED': 'false', 'CP_BACKUP_ENABLED': 'false',
              'CP_NODE_NAME': cfg['CP_NODE_NAME'], 'CP_REGISTRY': REGISTRY}
    # Preserve the live provider mode rather than changing it while enabling CI.
    live = run(['kubectl', '--kubeconfig', cfg['CP_KUBECONFIG'], '--context', 'default', '-n', 'clubpenguin',
                'get', 'deployment', 'bots', '-o', 'json'])
    bot = next(c for c in live['spec']['template']['spec']['containers'] if c['name'] == 'bots')
    values['CP_BOTS_PROVIDER_MODE'] = next(e['value'] for e in bot['env'] if e['name'] == 'BOTS_PROVIDER_MODE')
    proxy = run(['kubectl', '--kubeconfig', cfg['CP_KUBECONFIG'], '--context', 'default', '-n', 'clubpenguin',
                 'get', 'deployment', 'web', '-o', 'json'])
    origins = next(e['value'] for c in proxy['spec']['template']['spec']['containers'] for e in c.get('env', [])
                   if e['name'] == 'ALLOWED_ORIGINS')
    values['CP_PROXY_EXTRA_HOSTS'] = ','.join(h for h in origins.split(',') if h and h != cfg['CP_PUBLIC_HOSTNAME'])
    for key, value in values.items():
        run(['gh', 'variable', 'set', key, '--repo', REPO, '--body', value])
    run(['gh', 'api', '-X', 'PUT', f'repos/{REPO}/branches/main/protection', '--input', '-'], {
        'required_status_checks': {'strict': True, 'contexts': ['Validate configuration', 'Test isolated containers and bots']},
        'enforce_admins': False, 'required_pull_request_reviews': {'required_approving_review_count': 0}, 'restrictions': None})
    print('GitHub environments, main protection and GHCR prefix configured; auto deploy and scheduled backup remain off.')


if __name__ == '__main__':
    main()
