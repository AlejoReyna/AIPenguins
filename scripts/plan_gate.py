#!/usr/bin/env python3
"""Summarize and gate a Terraform plan without ever printing attribute values.

Input is `terraform show -json <plan>` (read from a file or stdin). Output is a
sanitized summary: resource addresses, actions and the *paths* of attributes that
change. The only values shown are image tags, which are not secret. Secrets that
a plan may contain (passwords, Secret data) are never copied.

The gate answers four questions before anything is applied:

  1. Is the scope the lab's own (known resource types, lab namespaces only)?
  2. Does it destroy or replace something that holds data or the public tunnel?
  3. Would it create the Cloudflare connector/policy that already exist live but
     are not in the state (they must be imported, never recreated or deleted)?
  4. Does it touch data-bearing resources, so a verified backup must come first?

Exit status: 0 allowed, 2 blocked.
"""
import argparse
import json
import re
import sys
from pathlib import Path

EXPECTATIONS = ('images-only', 'registry-migration')

LAB_NAMESPACES = {'clubpenguin', 'monitoring-lab'}
KNOWN_TYPES = {
    'kubernetes_namespace_v1', 'kubernetes_secret_v1', 'kubernetes_persistent_volume_claim_v1',
    'kubernetes_stateful_set_v1', 'kubernetes_service_v1', 'kubernetes_deployment_v1',
    'kubernetes_network_policy_v1', 'kubernetes_config_map_v1', 'helm_release', 'random_password', 'random_id',
}
# Delete/replace of these needs an explicit --allow-destructive naming the address.
PROTECTED = [
    r'^kubernetes_namespace_v1\.', r'^kubernetes_persistent_volume_claim_v1\.', r'^kubernetes_stateful_set_v1\.',
    r'^random_password\.', r'^kubernetes_secret_v1\.(postgres|grafana|registry)\b', r'^helm_release\.',
    r'^random_id\.puffle_host_key\b', r'^kubernetes_secret_v1\.puffle_host_key\b',
    r'^kubernetes_deployment_v1\.cloudflared\b', r'^kubernetes_network_policy_v1\.web_from_cloudflared\b',
]
# Changes to these can alter or endanger stored data: take a verified backup first.
DATA_RESOURCES = [
    r'^kubernetes_stateful_set_v1\.postgres\b', r'^kubernetes_persistent_volume_claim_v1\.postgres\b',
    r'^kubernetes_secret_v1\.postgres\b', r'^random_password\.postgres\b',
    r'^kubernetes_deployment_v1\.runtime\["(login|glaciar|dash)"\]',
]
CLOUDFLARED = {
    'kubernetes_deployment_v1.cloudflared[0]': ('deployment', 'cloudflared', 'clubpenguin/cloudflared'),
    'kubernetes_network_policy_v1.web_from_cloudflared[0]': ('networkpolicy', 'web-from-cloudflared',
                                                              'clubpenguin/web-from-cloudflared'),
    # Hand-applied before PR #91 declared them; same rule: import, never recreate.
    'kubernetes_network_policy_v1.postgres_ingress[0]': ('networkpolicy', 'postgres-ingress', 'clubpenguin/postgres-ingress'),
    'kubernetes_network_policy_v1.redis_ingress[0]': ('networkpolicy', 'redis-ingress', 'clubpenguin/redis-ingress'),
}
KIND = {('create',): 'create', ('update',): 'update', ('delete',): 'delete', ('read',): 'read', ('no-op',): 'no-op',
        ('delete', 'create'): 'replace', ('create', 'delete'): 'replace'}

# One-time adoption of the live ConfigMaps installed before PR #83. Each pair is independent:
# a later plan may only carry the imports that are still missing, so the gate accepts any subset
# of these state-only steps instead of requiring the whole original batch again.
LIVE_ADOPTIONS = {
    'kubernetes_config_map_v1.bots_cast_live[0]': 'clubpenguin/bots-cast-party-on-demand',
    'kubernetes_config_map_v1.web_cache_startup_v3[0]': 'clubpenguin/web-cache-startup-v3',
}
LIVE_PREVIOUS = {
    'kubernetes_config_map_v1.bots_cast[0]': 'clubpenguin/bots-cast',
    'kubernetes_config_map_v1.web_cache_startup[0]': 'clubpenguin/web-cache-startup-v2',
}
# Old address that is forgotten and the new address that is imported for the same adoption.
# Either both state-only steps appear in the plan or neither does.
LIVE_PAIRS = (
    ('kubernetes_config_map_v1.bots_cast[0]', 'kubernetes_config_map_v1.bots_cast_live[0]'),
    ('kubernetes_config_map_v1.web_cache_startup[0]', 'kubernetes_config_map_v1.web_cache_startup_v3[0]'),
)
BOTS_DEPLOYMENT = 'kubernetes_deployment_v1.bots[0]'
CAST_CONFIG_MAP = 'kubernetes_config_map_v1.bots_cast_live[0]'
CAST_CARD_PATH = re.compile(r'data\.[A-Za-z0-9_-]+\.json')
CAST_CHECKSUM_PATH = 'spec[0].template[0].metadata[0].annotations.checksum/cast'
CAST_CHECKSUM_CHANGE = (
    '001bb7e7be3759dd1f32f2cdd911ab568f1c72ec64c1edc5cebca0ef4b01de46',
    '6eb8b6d11e3e2d448b8131fa809c168fd0b3965c8e303d8fc422e00d675ec66f',
)


