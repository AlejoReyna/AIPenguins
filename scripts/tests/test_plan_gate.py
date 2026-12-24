import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import plan_gate  # noqa: E402

SECRET = 'S3CR3T-VALUE-THAT-MUST-NEVER-APPEAR'
REG = 'registry.invalid/clubpenguin'


def deployment(address, old_tag, new_tag, name='x', actions=('update',), extra_after=None):
    def doc(tag, **more):
        body = {'metadata': [{'name': name, 'namespace': 'clubpenguin', 'annotations': {}}],
                'spec': [{'template': [{'spec': [{'container': [{'name': name, 'image': f'{REG}/{name}:{tag}'}]}]}]}]}
        body.update(more)
        return body
    after = doc(new_tag, **(extra_after or {}))
    return {'address': address, 'type': address.split('.')[0], 'change': {
        'actions': list(actions), 'before': doc(old_tag), 'after': after, 'after_unknown': {}}}


def resource(address, actions, before=None, after=None, namespace='clubpenguin'):
    meta = [{'name': 'n', 'namespace': namespace}]
    return {'address': address, 'type': address.split('.')[0], 'change': {
        'actions': list(actions), 'before': before if before is not None else {'metadata': meta},
        'after': after if after is not None else {'metadata': meta}, 'after_unknown': {}}}


def gate(resources, live=None, allow=(), expect=None):
    changes = plan_gate.summarize({'resource_changes': resources})
    return changes, plan_gate.classify(changes, live, allow, expect)


class ScopeTests(unittest.TestCase):
    def test_frontend_only_release_restarts_web_and_requires_no_backup(self):
        changes, verdict = gate([
            deployment('kubernetes_deployment_v1.web[0]', 'web-old', 'web-new', 'web'),
            resource('kubernetes_stateful_set_v1.postgres[0]', ['no-op']),
            resource('kubernetes_config_map_v1.release[0]', ['update'], {'metadata': [{'namespace': 'clubpenguin'}], 'data': {'a': '1'}},
                     {'metadata': [{'namespace': 'clubpenguin'}], 'data': {'a': '2'}}),
        ])
        self.assertEqual([c['address'] for c in changes], ['kubernetes_deployment_v1.web[0]', 'kubernetes_config_map_v1.release[0]'])
        self.assertFalse(verdict['backup_required'])
        self.assertEqual(verdict['blocked'], [])
        self.assertEqual(changes[0]['images'], {'spec[0].template[0].spec[0].container[0].image': ['web-old', 'web-new']})

    def test_runtime_image_change_requires_a_backup_first(self):
        _, verdict = gate([deployment('kubernetes_deployment_v1.runtime["glaciar"]', 'rt-1', 'rt-2', 'glaciar')])
        self.assertTrue(verdict['backup_required'])
        self.assertIn('runtime["glaciar"]', verdict['backup_reasons'][0])

    def test_exporter_and_annotation_only_changes_do_not_force_a_backup(self):
        _, verdict = gate([deployment('kubernetes_deployment_v1.runtime["exporter"]', 'rt-1', 'rt-2', 'exporter')])
        self.assertFalse(verdict['backup_required'])
        change = resource('kubernetes_deployment_v1.runtime["login"]', ['update'],
                          {'metadata': [{'namespace': 'clubpenguin', 'annotations': {}}]},
                          {'metadata': [{'namespace': 'clubpenguin', 'annotations': {'a': 'b'}}]})
        _, verdict = gate([change])
        self.assertFalse(verdict['backup_required'], 'metadata-only change does not endanger data')

    def test_database_image_change_requires_a_backup(self):
        _, verdict = gate([deployment('kubernetes_stateful_set_v1.postgres[0]', 'db-1', 'db-2', 'postgres')])
        self.assertTrue(verdict['backup_required'])


