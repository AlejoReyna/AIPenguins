// Issue #67: login hung for 30 s and then blamed Flash Player until the page was reloaded. servers.swf asks for
// servers.xml without waiting; when the client finished booting first, it kept the fallback address of the
// 2017 global_crumbs.swf (127.0.0.1), and Ruffle had no proxy for it, so no socket was ever opened.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const web = resolve(__dirname, '../../containers/web');
const html = readFileSync(resolve(web, 'index.html'), 'utf8');
const source = html.match(/socketProxy: (\[[\s\S]*?\n {4}\])/);
const early = html.match(/const servidoresXml = ([\s\S]*?);\n\n/);
const rule = html.match(/urlRewriteRules\.unshift\(\[(\/\S*servers\\\.xml\S*\/), await servidoresXml\]\)/);
const UNLOADABLE = 'blob:https://aipenguins.xyz/sin-servers-xml';
const fetched = (fetch, setTimeout = () => {}) => vm.runInNewContext(early[1], {
  fetch, setTimeout, Promise, Error, location: {origin: 'https://aipenguins.xyz'}, URL: {createObjectURL: xml => 'blob:' + xml},
});

// Same lookup as Ruffle 0.7.1 (web/src/navigator.rs, connect_socket): first exact host and port.
function proxy(host, port, hostname = 'aipenguins.xyz') {
  const rules = vm.runInNewContext(source[1], {location: {hostname}, socketBase: 'wss://' + hostname});
  return rules.find(rule => rule.host === host && rule.port === port)?.proxyUrl;
}

test('the page asks for servers.xml early and the game reads that copy', async () => {
  const asked = [];
  assert.equal(await fetched(async url => { asked.push(url); return {ok: true, blob: async () => 'xml'}; }), 'blob:xml');
  assert.deepEqual(asked, ['/servers.xml']);
  const pattern = vm.runInNewContext(rule[1]);
  for (const url of ['http://localhost/servers.xml', 'https://aipenguins.xyz//servers.xml?v=1']) assert.match(url, pattern);
  assert.doesNotMatch('http://localhost/media/play/v2/client/servers.swf', pattern);
  assert.ok(html.indexOf(rule[0]) < html.indexOf('.createPlayer()'), 'the rule is ready before the game starts');
});

test('without servers.xml the game keeps its fallback list instead of swapping it halfway', async () => {
  assert.equal(await fetched(async () => ({ok: false, status: 503})), UNLOADABLE);
  assert.equal(await fetched(async () => { throw new TypeError('network'); }), UNLOADABLE);
  assert.equal(await fetched(() => new Promise(() => {}), (fail, ms) => { assert.equal(ms, 5000); fail(); }), UNLOADABLE);
});

test('the client connects with the fallback address it keeps when servers.xml is late', () => {
  assert.equal(proxy('127.0.0.1', 6112), 'wss://aipenguins.xyz/socket/login');
  assert.equal(proxy('127.0.0.1', 9875), 'wss://aipenguins.xyz/socket/world');  // servers[3100]: every language but French
  assert.equal(proxy('127.0.0.1', 9877), 'wss://aipenguins.xyz/socket/world');  // servers[3651]: Spanish
});

test('every address in servers.xml has a proxy', () => {
  const xml = readFileSync(resolve(web, 'default.conf'), 'utf8').match(/<servers>.*<\/servers>/)[0];
  const ports = tag => [...xml.matchAll(new RegExp(`<${tag} [^>]*address="\\$host" port="(\\d+)"`, 'g'))].map(m => Number(m[1]));
  assert.deepEqual(ports('login'), [6112]);
  assert.equal(proxy('aipenguins.xyz', 6112), 'wss://aipenguins.xyz/socket/login');
  assert.ok(ports('server').length > 0);
  for (const port of ports('server')) assert.equal(proxy('aipenguins.xyz', port), 'wss://aipenguins.xyz/socket/world');
});

test('other hosts and ports stay blocked', () => {
  assert.equal(proxy('127.0.0.1', 22), undefined);
  assert.equal(proxy('example.com', 6112), undefined);
});