def matches(patterns, address):
    return any(re.search(pattern, address) for pattern in patterns)


def diff_paths(before, after, unknown=None, prefix='', limit=40):
    """Attribute paths that differ. Values are intentionally not returned."""
    paths = []

    def walk(b, a, u, path):
        if len(paths) >= limit:
            return
        if u is True:
            paths.append(path)
        elif isinstance(b, dict) and isinstance(a, dict):
            for key in sorted(set(b) | set(a)):
                walk(b.get(key), a.get(key), (u or {}).get(key) if isinstance(u, dict) else None,
                     f'{path}.{key}' if path else key)
        elif isinstance(b, list) and isinstance(a, list) and len(b) == len(a):
            for index, (x, y) in enumerate(zip(b, a)):
                walk(x, y, (u or [None] * len(a))[index] if isinstance(u, list) else None, f'{path}[{index}]')
        elif b != a:
            paths.append(path)

    walk(before, after, unknown, prefix)
    return paths


def image_changes(before, after, paths):
    """Return {path: (old_tag, new_tag)} for image attributes only (tags are not secret)."""
    def lookup(document, path):
        node = document
        for part in re.findall(r'[^.\[\]]+', path):
            if isinstance(node, list):
                node = node[int(part)]
            else:
                node = node[part]
        return node

    result = {}
    for path in paths:
        if path.endswith('.image'):
            try:
                old, new = lookup(before, path), lookup(after, path)
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            tag = lambda value: str(value).rsplit(':', 1)[-1] if isinstance(value, str) and ':' in value else '?'  # noqa: E731
            result[path] = (tag(old), tag(new))
    return result


def added_play_url(before, after, public_hostname):
    """Recognize the already-reviewed PLAY_URL addition without exposing env values."""
    if not public_hostname:
        return False
    try:
        old = before['spec'][0]['template'][0]['spec'][0]['container'][0]['env']
        new = after['spec'][0]['template'][0]['spec'][0]['container'][0]['env']
    except (KeyError, IndexError, TypeError):
        return False
    play_urls = [item for item in new if item.get('name') == 'PLAY_URL']
    return (len(play_urls) == 1 and play_urls[0].get('value') == f'https://{public_hostname}'
            and not play_urls[0].get('value_from')
            and [item for item in new if item.get('name') != 'PLAY_URL'] == old)


MAIL_ENV = {'LAB_SMTP_HOST': 'host', 'LAB_SMTP_PASSWORD': 'password', 'LAB_SMTP_USER': 'username'}
DASH_DEPLOYMENT = 'kubernetes_deployment_v1.runtime["dash"]'


def added_mail_env(address, before, after):
    """Recognize dash gaining exactly the reviewed references to the ses-smtp Secret, and nothing else."""
    if address != DASH_DEPLOYMENT:
        return False
    try:
        old = before['spec'][0]['template'][0]['spec'][0]['container'][0]['env']
        new = after['spec'][0]['template'][0]['spec'][0]['container'][0]['env']
        added = [item for item in new if item.get('name') in MAIL_ENV]
        if len(added) != len(MAIL_ENV) or [item for item in new if item.get('name') not in MAIL_ENV] != old:
            return False
        found = {}
        for item in added:
            source, = item['value_from']
            ref, = source['secret_key_ref']
            if item.get('value') or any(value for name, value in source.items() if name != 'secret_key_ref'):
                return False
            if ref['name'] != 'ses-smtp' or ref.get('optional') is not True:
                return False
            found[item['name']] = ref['key']
        return found == MAIL_ENV
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def only_cast_cards(address, kind, before, after, unknown):
    """Recognize an update that changes nothing but persona cards (data.<name>.json).

    The party launcher shares this ConfigMap but it is code that runs in the pod, so it does not
    count as a card. diff_paths stops at its limit; compare every path here, or a long list of
    cards could hide another change.
    """
    if address != CAST_CONFIG_MAP or kind != 'update':
        return False
    paths = diff_paths(before, after, unknown, limit=sys.maxsize)
    return bool(paths) and all(CAST_CARD_PATH.fullmatch(path) for path in paths)


