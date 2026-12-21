#!/usr/bin/env python3
"""Deployment steps for the Raspberry Pi, run by the trusted Mac agent.

  preflight   private state, tunnel, dedicated kubeconfig target and Ansible preflight
  adopt       import the manually created Cloudflare connector into the state (dry run first)
  plan        saved Terraform plan for infra/cluster + policy gate (no apply)
  apply       backup if required, then apply exactly the saved plan
  verify      rollout, images, HTTP, WebSocket, game journey, Prometheus, public edge
  record      store the release manifest locally after a verified deployment
  evidence    copy non-secret evidence to a folder, refusing if it looks sensitive
  cleanup     close a tunnel this run opened and delete this run's private workspace

The Mac runner holds the private Terraform state and release history.

Nothing here prints credentials, plans, state, Secret contents or the environment.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lablib  # noqa: E402
import plan_gate  # noqa: E402
import release  # noqa: E402
from lablib import ROOT, fail, run  # noqa: E402

CLUSTER = ROOT / 'infra/cluster'
NAMESPACE = 'clubpenguin'
STATIC_VARS = ['-var=game_enabled=true', '-var=web_enabled=true',
               # Explicit on purpose: a clean checkout must not retire the (adopted) tunnel connector.
               '-var=cloudflared_enabled=true']
ROLLOUTS = [('statefulset', 'postgres'), ('deployment', 'redis'), ('deployment', 'login'), ('deployment', 'glaciar'),
            ('deployment', 'dash'), ('deployment', 'exporter'), ('deployment', 'web')]


# --- helpers -----------------------------------------------------------------

def workspace(create=True):
    return lablib.RunDir(run_id=os.environ.get('PLAN_RUN_ID') or None, create=create)


def kubectl(cfg, *args, timeout=60, check=True):
    return run(['kubectl', '--kubeconfig', cfg['CP_KUBECONFIG'], '--context', 'default'] + list(args),
               timeout=timeout, check=check, quiet=True)


def terraform_env(ws):
    cache = Path.home() / '.clubpenguin-lab/plugin-cache'
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    return {'TF_DATA_DIR': str(ws.sub('tfdata')), 'TF_IN_AUTOMATION': '1',
            'TF_INPUT': '0', 'TF_PLUGIN_CACHE_DIR': str(cache)}


def terraform(env, *args, check=True, timeout=1800):
    return run(['terraform', f'-chdir={CLUSTER}'] + list(args), env=env, check=check, timeout=timeout, quiet=True)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def terraform_version(env):
    return json.loads(run(['terraform', 'version', '-json'], env=env, quiet=True).stdout)['terraform_version']


def evidence(ws, name, data):
    lablib.write_json(ws.sub('evidence') / name, data)


def tunnel(ws, action):
    return run([sys.executable, str(ROOT / 'scripts/tunnel.py'), action, '--state-file', str(ws.path / 'tunnel.state')],
               check=(action != 'stop'), timeout=120, quiet=True)


# --- preflight -----------------------------------------------------------------

# The web image is ~4 GiB compressed and ~3.7 GiB unpacked; every other image is small.
ROLLOUT_FREE_GIB = 16
ROLLOUT_FREE_GIB_WEB_UNCHANGED = 8


def rollout_free_gib(cfg, manifest_path):
    """Free space a rollout needs: the full margin only when the web image will be pulled."""
    if not manifest_path:
        return ROLLOUT_FREE_GIB
    want = json.loads(Path(manifest_path).read_text())['components']['web']
    pods = json.loads(kubectl(cfg, '-n', NAMESPACE, 'get', 'pods', '-l', 'app=web', '-o', 'json').stdout)['items']
    live = [p for p in pods if not p['metadata'].get('deletionTimestamp')]
    node_aliases = _node_image_aliases(cfg) if live else {}
    unchanged = bool(live) and all(
        _image_matches_digest(pod, status, want, node_aliases)
        for pod in live for status in pod['status'].get('containerStatuses', []) if status['name'] == 'web')
    need = ROLLOUT_FREE_GIB_WEB_UNCHANGED if unchanged else ROLLOUT_FREE_GIB
    print(f'Web image {"unchanged" if unchanged else "changes or is unknown"}: rollout needs {need} GiB free.')
    return need


def cmd_preflight(args):
    cfg = lablib.load_config('plan')
    ws = workspace()
    print('Pruned stale run directories:', ws.prune_stale() or 'none')
    lablib.state_path(cfg)
    print('Private Terraform state found on the runner.')
    print(tunnel(ws, 'start').stdout.strip())
    verified = run([sys.executable, str(ROOT / 'scripts/tunnel.py'), 'verify', '--kubeconfig', cfg['CP_KUBECONFIG']], quiet=True)
    print(verified.stdout.strip())
    if args.rollout:
        nodes = json.loads(kubectl(cfg, 'get', 'nodes', '-o', 'json').stdout)['items']
        conditions = nodes[0]['status']['conditions']
        if not any(item['type'] == 'DiskPressure' and item['status'] == 'False' for item in conditions):
            fail('The Raspberry Pi reports disk pressure or its disk conditions are unavailable.')
    command = ['ansible-playbook', 'preflight.yml',
               '-e', f'ansible_host={cfg["CP_PI_HOST"]}', '-e', f'ansible_user={cfg["CP_PI_USER"]}']
    if cfg['CP_SSH_CONFIG']:
        command += ['-e', f'ansible_ssh_common_args=-F {cfg["CP_SSH_CONFIG"]}']
    if args.rollout:
        # Image-only rollout overlaps the old and new images. It does not provision volumes.
        command += ['-e', f'minimum_free_bytes={rollout_free_gib(cfg, args.manifest) * 1024**3}']
    result = run(command, timeout=300, quiet=True, cwd=ROOT / 'ansible',
                 env={'ANSIBLE_STDOUT_CALLBACK': 'default', 'ANSIBLE_NOCOLOR': '1'})
    recap = [line for line in result.stdout.splitlines() if 'ok=' in line]
    print('Ansible preflight passed:', ' '.join(recap[-1].split()[1:]) if recap else 'ok')
    evidence(ws, 'preflight.json', {'private_state_present': True, 'node_verified': True,
                                    'ansible_preflight': 'passed', 'created_utc': time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())})


# --- plan ----------------------------------------------------------------------

def live_objects(cfg):
    """What exists in the cluster that Terraform might try to create (names only)."""
    live = {}
    for kind, name in (('deployment', 'cloudflared'), ('networkpolicy', 'web-from-cloudflared'),
                       ('networkpolicy', 'postgres-ingress'), ('networkpolicy', 'redis-ingress')):
        found = kubectl(cfg, '-n', NAMESPACE, 'get', kind, name, '-o', 'name', check=False)
        live[f'{kind}/{name}'] = found.returncode == 0
    for name in ('cloudflared-token', 'redis-auth'):
        secret = kubectl(cfg, '-n', NAMESPACE, 'get', 'secret', name, '-o', 'name', check=False)
        live[f'secret/{name}'] = secret.returncode == 0 and bool(secret.stdout.strip())
    return live


def puffle_settings(manifest, cfg):
    supported = manifest.get('features', {}).get('puffle') is True
    return {'puffle_enabled': supported and cfg['CP_PUFFLE_ENABLED'] == 'true',
            'puffle_broker_replicas': int(cfg['CP_PUFFLE_BROKER_REPLICAS']) if supported else 0}


def cmd_plan(args):
    cfg = lablib.load_config('plan')
    ws = workspace()
    env = terraform_env(ws)
    manifest = json.loads(Path(args.manifest).read_text())
    if bool(cfg['CP_PUFFLE_WEB_PLAYERS']) != bool(cfg['CP_PUFFLE_SPOTIFY_CLIENT_ID']):
        lablib.fail('Set both CP_PUFFLE_WEB_PLAYERS and CP_PUFFLE_SPOTIFY_CLIENT_ID for the web pilot.')
    if cfg['CP_PARTY_ENABLED'] == 'true' and not cfg['CP_PARTY_PLAYERS']:
        lablib.fail('CP_PARTY_ENABLED=true needs CP_PARTY_PLAYERS (who may invoke /party).')
    values = release.manifest_to_tfvars(manifest, cfg['CP_PUBLIC_HOSTNAME'])
    values.update({
        **puffle_settings(manifest, cfg),
        'puffle_allowed_players': [int(x) for x in cfg['CP_PUFFLE_ALLOWED_PLAYERS'].split(',') if x],
        'puffle_web_players': [int(x) for x in cfg['CP_PUFFLE_WEB_PLAYERS'].split(',') if x],
        'puffle_spotify_client_id': cfg['CP_PUFFLE_SPOTIFY_CLIENT_ID'],
        'panel_show_players': cfg['CP_PANEL_SHOW_PLAYERS'] == 'true',
        # The «Diálogos» panel switch (docs/operations.md). ci.yml sets the same TF_VAR, so a
        # clean checkout never plans to retire the sidecar and its PVC.
        'dialog_feed_enabled': cfg['CP_DIALOG_FEED_ENABLED'] == 'true',
        # Disco /party (infra/cluster/party.tf). ci.yml must carry the same TF_VARs once it is on.
        'party_enabled': cfg['CP_PARTY_ENABLED'] == 'true',
        'party_players': [int(x) for x in cfg['CP_PARTY_PLAYERS'].split(',') if x],
        'seasonal_party': cfg['CP_SEASONAL_PARTY'],
        'proxy_extra_hosts': [x for x in cfg['CP_PROXY_EXTRA_HOSTS'].split(',') if x],
        'public_hostname': cfg['CP_PUBLIC_HOSTNAME'], 'kubeconfig_path': cfg['CP_KUBECONFIG'], 'lan_cidr': cfg['CP_LAN_CIDR'],
        'registry_prefix': cfg['CP_REGISTRY'],
    })
    lablib.write_private(ws.sub('config') / 'release.tfvars.json', json.dumps(values))
    print(tunnel(ws, 'start').stdout.strip())
    ok = run([sys.executable, str(ROOT / 'scripts/tunnel.py'), 'verify', '--kubeconfig', cfg['CP_KUBECONFIG']], quiet=True)
    print(ok.stdout.strip())

    terraform(env, 'init', '-input=false', '-reconfigure', '-lockfile=readonly', '-no-color',
              f'-backend-config=path={lablib.state_path(cfg)}')
    live = live_objects(cfg)
    if not live['secret/cloudflared-token'] and not live['deployment/cloudflared']:
        print('NOTE: secret cloudflared-token is missing; the connector cannot start without it.')
    if not live['secret/redis-auth']:
        # Redis and every runtime read it with requirepass; applying without it takes the game down.
        fail(f'secret redis-auth is missing in {NAMESPACE}; create it by hand first (docs/operations.md).')
    plan_path = ws.sub('plan') / 'release.tfplan'
    plan_path.unlink(missing_ok=True)
    old_umask = os.umask(0o077)
    try:
        result = terraform(env, 'plan', '-input=false', '-lock-timeout=10m', '-detailed-exitcode', '-no-color',
                           f'-out={plan_path}', *STATIC_VARS, f'-var-file={ws.sub("config") / "release.tfvars.json"}',
                           *[f'-target={address}' for address in args.target], check=False)
    finally:
        os.umask(old_umask)
    if result.returncode not in (0, 2):
        fail('terraform plan failed:\n' + lablib.redact(result.stderr[-1500:]))
    plan_path.chmod(0o600)
    shown = terraform(env, 'show', '-json', '-no-color', str(plan_path))
    changes = plan_gate.summarize(json.loads(shown.stdout), cfg['CP_PUBLIC_HOSTNAME'])  # kept in memory; never written or printed
    verdict = plan_gate.classify(changes, live, [a for a in (args.allow_destructive or '').split(',') if a], args.expect)
    print(plan_gate.render(changes, verdict))
    digest = sha256_file(plan_path)
    summary = {'changes': changes, 'verdict': verdict, 'has_changes': bool(changes), 'plan_sha256': digest,
               'terraform_version': terraform_version(env), 'live_checks': {k: bool(v) for k, v in live.items()},
               'manifest_commit': manifest['commit'], 'targets': list(args.target)}
    evidence(ws, 'plan-summary.json', summary)
    lablib.write_private(ws.sub('evidence') / 'plan-summary.md',
                         '# Terraform plan (infra/cluster)\n\n```\n' + plan_gate.render(changes, verdict) + '\n```\n')
    lablib.write_private(ws.path / 'allow-destructive', args.allow_destructive or '')
    if verdict['blocked']:
        lablib.log_issue('error', 'Plan blocked by policy: ' + '; '.join(verdict['blocked'])[:600])
        raise SystemExit(2)
    print(f'Saved plan {digest[:16]}… is private to this run ({ws.name}) and is not published.')


# --- adopt the manually created connector into the state --------------------------

ADOPTABLE = [('kubernetes_deployment_v1.cloudflared[0]', 'deployment', 'cloudflared', 'clubpenguin/cloudflared'),
             ('kubernetes_network_policy_v1.web_from_cloudflared[0]', 'networkpolicy', 'web-from-cloudflared',
              'clubpenguin/web-from-cloudflared'),
             # Applied by hand before the hardening PR (#91) declared them.
             ('kubernetes_network_policy_v1.postgres_ingress[0]', 'networkpolicy', 'postgres-ingress',
              'clubpenguin/postgres-ingress'),
             ('kubernetes_network_policy_v1.redis_ingress[0]', 'networkpolicy', 'redis-ingress',
              'clubpenguin/redis-ingress')]


def cmd_adopt(args):
    """Import the hand-made Cloudflare connector and its network policy into the state.

    Declaring them in HCL does not import them. Dry-run by default; with --execute it
    saves a private copy of the state first, then runs `terraform import` (state-only:
    the live objects are neither modified nor deleted). Run a plan afterwards and review
    it: expect at most an image/argument alignment of the connector.
    """
    cfg = lablib.load_config('plan')
    ws = workspace()
    env = terraform_env(ws)
    base_vars = {'public_hostname': cfg['CP_PUBLIC_HOSTNAME'], 'kubeconfig_path': cfg['CP_KUBECONFIG'],
                 'lan_cidr': cfg['CP_LAN_CIDR'],
                 'registry_prefix': cfg['CP_REGISTRY']}
    lablib.write_private(ws.sub('config') / 'import.tfvars.json', json.dumps(base_vars))
    print(tunnel(ws, 'start').stdout.strip())
    terraform(env, 'init', '-input=false', '-reconfigure', '-lockfile=readonly', '-no-color',
              f'-backend-config=path={lablib.state_path(cfg)}')
    in_state = set(terraform(env, 'state', 'list', '-no-color').stdout.split())
    live = live_objects(cfg)
    todo = []
    for address, kind, name, ident in ADOPTABLE:
        if address in in_state:
            print(f'already in state: {address}')
        elif not live.get(f'{kind}/{name}'):
            print(f'not found in the cluster, nothing to adopt: {kind}/{name}')
        else:
            todo.append((address, ident))
    flags = ['-input=false', '-no-color', '-lock-timeout=10m', *STATIC_VARS,
             f'-var-file={ws.sub("config") / "import.tfvars.json"}']
    for address, ident in todo:
        print(f'{"IMPORT" if args.execute else "would import"}: terraform import {address} {ident}')
    if not todo:
        print('Nothing to adopt.')
        return
    if not args.execute:
        print('Dry run. Re-run with --execute to save the state and import (state change only).')
        return
    backup = ws.path / ('state-before-adopt-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '.json')
    lablib.write_private(backup, terraform(env, 'state', 'pull', '-no-color').stdout)
    print(f'Private state copy: {backup} (contains secrets; keep it out of Git and artifacts, delete after review)')
    for address, ident in todo:
        terraform(env, 'import', *flags, address, ident)
        print(f'imported {address}')
    evidence(ws, 'adopt.json', {'imported': [a for a, _ in todo], 'created_utc': time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())})
    print('Now run a plan and review it before any apply (see docs/operations.md).')


# --- apply ---------------------------------------------------------------------

def cmd_apply(args):
    cfg = lablib.load_config('plan')
    ws = workspace(create=False)
    plan_path = ws.sub('plan') / 'release.tfplan'
    if not plan_path.is_file() or not ws.sub('tfdata').is_dir():
        fail('No saved plan for this run on this agent. Plan and apply must run on the same agent '
             '(pin the pool and agent name) and the plan must not have been cleaned up.')
    if sha256_file(plan_path) != args.expect_sha256:
        fail('The saved plan differs from the one that was reviewed; refusing to apply.')
    env = terraform_env(ws)
    print(tunnel(ws, 'start').stdout.strip())
    # Re-evaluate the policy on the stored plan: the decision must not depend on the earlier job alone.
    shown = terraform(env, 'show', '-json', '-no-color', str(plan_path))
    allow = (ws.path / 'allow-destructive').read_text() if (ws.path / 'allow-destructive').exists() else ''
    changes = plan_gate.summarize(json.loads(shown.stdout), cfg['CP_PUBLIC_HOSTNAME'])
    verdict = plan_gate.classify(changes, live_objects(cfg), [a for a in allow.split(',') if a], args.expect)
    if verdict['blocked']:
        fail('Plan blocked by policy at apply time: ' + '; '.join(verdict['blocked']))

    mode = args.backup
    if verdict['backup_required'] and mode == 'never':
        fail('This plan touches data-bearing resources; --backup never is not allowed for it.')
    if mode == 'always' or (mode == 'auto' and verdict['backup_required']):
        reason = f'pre-deploy {ws.name}'
        print('Taking a verified backup BEFORE applying (' + ', '.join(verdict['backup_reasons'] or ['requested']) + ').')
        run([sys.executable, str(ROOT / 'scripts/backup.py'), '--reason', reason,
             '--json-out', str(ws.sub('evidence') / 'backup-pre-deploy.json')], timeout=1800, quiet=True)
        print('Backup verified (restored into a throwaway database and read back).')
        run([sys.executable, str(ROOT / 'scripts/backup-operator-state.py')], timeout=900, quiet=True)
        print('External configuration and bot ledger backed up privately.')
    else:
        print('Backup before apply: not required for this plan.')

    lablib.state_path(cfg)
    started = time.time()
    old_umask = os.umask(0o077)
    try:
        result = terraform(env, 'apply', '-input=false', '-lock-timeout=10m', '-no-color', str(plan_path),
                           check=False, timeout=3600)
    finally:
        os.umask(old_umask)
    outcome = {'exit_code': result.returncode, 'seconds': round(time.time() - started),
               'applied_plan_sha256': args.expect_sha256, 'created_utc': time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}
    evidence(ws, 'apply.json', outcome)
    if result.returncode != 0:
        print(lablib.redact(result.stderr[-1500:]))
        lablib.log_issue('error', 'terraform apply failed; see docs/operations.md (Rollback)')
        raise SystemExit(1)
    print(f'Applied the reviewed plan in {outcome["seconds"]}s.')


# --- verify --------------------------------------------------------------------

class Checks:
    def __init__(self):
        self.items = []

    def run(self, name, function, blocking=True):
        started = time.time()
        try:
            detail = function() or 'ok'
            status = 'pass'
        except (SystemExit, Exception) as exc:  # noqa: BLE001 - every failure becomes a recorded result
            detail = lablib.redact(str(exc) or type(exc).__name__)[:300]
            status = 'fail' if blocking else 'warn'
        self.items.append({'name': name, 'status': status, 'detail': detail, 'seconds': round(time.time() - started, 1)})
        print(f'[{status.upper():4}] {name}: {detail}')

    @property
    def failed(self):
        return [i for i in self.items if i['status'] == 'fail']


def expected_images(manifest):
    comps = manifest['components']
    expected = {
        'postgres': {'postgres': comps['database']}, 'login': {'login': comps['runtime']},
        'glaciar': {'glaciar': comps['runtime']}, 'dash': {'dash': comps['runtime']},
        'exporter': {'exporter': comps['runtime']},
        'web': {'web': comps['web'], 'socket-proxy': comps['runtime']},
    }
    if 'bots' in comps:
        expected['bots'] = {'bots': comps['bots']}
    return expected


def _node_image_aliases(cfg):
    """Map (node_name, repo_digest) -> set of all repo names/digests for that exact image on the node.

    When an identical image is migrated from one registry to another, containerd keeps one image
    entry with multiple RepoDigests and kubelet may report the older registry's digest in imageID.
    """
    nodes = json.loads(kubectl(cfg, 'get', 'nodes', '-o', 'json').stdout).get('items', [])
    aliases = {}
    for node in nodes:
        node_name = node.get('metadata', {}).get('name', '')
        for image in node.get('status', {}).get('images', []):
            names = frozenset(image.get('names', ()))
            for name in names:
                if '@sha256:' in name:
                    aliases[(node_name, name)] = names
                    aliases[('', name)] = names
    return aliases


def _image_matches_digest(pod, status, want, node_aliases):
    digest = status.get('imageID', '').split('@')[-1]
    if digest == want['digest']:
        return True
    image_id = status.get('imageID', '').removeprefix('docker-pullable://')
    spec_image = next(
        (c.get('image', '') for c in pod.get('spec', {}).get('containers', ()) if c.get('name') == status['name']),
        '',
    )
    repo = (spec_image or status.get('image', '')).rsplit(':', 1)[0]
    if not image_id or not repo:
        return False
    node_name = pod.get('spec', {}).get('nodeName', '')
    names = node_aliases.get((node_name, image_id)) or node_aliases.get(('', image_id), ())
    return f'{repo}@{want["digest"]}' in names


def check_images(cfg, manifest):
    pods = json.loads(kubectl(cfg, '-n', NAMESPACE, 'get', 'pods', '-o', 'json').stdout)['items']
    expected = expected_images(manifest)
    if any(p['metadata'].get('labels', {}).get('app') == 'puffle' for p in pods):
        expected['puffle'] = {'puffle': manifest['components']['runtime']}
    node_aliases = None
    seen = set()
    for pod in pods:
        # A rolling update leaves the replaced pod Terminating (still Ready, old image) for its grace
        # period after `rollout status` returns; it is on its way out, not part of the running release.
        if pod['metadata'].get('deletionTimestamp'):
            continue
        app = pod['metadata'].get('labels', {}).get('app')
        if app not in expected:
            continue
        for status in pod['status'].get('containerStatuses', []):
            want = expected[app].get(status['name'])
            if not want:
                continue
            tag = status['image'].rsplit(':', 1)[-1]
            if tag != want['tag']:
                raise RuntimeError(f'{app}/{status["name"]} runs tag {tag}, expected {want["tag"]}')
            if want.get('digest'):
                if status.get('imageID', '').split('@')[-1] != want['digest']:
                    if node_aliases is None:
                        node_aliases = _node_image_aliases(cfg)
                    if not _image_matches_digest(pod, status, want, node_aliases):
                        raise RuntimeError(f'{app}/{status["name"]} runs an image whose digest differs from the release manifest')
            if not status.get('ready'):
                raise RuntimeError(f'{app}/{status["name"]} is not ready')
            seen.add((app, status['name']))
    missing = {(a, c) for a, cs in expected.items() for c in cs} - seen
    if missing:
        raise RuntimeError('containers not found: ' + ', '.join(f'{a}/{c}' for a, c in sorted(missing)))
    return f'{len(seen)} containers match the manifest tags and digests'


# Public dialog feed contract (containers/runtime/dialog_feed.py, docs/dialogos-publicos.md).
DIALOG_PUBLIC_FIELDS = {'ts', 'room_id', 'speaker', 'kind', 'target_kind', 'target', 'text', 'source',
                        'scene_id', 'invite_id', 'reason', 'dest_room_id'}
DIALOG_FORBIDDEN_FIELDS = {'human_text', 'player', 'player_id'}


def _json_keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _json_keys(value)
    elif isinstance(node, list):
        for value in node:
            yield from _json_keys(value)


def check_dialog_feed_document(document, switch_on):
    """The live feed must match the switch and carry only allow-listed event keys. Never prints values."""
    if not isinstance(document, dict) or not isinstance(document.get('enabled'), bool) \
            or not isinstance(document.get('events'), list):
        raise RuntimeError('dialog feed has an unexpected shape')
    leaked = DIALOG_FORBIDDEN_FIELDS & set(_json_keys(document))
    if leaked:
        raise RuntimeError('dialog feed exposes forbidden keys: ' + ', '.join(sorted(leaked)))
    for event in document['events']:
        if not isinstance(event, dict) or set(event) != DIALOG_PUBLIC_FIELDS:
            raise RuntimeError('dialog feed event keys differ from the public allow-list')
    if document['enabled'] is not switch_on:
        raise RuntimeError(f'dialog feed reports enabled={document["enabled"]}, the switch ConfigMap says {switch_on}')
    if not switch_on and document['events']:
        raise RuntimeError('dialog feed returns events while the switch is off')
    state = 'on' if switch_on else 'off'
    return f'/dialog/feed.json answers through web; switch {state}; {len(document["events"])} events, allow-listed keys only'


def exec_in_dash(cfg, script, *argv, timeout=180):
    return run(['kubectl', '--kubeconfig', cfg['CP_KUBECONFIG'], '--context', 'default', '-n', NAMESPACE, 'exec', '-i',
                'deploy/dash', '--', 'python', '-'] + list(argv), input_text=script, timeout=timeout, quiet=True)


def prometheus_query(cfg, query):
    path = '/api/v1/namespaces/monitoring-lab/services/prometheus:80/proxy/api/v1/query'
    out = kubectl(cfg, 'get', '--raw', path + '?query=' + re.sub(r'([^A-Za-z0-9_])', lambda m: '%%%02X' % ord(m.group(1)), query),
                  timeout=30)
    return json.loads(out.stdout)['data']['result']


def cmd_verify(args):
    cfg = lablib.load_config('plan')
    ws = workspace(create=False)
    manifest = json.loads(Path(args.manifest).read_text())
    print(tunnel(ws, 'start').stdout.strip())
    checks = Checks()
    host = cfg['CP_PUBLIC_HOSTNAME']

    def rollout():
        targets = list(ROLLOUTS)
        if kubectl(cfg, '-n', NAMESPACE, 'get', 'deployment', 'puffle', '-o', 'name', check=False).returncode == 0:
            targets.append(('deployment', 'puffle'))
        if 'bots' in manifest['components']:
            targets.append(('deployment', 'bots'))
        if kubectl(cfg, '-n', NAMESPACE, 'get', 'deployment', 'cloudflared', '-o', 'name', check=False).returncode == 0:
            targets.append(('deployment', 'cloudflared'))
        for kind, name in targets:
            kubectl(cfg, '-n', NAMESPACE, 'rollout', 'status', f'{kind}/{name}', '--timeout=300s', timeout=330)
        return f'{len(targets)} workloads rolled out'

    def pods_ready():
        kubectl(cfg, '-n', NAMESPACE, 'wait', '--for=condition=Ready', 'pod', '--all', '--timeout=120s', timeout=150)
        restarts = {}
        for pod in json.loads(kubectl(cfg, '-n', NAMESPACE, 'get', 'pods', '-o', 'json').stdout)['items']:
            restarts[pod['metadata']['name']] = sum(c.get('restartCount', 0) for c in pod['status'].get('containerStatuses', []))
        evidence(ws, 'pod-restarts.json', restarts)
        return f'all pods Ready; restart counts recorded for {len(restarts)} pods'

    def http():
        script = ('import sys,urllib.request\nfor path,needle in (("/healthz","ok"),("/","<"),("/servers.xml","id=\\"3101\\"")):\n'
                  ' r=urllib.request.urlopen("http://web:8080"+path,timeout=10)\n assert r.status==200,path\n'
                  ' assert needle in r.read().decode(),path\nprint("ok")\n')
        exec_in_dash(cfg, script)
        return 'web answers /healthz, / and /servers.xml with the expected content'

    def websocket():
        probe = (ROOT / 'scripts/ws_probe.py').read_text()
        exec_in_dash(cfg, probe, '--url', 'ws://web:8080/socket/login', '--origin', f'https://{host}')
        exec_in_dash(cfg, probe, '--url', 'ws://web:8080/socket/login', '--origin', 'https://not-allowed.invalid', '--expect-reject')
        return 'proxy accepts the public origin and refuses an unknown one'

    def puffle():
        exists = kubectl(cfg, '-n', NAMESPACE, 'get', 'deployment', 'puffle', '-o', 'name', check=False)
        if exists.returncode != 0:
            raise RuntimeError('Puffle deployment is missing')
        script = ('import json,urllib.request,hashlib\n'
                  'base="http://web:8080"\n'
                  'data=json.load(urllib.request.urlopen(base+"/puffle/build.json",timeout=10))\n'
                  'for path,key in (("/media/play/v2/client/engine.swf","engine.swf"),("/media/play/v2/client/login.swf","login.swf"),\n'
                  '                 ("/media/play/v2/client/create.swf","create.swf"),\n'
                  '                 ("/media/play/v2/client/shell.swf","shell.swf"),\n'
                  '                 ("/puffle/companion.zip","companion.zip")):\n'
                  ' raw=urllib.request.urlopen(base+path,timeout=10).read()\n'
                  ' assert hashlib.sha256(raw).hexdigest()==data[key],"puffle artifact hash mismatch"\n'
                  'print("puffle artifacts match")\n')
        exec_in_dash(cfg, script)
        health = ('import json,urllib.request; '
                  'd=json.load(urllib.request.urlopen("http://127.0.0.1:9103/healthz",timeout=10)); '
                  f'assert d["ok"] is True and d["enabled"] is {(cfg["CP_PUFFLE_ENABLED"] == "true")!r}')
        kubectl(cfg, '-n', NAMESPACE, 'exec', 'deploy/puffle', '--', 'python', '-c', health)
        return 'puffle artifact hashes and active capability match'

    def journey():
        out = exec_in_dash(cfg, (ROOT / 'scripts/game-smoke.py').read_text(), '--dash-url', 'http://web:8080', timeout=240)
        return out.stdout.strip().splitlines()[-1]

    def prometheus():
        deadline = time.time() + 180
        while True:
            result = prometheus_query(cfg, 'clubpenguin_redis_up')
            if result and all(float(r['value'][1]) == 1.0 for r in result):
                break
            if time.time() > deadline:
                raise RuntimeError('clubpenguin_redis_up is not 1 after 180s')
            time.sleep(15)
        firing = prometheus_query(cfg, 'ALERTS{alertstate="firing"}')
        names = sorted({r['metric'].get('alertname', '?') for r in firing})
        if names:
            raise RuntimeError('alerts firing: ' + ', '.join(names))
        return 'redis_up=1 and no alert firing'

    def web_has_dialog_feed():
        web = json.loads(kubectl(cfg, '-n', NAMESPACE, 'get', 'deployment', 'web', '-o', 'json').stdout)
        return any(c['name'] == 'dialog-feed' for c in web['spec']['template']['spec']['containers'])

    def dialog_feed():
        switch = kubectl(cfg, '-n', NAMESPACE, 'get', 'configmap', 'bots-dialog-log',
                         '-o', 'jsonpath={.data.enabled}').stdout.strip().lower() == 'true'
        script = ('import sys,urllib.request\n'
                  'r=urllib.request.urlopen("http://web:8080/dialog/feed.json",timeout=10)\n'
                  'assert r.status==200 and r.headers.get("Cache-Control")=="no-store"\n'
                  'sys.stdout.write(r.read().decode())\n')
        return check_dialog_feed_document(json.loads(exec_in_dash(cfg, script).stdout), switch)

    def public_edge():
        import urllib.request
        request = urllib.request.Request(f'https://{host}/healthz', headers={'User-Agent': 'clubpenguin-lab-probe/1'})
        with urllib.request.urlopen(request, timeout=20) as response:
            if response.status != 200:
                raise RuntimeError(f'HTTP {response.status}')
        run([sys.executable, str(ROOT / 'scripts/ws_probe.py'), '--url', f'wss://{host}/socket/login',
             '--origin', f'https://{host}'], timeout=40, quiet=True)
        return 'public /healthz is 200 and the public WebSocket reaches the login server'

    checks.run('rollout', rollout)
    checks.run('pods-ready', pods_ready)
    checks.run('image-tags-and-digests', lambda: check_images(cfg, manifest))
    checks.run('http-through-web', http)
    checks.run('websocket-proxy', websocket)
    if manifest.get('features', {}).get('puffle') is True:
        checks.run('puffle-artifacts-and-service', puffle)
    if web_has_dialog_feed():
        checks.run('dialog-feed', dialog_feed)
    if not args.skip_game_journey:
        checks.run('game-journey', journey)
    checks.run('prometheus-signals', prometheus, blocking=args.require_prometheus)
    if not args.skip_public:
        checks.run('public-edge', public_edge, blocking=args.require_public)
    evidence(ws, 'verify.json', {'checks': checks.items, 'created_utc': time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())})
    if checks.failed:
        lablib.log_issue('error', 'Verification failed: ' + ', '.join(c['name'] for c in checks.failed))
        collect_diagnostics(cfg, ws)
        raise SystemExit(1)
    warns = [c['name'] for c in checks.items if c['status'] == 'warn']
    if warns:
        lablib.log_issue('warning', 'Non-blocking checks failed: ' + ', '.join(warns))


def collect_diagnostics(cfg, ws):
    """Pod status and events only: no logs and no Secret data."""
    try:
        pods = kubectl(cfg, '-n', NAMESPACE, 'get', 'pods', '-o', 'wide', check=False).stdout
        events = kubectl(cfg, '-n', NAMESPACE, 'get', 'events', '--sort-by=.lastTimestamp', check=False).stdout
        lablib.write_private(ws.sub('evidence') / 'diagnostics.txt',
                             lablib.redact(pods + '\n' + '\n'.join(events.splitlines()[-40:])) + '\n')
    except SystemExit:
        pass


# --- record / evidence / cleanup ----------------------------------------------

def cmd_record(args):
    cfg = lablib.load_config()
    data = json.loads(Path(args.manifest).read_text())
    data['recorded_utc'] = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    data['kind'] = 'rollback' if args.rollback else 'release'
    data['run'] = dict(data.get('run') or {}, recorded_by_build=os.environ.get('BUILD_BUILDID', 'local'))
    name = release.record_manifest(data, cfg)
    print(f'Release manifest saved privately as {name}')


def cmd_evidence(args):
    ws = workspace(create=False)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    problems = []
    for source in sorted(ws.sub('evidence').glob('*')) + [Path(p) for p in args.extra]:
        if not source.is_file() or source.suffix not in ('.json', '.txt', '.md'):
            continue
        text = source.read_text()
        if any(pattern.search(text) for pattern in lablib.SECRET_PATTERNS[:1] + lablib.SECRET_PATTERNS[2:]):
            problems.append(source.name)
            continue
        shutil.copyfile(source, out / source.name)
    if problems:
        shutil.rmtree(out, ignore_errors=True)
        fail('Evidence looks sensitive and was not published: ' + ', '.join(problems))
    print('Evidence files:', ', '.join(sorted(p.name for p in out.iterdir())) or 'none')


def cmd_cleanup(args):
    ws = workspace(create=False)
    if ws.path.exists():
        print(tunnel(ws, 'stop').stdout.strip())
    if not args.keep_workspace and ws.remove():
        print(f'Removed private workspace {ws.name}')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('preflight')
    p.add_argument('--rollout', action='store_true', help='check capacity for a gated image rollout')
    p.add_argument('--manifest', help='release manifest; lowers the free-space margin when the web image is unchanged')
    p.set_defaults(func=cmd_preflight)
    p = sub.add_parser('adopt', help='import the manually created tunnel connector into the state (dry run by default)')
    p.add_argument('--execute', action='store_true')
    p.set_defaults(func=cmd_adopt)
    p = sub.add_parser('plan')
    p.add_argument('--manifest', required=True, help='release manifest with the image tags to deploy')
    p.add_argument('--expect', choices=plan_gate.EXPECTATIONS, help='fail unless the plan only changes images (rollback)')
    p.add_argument('--allow-destructive', default='', help='exact addresses allowed to be deleted/replaced')
    p.add_argument('--target', action='append', default=[],
                   help='limit the plan to this address (repeatable); for shipping one change while the live '
                        'cluster still has hand-made settings that Terraform does not describe yet')
    p.set_defaults(func=cmd_plan)
    p = sub.add_parser('apply')
    p.add_argument('--expect-sha256', required=True, help='hash of the reviewed plan')
    p.add_argument('--backup', choices=['auto', 'always', 'never'], default='auto')
    p.add_argument('--expect', choices=plan_gate.EXPECTATIONS)
    p.set_defaults(func=cmd_apply)
    p = sub.add_parser('verify')
    p.add_argument('--manifest', required=True)
    p.add_argument('--skip-public', action='store_true')
    p.add_argument('--skip-game-journey', action='store_true', help='do not register disposable accounts in the lab')
    p.add_argument('--require-public', action='store_true')
    p.add_argument('--require-prometheus', action='store_true')
    p.set_defaults(func=cmd_verify)
    p = sub.add_parser('record')
    p.add_argument('--manifest', required=True)
    p.add_argument('--rollback', action='store_true', help='mark the entry as a rollback to an older release')
    p.set_defaults(func=cmd_record)
    p = sub.add_parser('evidence')
    p.add_argument('--out', required=True)
    p.add_argument('--extra', nargs='*', default=[])
    p.set_defaults(func=cmd_evidence)
    p = sub.add_parser('cleanup')
    p.add_argument('--keep-workspace', action='store_true', help='close the tunnel only')
    p.set_defaults(func=cmd_cleanup)
    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
