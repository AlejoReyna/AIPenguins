// iOS only shows the keyboard when focus() runs inside a user gesture (touchend/click). Ruffle focuses its
// hidden <input id="virtual-keyboard"> outside any gesture (the login focuses its name field on load), so
// the input is "focused" with no keyboard and a tap never asks again. On each tap the page re-focuses that
// input inside the gesture, going through Ruffle's own container (a bare blur() makes Ruffle drop the keys:
// measured against the real player). Runs the real function from containers/web/index.html.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const html = readFileSync(resolve(__dirname, '../../containers/web/index.html'), 'utf8');
const source = html.match(/function puenteTeclado\(player, escenario, ahora = \(\) => Date\.now\(\)\) \{[\s\S]*?\n  \}\n/);
assert.ok(source, 'puenteTeclado must exist in index.html');
const puenteTeclado = vm.runInNewContext(`(${source[0].replace(/^function puenteTeclado/, 'function')})`);

function fakeStage() {
  const handlers = {};
  return {
    handlers,
    addEventListener(type, fn, options) { (handlers[type] = handlers[type] || []).push({fn, options}); },
    fire(type) {
      const evento = {prevented: false, preventDefault() { this.prevented = true; }};
      (handlers[type] || []).forEach(({fn}) => fn(evento));
      return evento;
    },
  };
}

// A Ruffle player as the page sees it: only the open shadow root with the hidden input.
function fakePlayer({active = true} = {}) {
  const log = [];
  const raiz = {activeElement: null, getElementById: id => ({'virtual-keyboard': input, container})[id] || null};
  const container = {focus(options) { log.push('container:' + options.preventScroll); raiz.activeElement = container; }};
  const input = {
    blur() { throw new Error('blur() makes Ruffle drop the keys'); },
    focus(options) { log.push('input:' + options.preventScroll); raiz.activeElement = input; },
  };
  if (active) raiz.activeElement = input;
  return {log, shadowRoot: raiz, input};
}

test('a tap re-focuses the hidden input inside the gesture, which is what makes iOS show the keyboard', () => {
  const player = fakePlayer(), stage = fakeStage();
  assert.equal(puenteTeclado(player, stage), true);
  stage.fire('touchend');
  assert.deepEqual(player.log, ['container:true', 'input:true']);
  assert.equal(player.shadowRoot.activeElement, player.input);
});

test('when the game does not want the keyboard (hidden input not active) a tap does nothing', () => {
  const player = fakePlayer({active: false}), stage = fakeStage();
  puenteTeclado(player, stage);
  stage.fire('touchend');
  stage.fire('click');
  assert.deepEqual(player.log, []);
});

test('the click iOS synthesises after a touch is not handled twice', () => {
  const player = fakePlayer(), stage = fakeStage();
  let now = 1000;
  puenteTeclado(player, stage, () => now);
  stage.fire('touchend');
  now += 50;
  stage.fire('click');
  assert.deepEqual(player.log, ['container:true', 'input:true']);
});

test('a click with no touch before it (pointer-only browsers) is handled', () => {
  const player = fakePlayer(), stage = fakeStage();
  puenteTeclado(player, stage, () => 5000);
  stage.fire('click');
  assert.deepEqual(player.log, ['container:true', 'input:true']);
});

test('iOS: the synthetic mousedown after a tap that had the keyboard is cancelled, so the input keeps the focus', () => {
  // Symptom on iPhone: the keyboard showed while the finger was down and closed on release, because the
  // mousedown iOS fires after touchend moved the focus off the hidden input.
  const player = fakePlayer(), stage = fakeStage();
  let now = 1000;
  puenteTeclado(player, stage, () => now);
  stage.fire('touchend');
  now += 30;
  assert.equal(stage.fire('mousedown').prevented, true);
});