class DestructiveChangeTests(unittest.TestCase):
    def test_replacing_postgres_or_its_volume_is_blocked(self):
        for address in ('kubernetes_stateful_set_v1.postgres[0]', 'kubernetes_persistent_volume_claim_v1.postgres[0]',
                        'random_password.postgres[0]', 'kubernetes_secret_v1.postgres[0]'):
            _, verdict = gate([resource(address, ['delete', 'create'])])
            self.assertTrue(verdict['blocked'], address)

    def test_namespaces_and_helm_releases_are_protected(self):
        for address in ('kubernetes_namespace_v1.lab["clubpenguin"]', 'helm_release.grafana'):
            _, verdict = gate([resource(address, ['delete'])])
            self.assertTrue(verdict['blocked'], address)

    def test_retiring_the_tunnel_is_blocked(self):
        for address in ('kubernetes_deployment_v1.cloudflared[0]', 'kubernetes_network_policy_v1.web_from_cloudflared[0]'):
            _, verdict = gate([resource(address, ['delete'])])
            self.assertTrue(verdict['blocked'], address)

    def test_explicit_allow_unblocks_only_that_address(self):
        address = 'kubernetes_stateful_set_v1.postgres[0]'
        _, verdict = gate([resource(address, ['delete', 'create'])], allow=[address])
        self.assertEqual(verdict['blocked'], [])
        _, verdict = gate([resource(address, ['delete', 'create']),
                           resource('kubernetes_persistent_volume_claim_v1.postgres[0]', ['delete'])], allow=[address])
        self.assertEqual(len(verdict['blocked']), 1)

    def test_foreign_namespace_and_unknown_types_are_blocked(self):
        _, verdict = gate([resource('kubernetes_secret_v1.other', ['create'], namespace='kube-system')])
        self.assertTrue(any('namespace outside the lab' in b for b in verdict['blocked']))
        _, verdict = gate([resource('azurerm_kubernetes_cluster.aks', ['update'])])
        self.assertTrue(any('outside the lab scope' in b for b in verdict['blocked']))


class AdoptionTests(unittest.TestCase):
    LIVE = {'deployment/cloudflared': True, 'networkpolicy/web-from-cloudflared': True, 'secret/cloudflared-token': True}

    def test_creating_a_connector_that_already_exists_is_blocked_with_import_hint(self):
        changes, verdict = gate([resource('kubernetes_deployment_v1.cloudflared[0]', ['create'], {},
                                          {'metadata': [{'namespace': 'clubpenguin'}]}),
                                 resource('kubernetes_network_policy_v1.web_from_cloudflared[0]', ['create'], {},
                                          {'metadata': [{'namespace': 'clubpenguin'}]})], live=self.LIVE)
        self.assertEqual(len(verdict['adoption_required']), 2)
        self.assertTrue(any('terraform import' in b for b in verdict['blocked']))

    def test_creating_it_on_a_cluster_without_it_is_allowed(self):
        _, verdict = gate([resource('kubernetes_deployment_v1.cloudflared[0]', ['create'], {},
                                    {'metadata': [{'namespace': 'clubpenguin'}]})],
                          live={'deployment/cloudflared': False})
        self.assertEqual(verdict['blocked'], [])

    def test_adopted_connector_with_image_update_is_a_normal_change(self):
        _, verdict = gate([deployment('kubernetes_deployment_v1.cloudflared[0]', 'latest', '2026.10.7', 'cloudflared')],
                          live=self.LIVE)
        self.assertEqual(verdict['blocked'], [])


