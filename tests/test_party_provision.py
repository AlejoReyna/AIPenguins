"""Production /party guests: Secret merge and the config the bots pod will load."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'containers/bots'))
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT))

from bots import party  # noqa: E402
from bots.config import build_config  # noqa: E402
from production.lab import party_world  # noqa: E402

_spec = importlib.util.spec_from_file_location('provision_party_guests', ROOT / 'scripts/provision-party-guests.py')
provision = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(provision)

CAST = ROOT / 'containers/bots/cast'


def live_like_secret():
    """Card-matched entries like the Pi's Secret, with placeholder passwords."""
    bots = []
    for card in sorted(CAST.glob('*.json')):
        data = json.loads(card.read_text())
        username = data.get('username') or card.stem
        bots.append({'username': username, 'password': 'placeholder-' + username, 'room': 100})
    return {'bots': bots}


class ProvisionPartyGuestsTest(unittest.TestCase):
    def entries(self):
        return [provision.guest_entry(n, nick, room, 'pw-' + n) for n, nick, room in provision.GUESTS]

    def test_guest_names_match_the_scene_and_the_world_hook(self):
        self.assertEqual(provision.NAMES, [g['username'] for g in party.GUESTS])
        self.assertTrue(set(provision.NAMES) <= party_world._DEFAULT_BOTS)

    def test_merge_appends_guests_once_and_keeps_other_bots(self):
        secret = live_like_secret()
        merged, added = provision.merge_guests(secret, self.entries())
        self.assertEqual(added, provision.NAMES)
        self.assertEqual(merged['bots'][:len(secret['bots'])], secret['bots'])
        again, added_again = provision.merge_guests(merged, self.entries())
        self.assertEqual(added_again, [])
        self.assertEqual(again, merged)

    def test_merged_secret_loads_with_the_production_cast(self):
        merged, _ = provision.merge_guests(live_like_secret(), self.entries())
        config = build_config(merged, {'BOTS_CAST_DIR': str(CAST)})
        guests = {b.username: b for b in config.bots if b.username in provision.NAMES}
        self.assertEqual(set(guests), set(provision.NAMES))
        for name, nick, room in provision.GUESTS:
            self.assertEqual((guests[name].nickname, guests[name].room), (nick, room))
            self.assertTrue(guests[name].stationary)
            self.assertIsNone(guests[name].card)

    def test_known_passwords_prefer_the_private_file_then_the_secret(self):
        private = {'bots': [{'username': 'fiestalila', 'password': 'a'}]}
        secret = {'bots': [{'username': 'fiestalila', 'password': 'b'},
                           {'username': 'fiestasol', 'password': 'c'},
                           {'username': 'djia', 'password': 'd'}]}
        self.assertEqual(provision.known_passwords(private, secret), {'fiestalila': 'a', 'fiestasol': 'c'})


if __name__ == '__main__':
    unittest.main()
