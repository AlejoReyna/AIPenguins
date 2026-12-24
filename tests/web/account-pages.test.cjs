// recuperar.html and correo.html: forms, the link's token and what they send to /account/.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const web = resolve(__dirname, '../../containers/web');
const read = name => readFileSync(resolve(web, name), 'utf8');

function open(page, hash, answer) {
  const html = read(page);
  const elements = {};
  for (const [, tag, id, rest] of html.matchAll(/<(\w+) id="([\w-]+)"([^>]*)>/g)) {
    const button = {disabled: false};
    elements[id] = {
      tag, value: '', textContent: '', hidden: / hidden/.test(rest), error: false, button, listeners: {},
      classList: {toggle: (_, on) => { elements[id].error = on; }},
      addEventListener(type, listener) { this.listeners[type] = listener; },
      querySelector: () => button, reportValidity: () => true, reset() {},
    };
  }
  const location = {hash, pathname: '/' + page};
  const sent = [];
  vm.runInNewContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], {
    document: {getElementById: id => elements[id]}, location, URLSearchParams, Boolean, Error, TypeError,
    window: {addEventListener() {}}, history: {replaceState: () => { location.hash = ''; }},
    fetch: async (url, options) => {
      sent.push([url, options.method, Object.fromEntries(options.body)]);
      if (answer instanceof Error) throw answer;
      return {ok: answer.status === 200, status: answer.status, json: async () => answer.body};
    },
  });
  const submit = async id => {
    elements[id].listeners.submit({preventDefault() {}});
    await new Promise(done => setImmediate(done));
  };
  return {elements, location, sent, submit};
}

test('asking for the link never says whether the pair exists', async () => {
  const page = open('recuperar.html', '', {status: 200, body: {ok: true}});
  assert.equal(page.elements.elegir.hidden, true);
  page.elements.name.value = ' Anita ';
  page.elements.email.value = 'ana@correo.mx';
  await page.submit('pedir');
  assert.deepEqual(page.sent, [['/account/recover', 'POST', {name: 'Anita', email: 'ana@correo.mx'}]]);
  assert.match(page.elements.estado.textContent, /^Si el nombre y el correo coinciden/);
  assert.equal(page.elements.pedir.hidden, true);
});

test('the link opens the new password form and is forgotten once used', async () => {
  const page = open('recuperar.html', '#t=abc-_1', {status: 200, body: {ok: true, name: 'Anita'}});
  assert.equal(page.elements.pedir.hidden, true);
  assert.equal(page.elements.elegir.hidden, false);
  page.elements.password.value = 'nueva-clave';
  page.elements.repetir.value = 'distinta';
  await page.submit('elegir');
  assert.deepEqual(page.sent, []);
  assert.equal(page.elements.estado.error, true);
  page.elements.repetir.value = 'nueva-clave';
  await page.submit('elegir');
  assert.deepEqual(page.sent, [['/account/reset', 'POST', {token: 'abc-_1', password: 'nueva-clave'}]]);
  assert.match(page.elements.estado.textContent, /Anita/);
  assert.equal(page.location.hash, '');
});

test('refusals, limits and a lost connection are explained and can be retried', async () => {
  for (const [answer, text] of [
    [{status: 400, body: {error: 'Este enlace ya se usó.'}}, /ya se usó/],
    [{status: 429, body: {}}, /Demasiados intentos/],
    [{status: 502, body: {}}, /Inténtalo más tarde/],
    [new TypeError('network'), /No hay conexión/],
  ]) {
    const page = open('correo.html', '#t=abc', answer);
    await page.submit('confirmar');
    assert.match(page.elements.estado.textContent, text);
    assert.equal(page.elements.estado.error, true);
    assert.equal(page.elements.confirmar.hidden, false);
    assert.equal(page.elements.confirmar.button.disabled, false);
  }
});

test('adding an address asks for the password, and confirming it needs a click', async () => {
  const add = open('correo.html', '', {status: 200, body: {ok: true}});
  Object.assign(add.elements.name, {value: 'Beto'});
  Object.assign(add.elements.password, {value: 'clave-123'});
  Object.assign(add.elements.email, {value: 'beto@correo.mx'});
  await add.submit('agregar');
  assert.deepEqual(add.sent, [['/account/email', 'POST', {name: 'Beto', password: 'clave-123', email: 'beto@correo.mx'}]]);
  const confirm = open('correo.html', '#t=xyz', {status: 200, body: {ok: true, name: 'Beto'}});
  assert.deepEqual(confirm.sent, [], 'mail filters open links on their own');
  await confirm.submit('confirmar');
  assert.deepEqual(confirm.sent, [['/account/email/confirm', 'POST', {token: 'xyz'}]]);
});

test('only one form shows at a time, despite form{display:grid} in the shared stylesheet', () => {
  for (const page of ['recuperar.html', 'correo.html']) assert.match(read(page), /<style>\[hidden\]\{display:none!important\}<\/style>/);
});

test('signup offers the address as optional, and the pages ship and are never cached', () => {
  const register = read('register.html');
  assert.match(register, /<label for="email">Correo \(opcional\):<\/label>/);
  assert.doesNotMatch(register.match(/<input id="email"[^>]*>/)[0], /required/);
  assert.match(read('Dockerfile'), /COPY index\.html register\.html recuperar\.html correo\.html reglas\.html/);
  assert.match(read('default.conf'), /\^\/\(index\|register\|recuperar\|correo\|reglas\)\\\.html\$/);
});

test("the game's own forgotten-password link comes to the site", () => {
  const rules = read('index.html').match(/urlRewriteRules: (\[[\s\S]*?\n {4}\]),\n {4}socketProxy:/)[1];
  const list = vm.runInNewContext(rules, {location: {origin: 'https://aipenguins.xyz', pathname: '/', search: ''}});
  const go = url => { const rule = list.find(([pattern]) => pattern.test(url)); return rule ? url.replace(...rule) : url; };
  for (const path of ['es/penguin/forgot-password', 'penguin/forgot-password', 'es/penguin/forgot-password?tracking=1']) {
    assert.equal(go('https://secured.clubpenguin.com/' + path), 'https://aipenguins.xyz/recuperar.html');
  }
  assert.equal(go('https://secured.clubpenguin.com/es/other'), 'https://secured.clubpenguin.com/es/other');
});