class RollbackScopeTests(unittest.TestCase):
    def test_images_only_accepts_tag_changes_and_release_info(self):
        _, verdict = gate([deployment('kubernetes_deployment_v1.web[0]', 'a', 'b', 'web'),
                           resource('kubernetes_config_map_v1.release[0]', ['update'])], expect='images-only')
        self.assertEqual(verdict['blocked'], [])

    def test_images_only_rejects_other_attribute_changes(self):
        change = deployment('kubernetes_deployment_v1.web[0]', 'a', 'a', 'web', extra_after={'spec2': 1})
        _, verdict = gate([change], expect='images-only')
        self.assertTrue(verdict['blocked'])

    def test_images_only_allows_web_progress_deadline_with_tag_change(self):
        item = {'address': 'kubernetes_deployment_v1.web[0]', 'kind': 'update',
                'type': 'kubernetes_deployment_v1', 'namespace': 'clubpenguin', 'restarts': True,
                'paths': ['spec[0].progress_deadline_seconds',
                          'spec[0].template[0].spec[0].container[0].image'],
                'images': {'spec[0].template[0].spec[0].container[0].image': ['a', 'b']}}
        self.assertEqual(plan_gate.classify([item], expect='images-only')['blocked'], [])


class CastCardTests(unittest.TestCase):
    def plan(self, old_data, new_data, old_tag='bots-old', new_tag='bots-new'):
        def cast(data):
            return {'metadata': [{'name': 'bots-cast-party-on-demand', 'namespace': 'clubpenguin'}], 'data': data}
        bots = deployment(plan_gate.BOTS_DEPLOYMENT, old_tag, new_tag, 'bots')
        for version, checksum in (('before', 'old'), ('after', 'new')):
            bots['change'][version]['spec'][0]['template'][0]['metadata'] = [
                {'annotations': {'checksum/cast': checksum}}]
        return [resource(plan_gate.CAST_CONFIG_MAP, ['update'], cast(old_data), cast(new_data)), bots]

    def blocked(self, plan, expect='images-only'):
        return gate(plan, expect=expect)[1]['blocked']

    def test_new_and_edited_cards_ship_with_the_images(self):
        old = {'djia.json': 'a', 'start-with-party.py': 'code'}
        new = {'djia.json': 'b', 'cadence.json': 'c', 'start-with-party.py': 'code'}
        self.assertEqual(self.blocked(self.plan(old, new)), [])

    def test_cards_can_change_without_a_new_bots_image(self):
        self.assertEqual(self.blocked(self.plan({'a.json': '1'}, {'a.json': '2'}, 'same', 'same')), [])

    def test_the_party_launcher_still_needs_the_operator(self):
        plan = self.plan({'a.json': '1', 'start-with-party.py': 'x'}, {'a.json': '2', 'start-with-party.py': 'y'})
        self.assertEqual(len(self.blocked(plan)), 2)

    def test_many_cards_cannot_hide_another_change(self):
        cards = [f'card{n:03}.json' for n in range(60)]
        old, new = ({**dict.fromkeys(cards, value), 'start-with-party.py': value} for value in 'xy')
        self.assertTrue(self.blocked(self.plan(old, new)))

    def test_other_bots_changes_are_blocked_even_with_new_cards(self):
        plan = self.plan({'a.json': '1'}, {'a.json': '2'})
        plan[1]['change']['after']['spec'][0]['template'][0]['spec'][0]['service_account_name'] = 'other'
        self.assertEqual(len(self.blocked(plan)), 1)

    def test_a_checksum_without_a_card_change_is_blocked(self):
        self.assertTrue(self.blocked(self.plan({'a.json': '1'}, {'a.json': '1'})[1:]))

    def test_replacing_the_cast_or_migrating_the_registry_is_still_blocked(self):
        plan = self.plan({'a.json': '1'}, {'a.json': '2'})
        self.assertEqual(len(self.blocked(plan, 'registry-migration')), 2)
        plan[0]['change']['actions'] = ['delete', 'create']
        self.assertEqual(len(self.blocked(plan)), 2)


