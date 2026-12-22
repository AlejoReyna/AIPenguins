"""The 2017 engine patch must put the camera where the engine's own code runs."""
from pathlib import Path
import sys
import unittest

CLIENT = Path(__file__).resolve().parents[1] / 'experiments/puffle_sim/client'
sys.path.insert(0, str(CLIENT))
import build_engine_glaciar as patch  # noqa: E402

CARE_STATION = '''class com.clubpenguin.engine.puffles.pufflecarestations.controller.PuffleCareStationController
{
   function PuffleCareStationController(shellMC, engineMC)
   {
      this._SHELL = shellMC;
      this._ENGINE = engineMC;
      this._handleRoomDestroyedDelegate = com.clubpenguin.util.Delegate.create(this,this.handleRoomDestroyed);
      this._SHELL.addListener(this._SHELL.ROOM_DESTROYED,this._handleRoomDestroyedDelegate);
   }
   function destroy()
   {
      this._SHELL.removeListener(this._SHELL.ROOM_DESTROYED,this._handleRoomDestroyedDelegate);
   }
}
'''

PUFFLE_MANAGER = '''class com.clubpenguin.engine.PuffleManager
{
   function PuffleManager(shell, engine, _interface)
   {
      this._shell = shell;
      this._puffles = [];
      this._pathEngine = new com.clubpenguin.engine.pathfinding.PathEngine();
   }
   function setupPathEngine()
   {
   }
}
'''


class GlaciarEnginePatchTest(unittest.TestCase):
    def camera(self):
        return patch.camera_methods()

    def test_camera_starts_from_the_engine_only_care_station_controller(self):
        source = patch.patch_source(CARE_STATION, patch.CAMERA_CONSTRUCTOR_TAIL, patch.CAMERA_CONSTRUCTOR_PATCH,
                                    patch.CAMERA_INSERTION, self.camera(), 'care')
        constructor = source.split('function setupMobileCamera')[0]
        self.assertIn('this.setupMobileCamera(this._SHELL,this._ENGINE);', constructor)
        self.assertEqual(source.count('function setupMobileCamera(shell, engine)'), 1)
        self.assertIn('fscommand("glaciarCamera"', source)
        self.assertLess(source.index('function setupMobileCamera'), source.index('function destroy()'))

    def test_camera_does_not_depend_on_puffle_manager_fields(self):
        # shell.swf defines PuffleManager first, so nothing in the camera may assume it runs there.
        camera = (CLIENT / 'mobile_camera_glaciar.as').read_text(encoding='utf-8')
        self.assertNotIn('this._engine', camera)
        self.assertNotIn('this._shell', camera)

    def test_phone_hud_follows_the_camera(self):
        # The dock (chat) and the map icon move with the visible strip; before, neither was in the 2017 engine.
        camera = self.camera()
        for name in ('updateMobileDock', 'updateMobileMap'):
            self.assertEqual(camera.count(f'function {name}()'), 1)
        # The interface is not a field of this class: it has to be looked up before the HUD methods use it.
        frame = camera[camera.index('camera.onEnterFrame'):camera.index('camera.report = ')]
        steps = [frame.index(step) for step in (
            'owner.hud._interface = _global.getCurrentInterface();',
            'owner.hud.updateMobileDock();', 'owner.hud.updateMobileMap();')]
        self.assertEqual(steps, sorted(steps))

    def test_map_state_is_reported_to_the_page(self):
        self.assertIn('fscommand("glaciarMap",open ? "1" : "0")', self.camera())

    def test_new_player_tour_is_reported_to_the_page(self):
        camera = self.camera()
        self.assertIn('fscommand("glaciarTour",talking ? "1" : "0")', camera)
        frame = camera[camera.index('camera.onEnterFrame'):camera.index('camera.reportTour = ')]
        self.assertIn('this.reportTour();', frame)
        # The tour only shows in AS2 as these two calls: still run the shell's own code, wrapped once.
        self.assertIn('if(shell.__glaciarQuiet == undefined)', camera)
        for original in ('quiet', 'enable'):
            self.assertIn(f'var {original} = shell.{original}Airtower;', camera)
            self.assertIn(f'{original}.apply(shell,arguments);', camera)
        self.assertIn('_roovViewIsPaused != true', camera)

    def test_puffle_manager_keeps_only_the_puffle_chat(self):
        source = patch.patch_source(PUFFLE_MANAGER, patch.PUFFLE_CONSTRUCTOR_TAIL, patch.PUFFLE_CONSTRUCTOR_PATCH,
                                    patch.PUFFLE_INSERTION, 'function handlePuffleChat(fields)\n{\n}\n', 'puffle')
        self.assertIn('addListener("puffletalk"', source)
        self.assertNotIn('setupMobileCamera', source)

    def test_unexpected_layout_refuses_to_patch(self):
        with self.assertRaises(SystemExit):
            patch.patch_source(CARE_STATION.replace('function destroy()', 'function gone()'),
                               patch.CAMERA_CONSTRUCTOR_TAIL, patch.CAMERA_CONSTRUCTOR_PATCH,
                               patch.CAMERA_INSERTION, self.camera(), 'care')


if __name__ == '__main__':
    unittest.main()
