#!/usr/bin/env python3
"""Provision the five /party guests on the Pi: accounts, party dresses and the bot Secret.

Preview by default (read-only). Only --execute writes, in this order:

  1. private passwords in .local/bots/party-credentials.json (created once, 0600, never overwritten);
  2. register the guest accounts that do not exist yet (normal Dash registration);
  3. dress them with scripts/party-guests.sql (party dress + wig, nicknames Lila, Sol, Mar, Vera, Glam);
  4. log each guest in once to prove the credentials;
  5. back up the live Secret bot-credentials privately, then add the guests to it.

The running bots keep their old Secret until the pod restarts (the party Terraform apply
restarts it). Passwords and Secret contents are never printed. Existing guest accounts are
only reused when their password is already known (private file or live Secret).
"""
import argparse
import base64
import json
import os
import secrets
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot_accounts  # noqa: E402
import lablib  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / 'scripts/party-guests.sql'

# Same accounts as containers/bots/bots/party.py GUESTS and production/lab/party_world.py.
GUESTS = (
    ('fiestalila', 'Lila', 121),
    ('fiestasol', 'Sol', 121),
    ('fiestamar', 'Mar', 801),
    ('fiestaverde', 'Vera', 802),
    ('fiestaglam', 'Glam', 802),
)
NAMES = [name for name, _nick, _room in GUESTS]


def guest_entry(username, nickname, room, password):
    """A legacy (card-less) Secret entry: parked in its room until /party calls it."""
    return {
        'username': username,
        'password': password,
        'nickname': nickname,
        'aliases': [nickname],
        'personality': 'Invitada de la fiesta de la disco; solo aparece en escenas /party.',
        'room': room,
        'stationary': True,
        'anchor': {'x': 380, 'y': 330},
        'music': False,
        'party_guest': True,
    }


def merge_guests(document, entries):
    """Secret document with the guests appended; other bots untouched. Returns (doc, added)."""
    merged = json.loads(json.dumps(document))
    bots = merged.setdefault('bots', [])
    present = {str(b.get('username', '')).lower() for b in bots if isinstance(b, dict)}
    added = [e for e in entries if e['username'] not in present]
    bots.extend(added)
    return merged, [e['username'] for e in added]


