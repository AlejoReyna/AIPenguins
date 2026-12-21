import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('build_images', ROOT / 'scripts/build-images.py')
build_images = importlib.util.module_from_spec(SPEC)
sys.modules['build_images'] = build_images
SPEC.loader.exec_module(build_images)

PUFFLE_SPEC = importlib.util.spec_from_file_location('build_puffle_client', ROOT / 'scripts/build-puffle-client.py')
build_puffle_client = importlib.util.module_from_spec(PUFFLE_SPEC)
sys.modules['build_puffle_client'] = build_puffle_client
PUFFLE_SPEC.loader.exec_module(build_puffle_client)


class CopyMediaTreeTests(unittest.TestCase):
    def test_copy_keeps_symlinks_and_leaves_the_source_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            src = Path(temp) / 'src'
            (src / 'media').mkdir(parents=True)
            (src / 'media' / 'a.txt').write_text('a')
            (src / 'media' / 'link.txt').symlink_to('a.txt')
            dest = Path(temp) / 'nested' / 'dest'
            build_images.copy_media_tree(src, dest)
            self.assertEqual((dest / 'media' / 'a.txt').read_text(), 'a')
            self.assertTrue((dest / 'media' / 'link.txt').is_symlink())
            self.assertEqual((dest / 'media' / 'link.txt').read_text(), 'a')
            (dest / 'media' / 'a.txt').write_text('patched')
            self.assertEqual((src / 'media' / 'a.txt').read_text(), 'a')

    def test_build_puffle_client_patches_engine_and_records_patched_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            vendor_client = temp_path / 'vendor/vanilla-media/media/play/v2/client'
            vendor_client.mkdir(parents=True)
            (vendor_client / 'engine.swf').write_bytes(b'original-engine')
            (vendor_client / 'login.swf').write_bytes(b'login-bytes')
            (vendor_client / 'create.swf').write_bytes(b'create-bytes')
            (vendor_client / 'shell.swf').write_bytes(b'shell-bytes')
            fake_jar = temp_path / 'ffdec.jar'
            fake_jar.write_bytes(b'fake-ffdec')
            output = temp_path / 'out'

            def fake_run(cmd, **_kwargs):
                out_idx = cmd.index('--output') + 1
                if cmd[1].endswith('build_login.py'):
                    source = Path(cmd[cmd.index('--login') + 1]).name
                    patched = b'patched-mobile-shell' if source == 'shell.swf' else b'patched-mobile-login'
                else:
                    patched = b'patched-glaciar-engine'
                Path(cmd[out_idx]).write_bytes(patched)
                return subprocess.CompletedProcess(cmd, 0)

            with mock.patch.object(build_puffle_client, 'ROOT', temp_path), \
                    mock.patch.object(build_puffle_client, 'ensure_ffdec', return_value=fake_jar) as mock_ffdec, \
                    mock.patch.object(build_puffle_client.subprocess, 'run', side_effect=fake_run) as mock_run, \
                    mock.patch.object(sys, 'argv', ['build-puffle-client.py', '--output', str(output)]):
                (temp_path / 'production/puffle').mkdir(parents=True)
                (temp_path / 'experiments/puffle_sim/assets').mkdir(parents=True)
                build_puffle_client.main()

            mock_ffdec.assert_called_once_with(temp_path)
            self.assertEqual(mock_run.call_count, 3)
            self.assertEqual((output / 'engine.swf').read_bytes(), b'patched-glaciar-engine')
            build_json = json.loads((output / 'build.json').read_text())
            self.assertEqual(
                build_json['engine.swf'],
                hashlib.sha256(b'patched-glaciar-engine').hexdigest(),
            )

            # The phone login is patched too (the page frames each login view from its reports);
            # create.swf is still copied as is.
            login_cmd = mock_run.call_args_list[1].args[0]
            self.assertTrue(login_cmd[1].endswith('experiments/puffle_sim/client/build_login.py'))
            self.assertEqual(login_cmd[login_cmd.index('--login') + 1], str(vendor_client / 'login.swf'))
            self.assertEqual((output / 'login.swf').read_bytes(), b'patched-mobile-login')
            self.assertEqual(build_json['login.swf'], hashlib.sha256(b'patched-mobile-login').hexdigest())
            self.assertEqual((output / 'create.swf').read_bytes(), b'create-bytes')

            # On the 2017 client shell.swf defines the login classes first: it is patched the same way
            # and recorded in build.json so the page can pin it.
            shell_cmd = mock_run.call_args_list[2].args[0]
            self.assertTrue(shell_cmd[1].endswith('experiments/puffle_sim/client/build_login.py'))
            self.assertEqual(shell_cmd[shell_cmd.index('--login') + 1], str(vendor_client / 'shell.swf'))
            self.assertEqual((output / 'shell.swf').read_bytes(), b'patched-mobile-shell')
            self.assertEqual(build_json['shell.swf'], hashlib.sha256(b'patched-mobile-shell').hexdigest())

    def test_build_puffle_client_with_client_dir_copies_the_already_patched_swfs(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            client = temp_path / 'client'
            client.mkdir()
            for name in ('engine.swf', 'login.swf', 'shell.swf', 'create.swf'):
                (client / name).write_bytes(name.encode())
            output = temp_path / 'out'
            with mock.patch.object(build_puffle_client, 'ROOT', temp_path), \
                    mock.patch.object(build_puffle_client.subprocess, 'run') as mock_run, \
                    mock.patch.object(sys, 'argv', ['build-puffle-client.py', '--output', str(output),
                                                    '--client-dir', str(client)]):
                (temp_path / 'production/puffle').mkdir(parents=True)
                (temp_path / 'experiments/puffle_sim/assets').mkdir(parents=True)
                build_puffle_client.main()
            mock_run.assert_not_called()
            for name in ('engine.swf', 'login.swf', 'shell.swf', 'create.swf'):
                self.assertEqual((output / name).read_bytes(), name.encode())

    def test_web_image_serves_the_patched_login_beside_the_patched_engine(self):
        source = (ROOT / 'scripts/build-images.py').read_text()
        self.assertIn("shutil.copy2(Path(client_dir) / 'login.swf', engine.with_name('login.swf'))", source)
        self.assertIn("shutil.copy2(Path(client_dir) / 'shell.swf', engine.with_name('shell.swf'))", source)

    def test_seasonal_party_overlay_skips_protected_files_and_crumbs(self):
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            party_media = temp_path / 'containers/web/parties/holiday2412/media'
            rooms = party_media / 'play/v2/content/global/rooms'
            rooms.mkdir(parents=True)
            (rooms / 'town.swf').write_bytes(b'holiday-town')
            client = party_media / 'play/v2/client'
            client.mkdir(parents=True)
            (client / 'engine.swf').write_bytes(b'should-skip')
            (client / 'login.swf').write_bytes(b'should-skip')
            (client / 'map_triggers.json').write_bytes(b'{"triggers": []}')
            crumbs = party_media / 'play/v2/content/global/crumbs'
            crumbs.mkdir(parents=True)
            (crumbs / 'global_crumbs.swf').write_bytes(b'should-skip')

            copy_root = temp_path / 'copy'
            (copy_root / 'media/play/v2/client').mkdir(parents=True)
            (copy_root / 'media/play/v2/client/engine.swf').write_bytes(b'patched-engine')

            with mock.patch.object(build_images, 'root', temp_path):
                copied = build_images.apply_seasonal_party_overlay(copy_root, 'holiday2412')

            self.assertEqual(copied, 2)
            self.assertEqual(
                (copy_root / 'media/play/v2/content/global/rooms/town.swf').read_bytes(),
                b'holiday-town',
            )
            self.assertEqual(
                (copy_root / 'media/play/v2/client/map_triggers.json').read_bytes(),
                b'{"triggers": []}',
            )
            self.assertEqual(
                (copy_root / 'media/play/v2/client/engine.swf').read_bytes(),
                b'patched-engine',
            )
            self.assertFalse((copy_root / 'media/play/v2/client/login.swf').exists())
            self.assertFalse((copy_root / 'media/play/v2/content/global/crumbs/global_crumbs.swf').exists())


if __name__ == '__main__':
    unittest.main()

