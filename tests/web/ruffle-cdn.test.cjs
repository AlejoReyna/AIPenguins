// Ruffle's ~14 MB .wasm is not cached by Cloudflare, so from the Pi it crawled and iOS on mobile data
// gave up ("failed to load the required .wasm"). The page loads the same pinned 0.7.1 build from jsDelivr,
// with SRI, and falls back to the local copy if the CDN fails.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');

const html = readFileSync(resolve(__dirname, '../../containers/web/index.html'), 'utf8');
const tag = html.match(/<script src="https:\/\/cdn\.jsdelivr\.net\/npm\/@ruffle-rs\/ruffle@([^/]+)\/ruffle\.js"[^>]*><\/script>/);

test('Ruffle comes from jsDelivr pinned to the vendored version, with SRI', () => {
  assert.ok(tag, 'ruffle.js script tag from jsDelivr');
  const vendored = readFileSync(resolve(__dirname, '../../scripts/fetch-sources.py'), 'utf8').match(/ruffle-([\d.]+)-web-selfhosted/)[1];
  assert.equal(tag[1], vendored, 'CDN version must match scripts/fetch-sources.py');
  assert.match(tag[0], /integrity="sha384-[A-Za-z0-9+/=]{64}"/);
  assert.match(tag[0], /crossorigin="anonymous"/);
  assert.match(tag[0], /\sdefer[\s>]/);
});

test('if the CDN fails the page loads the local copy', () => {
  assert.match(tag[0], /onerror="[^"]*\/ruffle\/ruffle\.js[^"]*"/);
  assert.equal((html.match(/<script src="\/ruffle\/ruffle\.js"/g) || []).length, 0, 'no second Ruffle on the happy path');
});

test('the service worker never answers a media request with nothing', () => {
  const sw = readFileSync(resolve(__dirname, '../../containers/web/sw.js'), 'utf8');
  assert.doesNotMatch(sw, /\.catch\(\(\) => cached\)/);
});
