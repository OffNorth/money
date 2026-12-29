// Vérifie le userscript hors navigateur (faux DOM minimal) : devise du ticket, et en-tête + âge envoyés au scanner.
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const posts = [];
const reply = { data: { s: { slug: 'tennis', tournamentList: [{ name: 'T', slug: 't', category: { slug: 'c' }, fixtureList: [{
  id: 'f1', slug: 'a-b', status: 'active', data: { startTime: null, competitors: [{ name: 'A' }, { name: 'B' }] },
  groups: [{ name: 'winner', templates: [{ markets: [{ status: 'active', outcomes: [
    { id: '1', active: true, playable: true, odds: 1.8, name: 'A' }, { id: '2', active: true, playable: true, odds: 2.1, name: 'B' }] }] }] }],
}] }] } } };
const window = {};
const ctx = { window, console, URL: {}, Blob: function () {}, setInterval: () => 0, setTimeout: () => 0, clearInterval: () => {},
  fetch: async () => ({ json: async () => reply }), GM_xmlhttpRequest: (o) => posts.push(o) };
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
const api = window.__stakePrematch;

function el(tag, attrs, children) {
  const e = { tagName: tag, attrs: attrs || {}, childNodes: [], parentElement: null, getAttribute: (a) => (a in e.attrs ? e.attrs[a] : null) };
  for (const c of children || []) {
    if (typeof c === 'string') e.childNodes.push({ nodeType: 3, textContent: c });
    else { c.parentElement = e; c.nodeType = 1; e.childNodes.push(c); }
  }
  e.querySelectorAll = () => e.childNodes.filter((c) => c.nodeType === 1).flatMap((c) => [c, ...c.querySelectorAll('*')]);
  return e;
}
const slip = (...around) => { const input = el('INPUT', { 'aria-label': 'Montant' }); el('BODY', {}, [el('DIV', {}, [el('DIV', {}, [input]), ...around])]); return input; };

assert.strictEqual(api.detectCurrency(slip(el('SPAN', {}, ['$0.00']))), 'USD');
assert.strictEqual(api.detectCurrency(slip(el('SPAN', {}, ['US$ 5']))), 'USD');
assert.strictEqual(api.detectCurrency(slip(el('SVG', { 'data-ds-icon': 'USDT' }))), 'USD');
assert.strictEqual(api.detectCurrency(slip(el('SVG', { 'data-ds-icon': 'SOL' }))), 'SOL');
assert.strictEqual(api.detectCurrency(slip(el('SPAN', {}, ['0.00000000SOL']))), 'SOL');
assert.strictEqual(api.detectCurrency(slip(el('SPAN', {}, ['$1.00']), el('SVG', { title: 'BTC' }))), 'BTC');   // doute : pas de dollar
assert.strictEqual(api.detectCurrency(slip(el('SPAN', {}, ['CA$5']))), 'CA$');
assert.strictEqual(api.detectCurrency(slip(el('SPAN', {}, ['Mise']))), null);

api.cycle().then(() => {
  assert.ok(posts.length > 0);
  assert.strictEqual(posts[0].headers['X-Polystake'], '1');
  const body = JSON.parse(posts[0].data);
  assert.ok(body.age_ms >= 0 && body.matches[0].odds.away === 2.1);
}).catch((e) => { console.error(e); process.exit(1); });