def live_migration_step(address, kind, before, after, importing):
    """Identify exact state-only operations and the reviewed cast rollout."""
    if kind in ('import', 'forget'):
        document = after if kind == 'import' else before
        metadata = (document.get('metadata') or [{}])[0]
        object_id = f"{metadata.get('namespace')}/{metadata.get('name')}"
        if kind == 'import':
            return importing.get('id') == object_id == LIVE_ADOPTIONS.get(address)
        return LIVE_PREVIOUS.get(address) == object_id
    if address == BOTS_DEPLOYMENT and kind == 'update' and not importing:
        try:
            checksums = tuple(doc['spec'][0]['template'][0]['metadata'][0]['annotations']['checksum/cast']
                              for doc in (before, after))
        except (KeyError, IndexError, TypeError):
            return False
        return checksums == CAST_CHECKSUM_CHANGE
    return False


def summarize(plan, public_hostname=None):
    changes = []
    for resource in plan.get('resource_changes', []):
        change = resource['change']
        kind = KIND.get(tuple(change['actions']), '+'.join(change['actions']))
        importing = change.get('importing') or {}
        if importing:
            kind = 'import' if kind == 'no-op' else f'import+{kind}'
        if kind in ('no-op', 'read'):
            continue
        before, after = change.get('before') or {}, change.get('after') or {}
        paths = diff_paths(before, after, change.get('after_unknown')) if kind in ('update', 'import+update') else []
        namespace = None
        for document in (after, before):
            meta = (document.get('metadata') or [{}]) if isinstance(document.get('metadata'), list) else [{}]
            if meta and isinstance(meta[0], dict) and meta[0].get('namespace'):
                namespace = meta[0]['namespace']
                break
        changes.append({
            'address': resource['address'], 'type': resource['type'], 'kind': kind, 'paths': paths,
            'images': {p: list(v) for p, v in image_changes(before, after, paths).items()} if kind == 'update' else {},
            'namespace': namespace,
            'adds_play_url': resource['address'].startswith('kubernetes_deployment_v1.runtime[')
            and added_play_url(before, after, public_hostname),
            'adds_mail_env': kind == 'update' and added_mail_env(resource['address'], before, after),
            'live_migration_step': live_migration_step(resource['address'], kind, before, after, importing),
            'only_cast_cards': only_cast_cards(resource['address'], kind, before, after, change.get('after_unknown')),
            'restarts': kind in ('update', 'import+update') and any(p.startswith('spec[0].template') for p in paths),
        })
    return changes