test('a mousedown with no tap before it (a real mouse) is left alone, and so is one long after the tap', () => {
  const player = fakePlayer(), stage = fakeStage();
  let now = 1000;
  puenteTeclado(player, stage, () => now);
  assert.equal(stage.fire('mousedown').prevented, false);
  stage.fire('touchend');
  now += 2000;
  assert.equal(stage.fire('mousedown').prevented, false);
});

test('a mousedown after a tap where the game did not want the keyboard is not cancelled', () => {
  const player = fakePlayer({active: false}), stage = fakeStage();
  puenteTeclado(player, stage, () => 1000);
  stage.fire('touchend');
  assert.equal(stage.fire('mousedown').prevented, false);
});

test('if the focus is lost anyway between touchend and click, the click gives it back inside the gesture', () => {
  const player = fakePlayer(), stage = fakeStage();
  let now = 1000;
  puenteTeclado(player, stage, () => now);
  stage.fire('touchend');
  player.log.length = 0;
  player.shadowRoot.activeElement = null;     // what the iOS mousedown used to do
  now += 40;
  stage.fire('click');
  assert.deepEqual(player.log, ['container:true', 'input:true']);
  assert.equal(player.shadowRoot.activeElement, player.input);
});

test('the click right after a tap does not refocus an input that still has the focus', () => {
  const player = fakePlayer(), stage = fakeStage();
  let now = 1000;
  puenteTeclado(player, stage, () => now);
  stage.fire('touchend');
  player.log.length = 0;
  now += 40;
  stage.fire('click');
  assert.deepEqual(player.log, []);
});

test('listeners are capture-phase so no game handler can swallow the gesture; touchend stays passive', () => {
  const player = fakePlayer(), stage = fakeStage();
  puenteTeclado(player, stage);
  assert.equal(stage.handlers.touchend[0].options.capture, true);
  assert.equal(stage.handlers.touchend[0].options.passive, true);
  assert.equal(stage.handlers.click[0].options.capture, true);
  assert.equal(stage.handlers.mousedown[0].options.capture, true);
});

test('a player without the hidden input (or a shadow root) is left alone', () => {
  const stage = fakeStage();
  assert.doesNotThrow(() => { puenteTeclado({}, stage); stage.fire('touchend'); });
  assert.doesNotThrow(() => { puenteTeclado({shadowRoot: {getElementById: () => null}}, stage); stage.fire('touchend'); });
});

test('the hidden keyboard input is not under user-select:none (WebKit mobile ignores text there)', () => {
  const rule = html.match(/ruffle-player\{([^}]*)\}/);
  assert.match(rule[1], /-webkit-user-select:text/);
  assert.match(rule[1], /user-select:text/);
});

test('the bridge is installed right after the player is attached to the stage', () => {
  assert.match(html, /getElementById\('game'\)\.appendChild\(player\);\s*puenteTeclado\(player, document\.getElementById\('game'\)\);/);
});

test('first tap on a field with the keyboard closed: Ruffle focuses its input after touchend, the click opens it', () => {
  const player = fakePlayer({active: false}), stage = fakeStage();
  let now = 1000;
  puenteTeclado(player, stage, () => now);
  stage.fire('touchend');                       // the game has not asked for the keyboard yet
  assert.deepEqual(player.log, []);
  player.shadowRoot.activeElement = player.input;   // Ruffle's setTimeout(focus) outside the gesture
  now += 30;
  assert.equal(stage.fire('mousedown').prevented, true, 'the synthetic mousedown must not blur it');
  now += 10;
  stage.fire('click');
  assert.deepEqual(player.log, ['container:true', 'input:true']);
  assert.equal(player.shadowRoot.activeElement, player.input);
});

test('a late request seen only at click time is also handled inside the gesture', () => {
  const player = fakePlayer({active: false}), stage = fakeStage();
  let now = 1000;
  puenteTeclado(player, stage, () => now);
  stage.fire('touchend');
  now += 30;
  assert.equal(stage.fire('mousedown').prevented, false);
  player.shadowRoot.activeElement = player.input;
  now += 10;
  stage.fire('click');
  assert.deepEqual(player.log, ['container:true', 'input:true']);
});
