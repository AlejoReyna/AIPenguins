// Issue #78: the OK button of the game's inactivity notice opens `client_web` from the 2017 client's
// paths.json (http://play.clubpenguin.com/es/), which took the player off the site. Ruffle applies
// urlRewriteRules to navigations too, so the page sends that link back to itself.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const html = readFileSync(resolve(__dirname, '../../containers/web/index.html'), 'utf8');
const source = html.match(/urlRewriteRules: (\[[\s\S]*?\n {4}\]),\n {4}socketProxy:/);

// Same steps as Ruffle 0.7.1 (web/src/navigator.rs): the first rule that matches rewrites the URL.
function navigate(url, page = 'https://aipenguins.xyz/') {
  const rules = vm.runInNewContext(source[1], {location: new URL(page)});
  const rule = rules.find(([pattern]) => url.search(pattern) >= 0);
  return rule ? url.replace(rule[0], rule[1]) : url;
}

test('the inactivity notice returns to this site in every client language', () => {
  assert.ok(source, 'urlRewriteRules in the Ruffle config');
  for (const lang of ['', 'de/', 'en/', 'es/', 'fr/', 'pt/', 'ru/']) {
    assert.equal(navigate(`http://play.clubpenguin.com/${lang}`), 'https://aipenguins.xyz/');
    assert.equal(navigate(`https://play.clubpenguin.com/${lang}`), 'https://aipenguins.xyz/');
  }
});

test('no fragment is left: a URL that only changes the # would not reload the game', () => {
  assert.equal(navigate('http://play.clubpenguin.com/es/#/login/'), 'https://aipenguins.xyz/');
  assert.equal(navigate('http://play.clubpenguin.com/es/', 'https://aipenguins.xyz/#x'), 'https://aipenguins.xyz/');
});

test('the page keeps its host and its language', () => {
  assert.equal(navigate('http://play.clubpenguin.com/', 'http://127.0.0.1:8080/?lang=en'), 'http://127.0.0.1:8080/?lang=en');
  assert.equal(navigate('http://play.clubpenguin.com/', "https://aipenguins.xyz/?a=$&b=$$'"), "https://aipenguins.xyz/?a=$&b=$$%27");
});

test('other URLs are left alone, and localhost still maps to the site', () => {
  for (const url of ['http://play.clubpenguin.com/v2/client/shell.swf', 'http://play.clubpenguin.com.example/es/',
                     'https://example.com/?u=http://play.clubpenguin.com/es/']) {
    assert.equal(navigate(url), url);
  }
  assert.equal(navigate('http://localhost/media/play/'), 'https://aipenguins.xyz/media/play/');
});
