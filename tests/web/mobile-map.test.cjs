// Portrait: while the game's own map is open, or the new-player tour runs, the page frames the whole stage, so every place can be
// seen and tapped, and then goes back to following the penguin (issue #92). The engine side is
// experiments/puffle_sim/client/mobile_map.as and mobile_camera_glaciar.as.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const html = readFileSync(resolve(__dirname, '../../containers/web/index.html'), 'utf8');
const between = (start, end) => {
  const from = html.indexOf(start);
  assert.notEqual(from, -1, start);
  return html.slice(from, html.indexOf(end, from));
};

// The page's own framing code, with just enough DOM around it to run.
function fixture() {
  const classes = new Set(), attributes = {}, refreshes = [];
  let zoomClick;
  const context = {
    raizDoc: {classList: {toggle: (name, on) => (on ? classes.add(name) : classes.delete(name))}},
    zoomBoton: {
      setAttribute: (name, value) => { attributes[name] = value; },
      addEventListener: (_, listener) => { zoomClick = listener; },
    },
    camara: {refresh: snap => refreshes.push(snap)},
    enIngles: false,
  };
  vm.runInNewContext([
    between('let encuadreCompleto = false;', '// Pantalla del login que se ve'),
    between('const pintarEncuadre = ', 'const actualizarCamara = '),
    'this.verMapa = verMapa; this.verTour = verTour; this.verJuegoEntero = verJuegoEntero;',
  ].join('\n'), context);
  return {...context, classes, attributes, refreshes, zoom: () => zoomClick()};
}

test('opening the map frames the whole stage and closing it goes back to the penguin', () => {
  const f = fixture();
  f.verMapa(true);
  assert.ok(f.classes.has('fit-game'));
  assert.equal(f.verJuegoEntero(), true);
  f.verMapa(false);
  assert.ok(!f.classes.has('fit-game'));
  assert.equal(f.verJuegoEntero(), false);
  assert.deepEqual(f.refreshes, [true, true], 'cuts instead of gliding, both ways');
});

test('repeated reports do nothing, and the map never changes the whole-game choice', () => {
  const f = fixture();
  f.verMapa(false);
  assert.deepEqual(f.refreshes, []);
  f.zoom();
  f.verMapa(true);
  f.verMapa(false);
  assert.ok(f.classes.has('fit-game'), 'the player had asked for the whole game');
  assert.equal(f.attributes['aria-pressed'], 'true');
});

test('the new-player tour stays whole when its map step closes, until the tour ends', () => {
  const f = fixture();
  f.verTour(true);
  assert.ok(f.classes.has('fit-game'));
  f.verMapa(true);
  f.verMapa(false);
  assert.ok(f.classes.has('fit-game'), 'closing the map does not crop a running tour');
  f.verTour(false);
  assert.ok(!f.classes.has('fit-game'));
  assert.equal(f.attributes['aria-pressed'], 'false', 'never changes the whole-game choice');
  const handler = between("command.toLowerCase() === 'glaciartour'", '}');
  assert.match(handler, /verTour\(payload === '1'\);\s+return true;/);
});

test('the camera rests while the map is open, and the page listens to the engine', () => {
  assert.match(html, /active: \(\) => mqVertical\.matches && !verJuegoEntero\(\) &&/);
  const handler = between("command.toLowerCase() === 'glaciarmap'", '}');
  assert.match(handler, /verMapa\(payload === '1'\);\s+return true;/);
});
