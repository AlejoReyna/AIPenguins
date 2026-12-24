// HTML login of containers/web/index.html: it covers the game's "new player" form, and the patched
// shell.swf (experiments/puffle_sim/client/mobile_login.as) takes the name and password from it.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const html = readFileSync(resolve(__dirname, '../../containers/web/index.html'), 'utf8');
const inline = html.match(/<script id="login-html-js">([\s\S]*?)<\/script>/);
const context = {};
vm.runInNewContext(inline ? inline[1] : '', context);
const Login = context.GlaciarHtmlLogin;

function field(value = '') {
  return {value, checked: false, focused: 0, focus() { this.focused += 1; }};
}
function make() {
  let clock = 0;
  const button = {disabled: false};
  const el = {
    root: {hidden: true}, back: {hidden: true}, notice: {textContent: ''},
    form: {querySelector: () => button},
    name: field(), password: field(), remember: field(), rememberPassword: field(),
    english: false,
  };
  const login = new Login(el, {now: () => clock});
  return {login, el, button, tick: ms => { clock += ms; }};
}

test('the page carries the form, the bridge and links to the new pages', () => {
  assert.ok(inline, 'login-html-js script');
  assert.match(html, /<section id="login-html" hidden/);
  assert.match(html, /window\.glaciarTakeLogin = \(\) => loginHtml\.take\(\)/);
  assert.match(html, /window\.glaciarCreateAccount = \(\) => \{ location\.assign\('\/register\.html'\); return true; \}/);
  assert.match(html, /window\.showRules = \(\) => location\.assign\('\/reglas\.html'\)/);
  assert.match(html, /<a href="\/register\.html">Crear una cuenta gratuita<\/a>/);
  assert.match(html, /<a href="\/recuperar\.html">¿Olvidaste tu contraseña\?<\/a>/);
  assert.match(html, /<a href="\/reglas\.html">Reglas de AI Penguins<\/a>/);
  assert.match(html, /autocomplete="current-password"/);
});

test('stays hidden until the game asks, so an old cached shell keeps the Flash form', () => {
  const {login, el} = make();
  login.estado('newplayer');
  assert.equal(el.root.hidden, true);
  assert.equal(login.take(), '');
  assert.equal(el.root.hidden, false);
  assert.equal(el.name.focused, 1);
});

test('only the plain form shows it: not errors, dialogs or other views', () => {
  const {login, el} = make();
  login.take();
  for (const [state, shown] of [['newplayer', true], ['newplayer-noback', true], ['newplayer,error,1,2,3,4', false],
                                 ['newplayer,dialog,savepassword', false], ['worldselection', false],
                                 ['playerselection', false], ['', false]]) {
    login.estado(state);
    assert.equal(el.root.hidden, !shown, state);
  }
  login.estado('newplayer');
  assert.equal(el.back.hidden, false);
  login.estado('newplayer-noback');
  assert.equal(el.back.hidden, true);
});

test('a login is handed over once, with the remember choices, and the password is cleared', () => {
  const {login, el, button} = make();
  login.estado('newplayer');
  login.take();
  el.name.value = ' Alexis ';
  el.password.value = 'pa,ss\nword';
  el.rememberPassword.checked = true;
  assert.equal(login.enviar(), true);
  assert.equal(button.disabled, true);
  assert.equal(el.root.hidden, false, 'stays until the game takes it');
  assert.equal(login.take(), 'login\n1\n1\nAlexis\npa,ss\nword');
  assert.equal(el.password.value, '');
  assert.equal(el.root.hidden, true, 'the game shows its own loading');
  assert.equal(login.take(), '');
});

test('after a wrong password the error shows, then the form returns for another try', () => {
  const {login, el} = make();
  login.estado('newplayer');
  login.take();
  el.name.value = 'Alexis';
  el.password.value = 'mala';
  login.enviar();
  login.take();
  login.estado('newplayer,error,200,100,560,380');
  assert.equal(el.root.hidden, true);
  login.estado('newplayer');
  assert.equal(el.root.hidden, false);
  assert.equal(el.password.focused, 1, 'cursor on the empty password');
});

test('empty fields never reach the game', () => {
  const {login, el} = make();
  login.estado('newplayer');
  login.take();
  el.name.value = 'Alexis';
  assert.equal(login.enviar(), false);
  assert.notEqual(el.notice.textContent, '');
  assert.equal(login.take(), '');
});

test('if the game never answers, the form comes back', () => {
  const {login, el, tick} = make();
  login.estado('newplayer');
  login.take();
  el.name.value = 'Alexis';
  el.password.value = 'clave';
  login.enviar();
  login.take();
  tick(Login.ESPERA_MS + 1);
  login.take();
  assert.equal(el.root.hidden, false);
  assert.notEqual(el.notice.textContent, '');
});

test('back is handed over as its own action', () => {
  const {login} = make();
  login.estado('newplayer');
  login.take();
  login.volver();
  assert.equal(login.take(), 'back');
  assert.equal(login.take(), '');
});