def classify(changes, live=None, allow_destructive=(), expect=None):
    """Apply the lab's policy. ``live`` maps 'kind/name' presence checks from the cluster."""
    allow = set(allow_destructive)
    blocked, notes, backup_reasons, adoption = [], [], [], []
    for item in changes:
        address, kind = item['address'], item['kind'].removeprefix('import+')
        if item['type'] not in KNOWN_TYPES:
            blocked.append(f'{address}: resource type outside the lab scope')
        if item['namespace'] and item['namespace'] not in LAB_NAMESPACES:
            blocked.append(f'{address}: namespace outside the lab ({item["namespace"]})')
        if kind in ('delete', 'replace') and matches(PROTECTED, address) and address not in allow:
            blocked.append(f'{address}: {kind} of a protected resource (data, credentials or the public tunnel); '
                           'pass --allow-destructive with this exact address only after a verified backup and review')
        if address in CLOUDFLARED and kind == 'create':
            resource, name, ident = CLOUDFLARED[address]
            if live is not None and live.get(f'{resource}/{name}'):
                adoption.append(address)
                blocked.append(f'{address}: exists in the cluster but not in the Terraform state; import it '
                               f'(terraform import \'{address}\' {ident}) instead of recreating it')
        substantive = kind in ('create', 'delete', 'replace') or any(not p.startswith('metadata') for p in item['paths'])
        if matches(DATA_RESOURCES, address) and substantive:
            backup_reasons.append(f'{address} ({kind})')
        if item['restarts']:
            notes.append(f'{address} will restart its pods')
    if expect in EXPECTATIONS:
        adoption_steps = {item['address'] for item in changes
                          if item['kind'] in ('import', 'forget') and item.get('live_migration_step')}
        pairs_complete = all((old in adoption_steps) == (new in adoption_steps) for old, new in LIVE_PAIRS)
        adopting_live = (expect == 'images-only' and bool(adoption_steps) and pairs_complete
                         and adoption_steps <= {*LIVE_ADOPTIONS, *LIVE_PREVIOUS})
        if adopting_live:
            notes.append('Adopting existing ConfigMaps and retaining superseded ConfigMaps on the cluster.')
        # Persona cards are release content like the images: reviewed in the PR and loaded by the
        # bot tests. They ship with their checksum, which only restarts the bots.
        updating_cards = expect == 'images-only' and any(item.get('only_cast_cards') for item in changes)
        if updating_cards:
            notes.append('Updating the penguins\' persona cards.')
        for item in changes:
            paths = item['paths']
            if adopting_live and item.get('live_migration_step'):
                if item['address'] in adoption_steps:
                    continue
                if item['address'] == BOTS_DEPLOYMENT:
                    paths = [p for p in paths if p != CAST_CHECKSUM_PATH]
                    if not paths:
                        continue
            if updating_cards:
                if item.get('only_cast_cards'):
                    continue
                if item['address'] == BOTS_DEPLOYMENT and item['kind'] == 'update':
                    paths = [p for p in paths if p != CAST_CHECKSUM_PATH]
                    if not paths:
                        continue
            if expect == 'images-only' and item.get('adds_mail_env'):
                paths = [p for p in paths if p != 'spec[0].template[0].spec[0].container[0].env']
                if not paths:
                    continue
            web_deadline = item['address'] == 'kubernetes_deployment_v1.web[0]'
            only_images = (item['kind'] == 'update' and paths and all(
                p.endswith('.image') or (web_deadline and p.endswith('.progress_deadline_seconds'))
                for p in paths))
            release_info = item['address'].startswith('kubernetes_config_map_v1.release')
            if expect == 'registry-migration' and item['namespace'] == 'clubpenguin' and item['kind'] == 'update':
                if (item['address'] == 'kubernetes_secret_v1.registry[0]'
                        and paths == ['data..dockerconfigjson']):
                    continue
                if item.get('adds_play_url') and paths and all(
                        p.endswith('.image') or p == 'spec[0].template[0].spec[0].container[0].env' for p in paths):
                    continue
            if not (only_images or release_info):
                blocked.append(f'{item["address"]}: unexpected change for {expect}')
    return {'blocked': blocked, 'notes': notes, 'backup_required': bool(backup_reasons),
            'backup_reasons': backup_reasons, 'adoption_required': adoption}


def render(changes, verdict):
    lines = []
    symbols = {'create': '+', 'update': '~', 'delete': '-', 'replace': '-/+', 'import': '→', 'forget': '↛'}
    for item in changes:
        lines.append(f'{symbols.get(item["kind"], "?"):>3} {item["address"]}  [{item["kind"]}]')
        for old, new in item['images'].values():
            lines.append(f'      image {old} -> {new}')
        others = [p for p in item['paths'] if not p.endswith('.image')]
        if others:
            lines.append('      changed: ' + ', '.join(others[:6]) + (' …' if len(others) > 6 else ''))
    if not changes:
        lines.append('No changes.')
    lines.append('')
    lines.append(f'Backup before apply: {"REQUIRED" if verdict["backup_required"] else "not required"}')
    for reason in verdict['backup_reasons']:
        lines.append(f'  - {reason}')
    for note in verdict['notes']:
        lines.append(f'Note: {note}')
    for problem in verdict['blocked']:
        lines.append(f'BLOCKED: {problem}')
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--plan', required=True, help='terraform show -json output ("-" for stdin)')
    parser.add_argument('--live', help='JSON like {"deployment/cloudflared": true}')
    parser.add_argument('--allow-destructive', default='', help='comma-separated exact addresses')
    parser.add_argument('--expect', choices=EXPECTATIONS)
    parser.add_argument('--out', help='write the sanitized summary JSON here')
    args = parser.parse_args()
    plan = json.load(sys.stdin) if args.plan == '-' else json.loads(Path(args.plan).read_text())
    live = json.loads(Path(args.live).read_text()) if args.live else None
    changes = summarize(plan)
    verdict = classify(changes, live, [a for a in args.allow_destructive.split(',') if a], args.expect)
    summary = {'changes': changes, 'verdict': verdict, 'has_changes': bool(changes)}
    print(render(changes, verdict))
    if args.out:
        Path(args.out).write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n')
    raise SystemExit(2 if verdict['blocked'] else 0)


if __name__ == '__main__':
    main()