class LiveConfigMapAdoptionTests(unittest.TestCase):
    def plan(self, pairs=None):
        pairs = plan_gate.LIVE_PAIRS if pairs is None else pairs
        changes = []
        for old, new in pairs:
            namespace, name = plan_gate.LIVE_PREVIOUS[old].split('/')
            changes.append(resource(old, ['forget'],
                                    {'metadata': [{'name': name, 'namespace': namespace}]}, {}))
            identifier = plan_gate.LIVE_ADOPTIONS[new]
            namespace, name = identifier.split('/')
            existing = {'metadata': [{'name': name, 'namespace': namespace}], 'data': {}}
            adoption = resource(new, ['no-op'], existing, existing)
            adoption['change']['importing'] = {'id': identifier}
            changes.append(adoption)
        bots = deployment(plan_gate.BOTS_DEPLOYMENT, 'bots-old', 'bots-new', 'bots')
        for version, checksum in zip(('before', 'after'), plan_gate.CAST_CHECKSUM_CHANGE):
            bots['change'][version]['spec'][0]['template'][0]['metadata'] = [
                {'annotations': {'checksum/cast': checksum}},
            ]
        return [*changes, bots]

    def test_configmap_pairs_can_be_adopted_independently(self):
        # The cast pair was already applied; a later plan only carries the web pair.
        _, verdict = gate(self.plan(pairs=[plan_gate.LIVE_PAIRS[1]]), expect='images-only')
        self.assertEqual(verdict['blocked'], [])
        _, verdict = gate(self.plan(), expect='images-only')
        self.assertEqual(verdict['blocked'], [])

    def test_a_half_adoption_pair_is_blocked(self):
        plan = self.plan(pairs=[plan_gate.LIVE_PAIRS[1]])
        forget = [item for item in plan if item['address'] == plan_gate.LIVE_PAIRS[1][0]]
        self.assertTrue(gate([*forget, plan[-1]], expect='images-only')[1]['blocked'])

    def test_replacing_the_managed_old_configmap_is_blocked(self):
        # This is what Terraform plans when an import block targets an address that still holds
        # the old object: the import is ignored and the ConfigMap is replaced.
        plan = [resource(plan_gate.LIVE_PAIRS[1][0], ['delete', 'create']),
                deployment('kubernetes_deployment_v1.web[0]', 'web-old', 'web-new', 'web')]
        self.assertTrue(gate(plan, expect='images-only')[1]['blocked'])

    def test_modified_import_and_unexpected_pod_changes_are_blocked(self):
        plan = self.plan(pairs=[plan_gate.LIVE_PAIRS[1]])
        plan[0]['change']['actions'] = ['update']
        self.assertTrue(gate(plan, expect='images-only')[1]['blocked'])
        plan = self.plan(pairs=[plan_gate.LIVE_PAIRS[1]])
        plan[1]['change']['importing']['id'] = 'clubpenguin/unrelated'
        self.assertTrue(gate(plan, expect='images-only')[1]['blocked'])
        plan = self.plan(pairs=[plan_gate.LIVE_PAIRS[1]])
        plan[-1]['change']['after']['spec'][0]['template'][0]['spec'][0]['service_account_name'] = 'other'
        self.assertTrue(gate(plan, expect='images-only')[1]['blocked'])

    def test_another_checksum_is_blocked(self):
        plan = self.plan(pairs=[plan_gate.LIVE_PAIRS[1]])
        plan[-1]['change']['after']['spec'][0]['template'][0]['metadata'][0]['annotations'][
            'checksum/cast'] = 'unreviewed'
        self.assertTrue(gate(plan, expect='images-only')[1]['blocked'])

    def test_import_of_an_unknown_address_is_blocked(self):
        adoption = resource('kubernetes_config_map_v1.surprise[0]', ['no-op'])
        adoption['change']['importing'] = {'id': 'clubpenguin/surprise'}
        self.assertTrue(gate([adoption], expect='images-only')[1]['blocked'])


