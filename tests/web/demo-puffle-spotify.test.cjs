// Demo switch (containers/web/index.html): the puffle and Spotify buttons stay hidden until re-enabled.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');

const html = readFileSync(resolve(__dirname, '../../containers/web/index.html'), 'utf8');

test('puffle and Spotify are hidden by a single reversible switch', () => {
  assert.match(html, /const PUFFLE_SPOTIFY_VISIBLE = false;/);
  assert.match(html, /puffleSpotifyActivo = PUFFLE_SPOTIFY_VISIBLE \|\| pagina\.searchParams\.get\('puffle'\) === '1'/);
  assert.match(html, /if \(!puffleSpotifyActivo\) \{ botonPuffle\.hidden = true; enlaceSpotify\.hidden = true; \}/);
  assert.match(html, /\.bar \[hidden\]\{display:none!important\}/);
});

test('with the switch off, the page does not poll /puffle/', () => {
  const i = html.indexOf('if (puffleSpotifyActivo) {');
  assert.ok(i > 0);
  assert.ok(html.indexOf('refrescar();\n  }', i) > i);
});
