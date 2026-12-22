"""Patch the 2017 engine.swf with the Glaciar camera, phone HUD and puffle chat renderer.

shell.swf (loaded at boot, before the engine) ships an identical
com.clubpenguin.engine.PuffleManager. AS2 registers the first definition of a
class and skips later ones, so the engine's PuffleManager is never the one in
use. The camera therefore lives in PuffleCareStationController, which only the
engine defines and which engine init() always constructs with (SHELL, engine).
"""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_engine import FFDEC_SHA256, REGISTER_PUFFLE_CHAT, sha256  # noqa: E402

ENGINE_2017_SHA256 = 'c30d75048a7d3e49becef76dd81a683163df36dbabbcc1683e984cbd0ca5d23b'

PUFFLE_CLASS_PATH = 'scripts/__Packages/com/clubpenguin/engine/PuffleManager.as'
PUFFLE_CLASS_NAME = '/__Packages/com/clubpenguin/engine/PuffleManager'
PUFFLE_CONSTRUCTOR_TAIL = (
    '      this._puffles = [];\n'
    '      this._pathEngine = new com.clubpenguin.engine.pathfinding.PathEngine();\n'
    '   }'
)
PUFFLE_CONSTRUCTOR_PATCH = (
    '      this._puffles = [];\n'
    '      this._pathEngine = new com.clubpenguin.engine.pathfinding.PathEngine();\n'
    + REGISTER_PUFFLE_CHAT
    + '   }'
)
PUFFLE_INSERTION = '   function setupPathEngine()\n'

CAMERA_CLASS_PATH = ('scripts/__Packages/com/clubpenguin/engine/puffles/pufflecarestations/'
                     'controller/PuffleCareStationController.as')
CAMERA_CLASS_NAME = ('/__Packages/com/clubpenguin/engine/puffles/pufflecarestations/'
                     'controller/PuffleCareStationController')
CAMERA_CONSTRUCTOR_TAIL = (
    '      this._SHELL.addListener(this._SHELL.ROOM_DESTROYED,this._handleRoomDestroyedDelegate);\n'
    '   }\n'
)
CAMERA_CONSTRUCTOR_PATCH = (
    '      this._SHELL.addListener(this._SHELL.ROOM_DESTROYED,this._handleRoomDestroyedDelegate);\n'
    '      this.setupMobileCamera(this._SHELL,this._ENGINE);\n'
    '   }\n'
)
CAMERA_INSERTION = '   function destroy()\n'


CLIENT = Path(__file__).resolve().parent
# The phone HUD (dock with the chat, map icon) follows the camera, so it lives in the same class.
CAMERA_SOURCES = ('mobile_camera_glaciar.as', 'mobile_dock.as', 'mobile_map.as')


def camera_methods():
    return ''.join((CLIENT / name).read_text(encoding='utf-8') for name in CAMERA_SOURCES)


def patch_source(source, tail, patch, insertion, methods, label):
    if source.count(tail) != 1 or source.count(insertion) != 1:
        raise SystemExit(f'Unexpected {label} layout; refusing to patch')
    source = source.replace(tail, patch, 1)
    return source.replace(insertion, methods + insertion, 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ffdec', required=True, type=Path)
    parser.add_argument('--engine', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if sha256(args.engine) != ENGINE_2017_SHA256 or sha256(args.ffdec) != FFDEC_SHA256:
        raise SystemExit('Unexpected source SWF or FFDec jar; refusing to patch')
    if args.output.exists():
        raise SystemExit('Output exists; refusing to overwrite')

    camera = camera_methods()
    renderer = (CLIENT / 'renderer.as').read_text(encoding='utf-8')
    java = ['java', '-Djava.awt.headless=true', '-jar', str(args.ffdec.resolve())]
    with tempfile.TemporaryDirectory(prefix='glaciar-engine-') as tmp:
        tmp = Path(tmp)
        subprocess.run(java + ['-export', 'script', str(tmp / 'export'), str(args.engine.resolve())],
                       check=True, stdout=subprocess.DEVNULL, timeout=180)
        puffle = patch_source((tmp / 'export' / PUFFLE_CLASS_PATH).read_text(encoding='utf-8'),
                              PUFFLE_CONSTRUCTOR_TAIL, PUFFLE_CONSTRUCTOR_PATCH, PUFFLE_INSERTION,
                              renderer, 'PuffleManager')
        care = patch_source((tmp / 'export' / CAMERA_CLASS_PATH).read_text(encoding='utf-8'),
                            CAMERA_CONSTRUCTOR_TAIL, CAMERA_CONSTRUCTOR_PATCH, CAMERA_INSERTION,
                            camera, 'PuffleCareStationController')
        (tmp / 'PuffleManager.as').write_text(puffle, encoding='utf-8')
        (tmp / 'PuffleCareStationController.as').write_text(care, encoding='utf-8')
        output = tmp / 'engine.swf'
        subprocess.run(java + ['-replace', str(args.engine.resolve()), str(output),
                               PUFFLE_CLASS_NAME, str(tmp / 'PuffleManager.as'),
                               CAMERA_CLASS_NAME, str(tmp / 'PuffleCareStationController.as')],
                       check=True, stdout=subprocess.DEVNULL, timeout=180)
        with args.output.open('xb') as dest, output.open('rb') as src:
            shutil.copyfileobj(src, dest)
    print('Built 2017 engine.swf with glaciarCamera and puffletalk.')


if __name__ == '__main__':
    main()
