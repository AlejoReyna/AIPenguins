"""The phone login patch (experiments/puffle_sim/client/build_login.py) edits the decompiled
ViewManager only where the pinned login.swf has exactly the code it was written for."""
import importlib.util
from pathlib import Path
import sys
import re
import unittest

CLIENT = Path(__file__).resolve().parents[2] / 'experiments/puffle_sim/client'
sys.path.insert(0, str(CLIENT))
spec = importlib.util.spec_from_file_location('build_login', CLIENT / 'build_login.py')
build_login = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_login)

# The fragments of the decompiled ViewManager that the patch touches, in their original form.
LEGACY = build_login.PATCHES_BY_SOURCE[build_login.LOGIN_SHA256]
CLIENT_2017 = build_login.PATCHES_BY_SOURCE[build_login.LOGIN_2017_SHA256]
ORIGINAL = '\n'.join(original for original, _ in LEGACY) + '\n' + build_login.INSERTION
# The 2017 login.swf has no start banner of its own: everything but that fragment.
ORIGINAL_2017 = '\n'.join(original for original, _ in CLIENT_2017) + '\n' + build_login.INSERTION
METHODS = '   function glaciarSkipStart()\n   {\n   }\n'


class MobileLoginPatchTests(unittest.TestCase):
    def test_every_fragment_is_patched_once_and_the_methods_are_added(self):
        patched = build_login.patch_source(ORIGINAL, METHODS)
        for _, replacement in LEGACY:
            self.assertEqual(patched.count(replacement), 1)
        self.assertIn(METHODS + build_login.INSERTION, patched)

    def test_phone_flow_is_wired_in(self):
        patched = build_login.patch_source(ORIGINAL, METHODS)
        self.assertIn('this.setupGlaciarLoginReport();\n      this.showInitialView();', patched)
        self.assertIn('else if(this.glaciarSkipStart())', patched)
        start = patched.index('function gotoStart()')
        self.assertLess(patched.index('this.glaciarFirstView();', start), patched.index('return undefined;', start))
        self.assertEqual(patched.count('note_mc._visible = !'), 2)

    def test_2017_client_gets_the_report_back_button_and_note_patches(self):
        # The live site boots the 2017 client; its login.swf must be patched too, or the page never
        # hears which view is showing and phones see the whole stage with the labels cut off.
        patched = build_login.patch_source(ORIGINAL_2017, METHODS, CLIENT_2017)
        self.assertIn('this.setupGlaciarLoginReport();\n      this.showInitialView();', patched)
        self.assertNotIn('else if(this.glaciarSkipStart())', patched)
        self.assertEqual(patched.count('note_mc._visible = !'), 2)
        self.assertIn(METHODS + build_login.INSERTION, patched)
        with self.assertRaises(SystemExit):
            build_login.patch_source(ORIGINAL_2017, METHODS)  # the legacy list needs the banner

    def test_every_pinned_source_has_a_patch_list(self):
        self.assertEqual(set(build_login.PATCHES_BY_SOURCE),
                         {build_login.LOGIN_SHA256, build_login.LOGIN_2017_SHA256, build_login.SHELL_2017_SHA256})

    def test_2017_shell_gets_the_same_patch_as_the_2017_login(self):
        # shell.swf defines the login classes before login.swf loads; AS2 keeps the first definition,
        # so on the live client the shell's ViewManager is the one that must report the views.
        self.assertEqual(build_login.PATCHES_BY_SOURCE[build_login.SHELL_2017_SHA256], CLIENT_2017)

    def test_refuses_a_different_login_swf(self):
        missing = ORIGINAL.replace('this.showView(this._startScreen);', 'this.showStart();')
        with self.assertRaises(SystemExit):
            build_login.patch_source(missing, METHODS)
        doubled = ORIGINAL + LEGACY[0][0]
        with self.assertRaises(SystemExit):
            build_login.patch_source(doubled, METHODS)

    def test_methods_report_views_only_never_typed_text(self):
        methods = (CLIENT / 'mobile_login.as').read_text(encoding='utf-8')
        for name in ('glaciarSkipStart', 'glaciarFirstView', 'setupGlaciarLoginReport', 'glaciarLoginState'):
            self.assertIn(f'function {name}(', methods)
        self.assertEqual(methods.count('fscommand('), 2)
        # Text fields are only ever written (the HTML login fills the form, the rules link is renamed),
        # never read: nothing typed in the game goes back to the page.
        reads = [line for line in methods.splitlines()
                 if '.text' in line and not re.match(r'\s*[\w.]+\.text = ', line)]
        self.assertEqual(reads, [])
        writes = re.findall(r'(\w+)\.text = ', methods)
        self.assertEqual(sorted(writes), ['_passwordInputField', '_usernameInputField', 'rules'])
        report = methods[methods.index('function setupGlaciarLoginReport('):methods.index('function glaciarShown(')]
        self.assertNotIn('Password', report)
        self.assertNotIn('Username', report)

    def test_html_login_fills_the_form_and_presses_its_own_button(self):
        methods = (CLIENT / 'mobile_login.as').read_text(encoding='utf-8')
        take = methods[methods.index('function glaciarHtmlLogin('):methods.index('function glaciarCheck(')]
        self.assertIn('ExternalInterface.call("glaciarTakeLogin")', take)
        self.assertIn('form._loginBtn.onRelease()', take)
        self.assertNotIn('sendLogin', take)
        # Polled only while the plain form is on screen, not every frame.
        self.assertIn('this.ticks % 6 == 0', methods)
        self.assertIn('state.indexOf(",") == -1', methods)

    def test_2017_create_account_goes_to_the_site(self):
        patches = build_login.PATCHES_BY_SOURCE[build_login.SHELL_2017_SHA256]
        self.assertIn(build_login.CREATE_ACCOUNT_PATCH, patches)
        self.assertNotIn(build_login.CREATE_ACCOUNT_PATCH, build_login.PATCHES_BY_SOURCE[build_login.LOGIN_SHA256])


if __name__ == '__main__':
    unittest.main()