class RegistryMigrationTests(unittest.TestCase):
    def test_migration_allows_only_the_planned_secret_and_play_url_changes(self):
        secret = resource('kubernetes_secret_v1.registry[0]', ['update'],
                          {'metadata': [{'namespace': 'clubpenguin'}], 'data': {'.dockerconfigjson': SECRET}},
                          {'metadata': [{'namespace': 'clubpenguin'}], 'data': {'.dockerconfigjson': '{"auths":{}}'}})
        runtime = deployment('kubernetes_deployment_v1.runtime["dash"]', 'old', 'new', 'dash')
        for key in ('before', 'after'):
            container = runtime['change'][key]['spec'][0]['template'][0]['spec'][0]['container'][0]
            container['env'] = [{'name': 'POSTGRES_USER', 'value': 'houdini'}]
        container['env'].append({'name': 'PLAY_URL', 'value': 'https://play.lab.dev'})
        plan = {'resource_changes': [secret, runtime]}
        changes = plan_gate.summarize(plan, 'play.lab.dev')
        self.assertEqual(plan_gate.classify(changes, expect='registry-migration')['blocked'], [])
        self.assertTrue(plan_gate.classify(changes, expect='images-only')['blocked'])
        container['env'].append({'name': 'UNAPPROVED', 'value': 'on'})
        self.assertTrue(plan_gate.classify(plan_gate.summarize(plan, 'play.lab.dev'),
                                          expect='registry-migration')['blocked'])


class MailCredentialsTests(unittest.TestCase):
    ENV = 'kubernetes_deployment_v1.runtime["dash"]'

    def plan(self, address=ENV, changes=None):
        def item(name, key, more=None):
            return {'name': name, 'value': '', 'value_from': [{'config_map_key_ref': [], 'field_ref': [], 'secret_key_ref': [
                {'name': 'ses-smtp', 'key': key, 'optional': True, **(more or {})}]}]}
        change = deployment(address, 'rt-1', 'rt-2', 'dash')
        for side in ('before', 'after'):
            change['change'][side]['spec'][0]['template'][0]['spec'][0]['container'][0]['env'] = [
                {'name': 'MODE', 'value': 'dash', 'value_from': []}]
        env = change['change']['after']['spec'][0]['template'][0]['spec'][0]['container'][0]['env']
        env += [item('LAB_SMTP_HOST', 'host'), item('LAB_SMTP_PASSWORD', 'password', changes), item('LAB_SMTP_USER', 'username')]
        return change, env

    def blocked(self, change):
        return gate([change], expect='images-only')[1]['blocked']

    def test_dash_may_gain_the_optional_mail_secret_with_its_release(self):
        self.assertEqual(self.blocked(self.plan()[0]), [])

    def test_anything_else_in_the_environment_is_blocked(self):
        for changes in ({'name': 'postgres-credentials'}, {'key': 'host'}, {'optional': False}):
            self.assertTrue(self.blocked(self.plan(changes=changes)[0]), changes)
        for edit in (lambda env: env.append({'name': 'OTHER', 'value': 'x', 'value_from': []}),
                     lambda env: env[0].update(value='login'), lambda env: env.pop(),
                     lambda env: env[1].update(value='literal')):
            change, env = self.plan()
            edit(env)
            self.assertTrue(self.blocked(change))
        self.assertTrue(self.blocked(self.plan('kubernetes_deployment_v1.runtime["login"]')[0]))


class NoSecretsTests(unittest.TestCase):
    def test_rendering_and_summary_never_include_attribute_values(self):
        after = {'metadata': [{'namespace': 'clubpenguin'}], 'data': {'POSTGRES_PASSWORD': SECRET}}
        before = {'metadata': [{'namespace': 'clubpenguin'}], 'data': {'POSTGRES_PASSWORD': 'old-' + SECRET}}
        changes, verdict = gate([resource('kubernetes_secret_v1.postgres[0]', ['update'], before, after)])
        output = plan_gate.render(changes, verdict) + json.dumps(changes) + json.dumps(verdict)
        self.assertNotIn(SECRET, output)
        self.assertIn('data.POSTGRES_PASSWORD', output, 'the changed path is reported, not its value')


if __name__ == '__main__':
    unittest.main()