def known_passwords(private_doc, secret_doc):
    found = {}
    for doc in (private_doc or {}, secret_doc or {}):
        for bot in doc.get('bots', []):
            name = str(bot.get('username', '')).lower()
            if name in NAMES and bot.get('password'):
                found.setdefault(name, bot['password'])
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--kubeconfig', default='~/.kube/clubpenguin-pi.yaml')
    parser.add_argument('--expected-node', help='default: CP_NODE_NAME from the private configuration')
    parser.add_argument('--private-dir', default=str(ROOT / '.local/bots'),
                        help='ignored private folder for party-credentials.json and Secret backups')
    args = parser.parse_args()
    expected_node = args.expected_node or lablib.load_config()['CP_NODE_NAME']
    private_path = Path(args.private_dir).expanduser() / 'party-credentials.json'

    kubeconfig = str(Path(args.kubeconfig).expanduser())
    config = json.loads(lablib.run(['kubectl', '--kubeconfig', kubeconfig, 'config', 'view', '-o', 'json'],
                                   quiet=True).stdout)
    if (config['current-context'] != 'default' or len(config['clusters']) != 1
            or config['clusters'][0]['cluster']['server'] != 'https://127.0.0.1:16443'):
        lablib.fail('Unexpected Kubernetes destination; use the dedicated Pi tunnel/config.')
    if Path(kubeconfig).stat().st_mode & 0o077:
        lablib.fail('The dedicated kubeconfig must be private.')

    def kube(*argv, stdin=None):
        result = lablib.run(['kubectl', '--kubeconfig', kubeconfig, '--context', 'default',
                             '--request-timeout=15s'] + list(argv), input_text=stdin,
                            quiet=True, timeout=120, check=False)
        if result.returncode:
            safe = [part for part in argv if len(part) < 40]
            lablib.fail('Kubernetes operation failed (%s); output omitted to protect credentials.'
                        % ' '.join(safe[:6]))
        return result.stdout

    nodes = json.loads(kube('get', 'nodes', '-o', 'json'))['items']
    if len(nodes) != 1 or nodes[0]['metadata']['name'] != expected_node:
        lablib.fail('Unexpected node identity; no changes made.')

    def psql(sql, stdin=None):
        command = ['-n', 'clubpenguin', 'exec'] + (['-i'] if stdin is not None else []) + [
            'postgres-0', '--', 'psql', '-U', 'houdini', '-d', 'houdini', '-At', '-v', 'ON_ERROR_STOP=1']
        return kube(*(command + (['-c', sql] if sql else [])), stdin=stdin)

    quoted = ','.join("'" + name + "'" for name in NAMES)  # fixed constants, not input

    def inventory():
        raw = psql("SELECT COALESCE(json_agg(json_build_object('username',username,'nickname',nickname,"
                   "'active',active,'approval_es',approval_es,'moderator',moderator,"
                   "'stealth_moderator',stealth_moderator,'body',body,'head',head)), '[]'::json) "
                   'FROM penguin WHERE username IN (' + quoted + ');')
        return {row['username']: row for row in json.loads(raw)}

    raw_secret = json.loads(kube('-n', 'clubpenguin', 'get', 'secret', 'bot-credentials', '-o', 'json'))
    encoded = raw_secret.get('data', {}).get('config.json')
    if not encoded:
        lablib.fail('Secret bot-credentials has no config.json; refusing to guess its format.')
    secret_doc = json.loads(base64.b64decode(encoded))
    if not isinstance(secret_doc, dict) or not isinstance(secret_doc.get('bots'), list):
        lablib.fail('Secret bot-credentials does not hold a {"bots": [...]} document.')

    private_doc = None
    if private_path.exists():
        if private_path.is_symlink() or private_path.stat().st_uid != os.getuid() or private_path.stat().st_mode & 0o077:
            lablib.fail(f'{private_path} must be a private (0600) regular file.')
        private_doc = json.loads(private_path.read_text())

    existing = inventory()
    for row in existing.values():
        if row['moderator'] or row['stealth_moderator'] or not row['active']:
            lablib.fail('A guest account is privileged or inactive; no changes made.')
    passwords = known_passwords(private_doc, secret_doc)
    orphans = sorted(set(existing) - set(passwords))
    if orphans:
        lablib.fail(f'Guest accounts exist without a known password: {orphans}; no reset or adoption performed.')
    in_secret = sorted({str(b.get('username', '')).lower() for b in secret_doc['bots']} & set(NAMES))
    missing = [name for name in NAMES if name not in existing]

    print(f'Guests: {len(existing)} of 5 accounts exist, {len(missing)} to register; '
          f'{len(in_secret)} already in Secret bot-credentials ({len(secret_doc["bots"])} bots now).')
    for name in NAMES:
        row = existing.get(name)
        print(f'  {name:12} ' + ('missing' if row is None else
                                 f'nickname={row["nickname"]} body={row["body"]} head={row["head"]} '
                                 f'approval_es={row["approval_es"]}'))
    if not args.execute:
        print('Preview only: no account, outfit, Secret or file changed. Add --execute to provision.')
        return

    if in_secret:
        deployment = json.loads(kube('-n', 'clubpenguin', 'get', 'deployment', 'bots', '-o', 'json'))
        if not bot_accounts.deployment_is_stopped(deployment):
            lablib.fail('Some guests are already in the Secret and may be logged in: scale the bots '
                        'Deployment to 0 before re-dressing them.')

    # 1. Private passwords, written before any account exists.
    entries = []
    for name, nick, room in GUESTS:
        entries.append(guest_entry(name, nick, room, passwords.get(name) or secrets.token_urlsafe(16)))
    if private_doc is None:
        private_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as target:
            json.dump({'bots': entries}, target, indent=2, ensure_ascii=False)
    else:
        by_name = {str(b.get('username', '')).lower(): b for b in private_doc.get('bots', [])}
        if any(by_name.get(e['username'], {}).get('password') not in (None, e['password']) for e in entries):
            lablib.fail(f'{private_path} disagrees with the live Secret on a guest password; resolve it by hand.')
        if any(e['username'] not in by_name for e in entries):
            lablib.write_private(private_path, json.dumps({'bots': entries}, indent=2, ensure_ascii=False))

    # 2. Register missing accounts through Dash, as a player would.
    if missing:
        result = kube('-n', 'clubpenguin', 'exec', '-i', 'deploy/dash', '--', 'python', '-c',
                      bot_accounts.registration_program(),
                      stdin=json.dumps({'bots': [e for e in entries if e['username'] in missing]}))
        if json.loads(result)['created'] != len(missing):
            lablib.fail('Registration result did not match the requested accounts.')

    # 3. Party dresses, wigs and visible nicknames.
    psql(None, stdin=SQL.read_text())
    after = inventory()
    if set(after) != set(NAMES) or any(not r['active'] or r['moderator'] or r['stealth_moderator']
                                       for r in after.values()):
        lablib.fail('Guest account checks did not pass; the Secret was not changed.')
    expected_nicks = {name: nick for name, nick, _room in GUESTS}
    if any(after[name]['nickname'] != expected_nicks[name] for name in NAMES):
        lablib.fail('A guest nickname did not take; the Secret was not changed.')
    unapproved = [name for name in NAMES if not after[name]['approval_es']]

    # 4. Prove each password through a normal login.
    authenticated = kube('-n', 'clubpenguin', 'exec', '-i', 'deploy/dash', '--', 'python', '-c',
                         bot_accounts.authentication_program(), stdin=json.dumps({'bots': entries}))
    if json.loads(authenticated)['authenticated'] != len(entries):
        lablib.fail('Guest login verification did not pass; the Secret was not changed.')

    # 5. Back up the live Secret, then add the guests to it.
    merged, added = merge_guests(secret_doc, entries)
    sys.path.insert(0, str(ROOT / 'containers/bots'))
    from bots.config import build_config
    build_config(merged, {'BOTS_CAST_DIR': str(ROOT / 'containers/bots/cast')})  # same shape the pod loads
    if added:
        stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
        backup = private_path.with_name(f'bot-credentials.before-party-{stamp}.json')
        lablib.write_private(backup, json.dumps(secret_doc, indent=2, ensure_ascii=False))
        # The live Secret was last changed with kubectl patch; take ownership (backed up above).
        staged = private_path.with_name('bot-credentials.with-party.json')
        lablib.write_private(staged, json.dumps(merged, indent=2, ensure_ascii=False))
        generated = kube('-n', 'clubpenguin', 'create', 'secret', 'generic', 'bot-credentials',
                         '--from-file=config.json=' + str(staged), '--dry-run=client', '-o', 'json')
        kube('-n', 'clubpenguin', 'apply', '--server-side', '--force-conflicts', '--field-manager=clubpenguin-bots-operator', '-f', '-', stdin=generated)
        staged.unlink()
        print(f'Secret bot-credentials: added {added}; previous version saved privately as {backup.name}.')
    else:
        print('Secret bot-credentials already had the five guests; unchanged.')
    if unapproved:
        print(f'NOTE: Spanish approval flag is off for {unapproved}; their names may show as generic.')
    print('Guests ready (party dresses, nicknames, login verified). The bots pod reads them on its next start.')



if __name__ == '__main__':
    main()
