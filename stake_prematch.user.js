// ==UserScript==
// @name         Stake PREMATCH -> scanner surebet (local)
// @namespace    surebet-prematch-local
// @version      0.14
// @description  Toutes les 6 s (sports en parallèle), lit depuis ta page stake.bet la liste des matchs À VENIR (cotes "winner") et l'envoie à ton scanner sur 127.0.0.1:8766. Aucun pari envoyé, aucun identifiant envoyé ; peut ouvrir la page d'un match et PRÉ-REMPLIR le ticket (jamais le clic « Placer le pari »). Indépendant du script live (port 8765).
// @match        https://stake.bet/*
// @run-at       document-start
// @grant        GM_xmlhttpRequest
// @grant        GM_openInTab
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_deleteValue
// @grant        GM_notification
// @grant        unsafeWindow
// @connect      127.0.0.1
// ==/UserScript==
(function () {
  'use strict';
  const W = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
  const SERVER = 'http://127.0.0.1:8766/stake';
  const CYCLE_MS = 6000;             // un tour toutes les 6 s (sports en parallèle) : + ~1-2 s de requête + tick du scanner (3 s) = < 10 s
  const FULL_EVERY = 8;              // les sports SANS match apparié ne sont relus que 1 tour sur 8, soit ~48 s (découverte de nouveaux matchs)
  const TYPE = 'upcoming';           // valeur de SportSearchEnum pour les matchs à venir
  const TOURNAMENTS = 100, FIXTURES = 50;
  // slug Stake de chaque sport
  const SPORTS = ['tennis', 'basketball', 'soccer', 'ice-hockey', 'american-football', 'baseball', 'mma',
                  'dota-2', 'counter-strike', 'league-of-legends', 'valorant'];
  const GRAPHQL = 'https://stake.bet/_api/v1/graphql';
  const api = { sent: 0, cycles: 0, err: {}, counts: {}, sample: null, byId: {}, seenAt: {} };
  W.__stakePrematch = api;

  const QUERY = `query SurebetPrematch($groups: String!, $type: SportSearchEnum!, $sport: String!) {
    s: slugSport(sport: $sport) {
      slug
      tournamentList(type: $type, limit: ${TOURNAMENTS}, offset: 0) {
        name
        slug
        category { slug }
        fixtureList(type: $type, limit: ${FIXTURES}) {
          id
          slug
          status
          data {
            __typename
            ... on SportFixtureDataMatch { startTime competitors { name } }
            ... on SportFixtureDataOutright { isOutright }
          }
          groups(groups: [$groups], status: [active]) {
            name
            templates(limit: 10, includeEmpty: true) {
              extId
              markets(limit: 1) { id status outcomes { id active playable odds name } }
            }
          }
        }
      }
    }
  }`;

  // Associe les issues du marché aux équipes (comme le script live : repli sur l'ordre si les noms diffèrent).
  // Renvoie { odds: {home, away, [draw]}, ids: {home, away, [draw]} } : les cotes ET les identifiants d'issue Stake.
  function mapOutcomes(outs, comps) {
    if (!outs.length || outs.some((o) => !o.active || !o.playable || !(o.odds > 1))) return null;
    const c0 = comps[0].name, c1 = comps[1].name;
    let sides;
    if (outs.length === 2) {
      const [a, b] = outs;
      const natural = a.name === c0 || b.name === c1;
      const swapped = a.name === c1 || b.name === c0;
      sides = swapped && !natural ? { home: b, away: a } : { home: a, away: b };
    } else if (outs.length === 3) {
      sides = {};
      for (const o of outs) sides[o.name === c0 ? 'home' : o.name === c1 ? 'away' : 'draw'] = o;
      if (Object.keys(sides).length !== 3) sides = { home: outs[0], draw: outs[1], away: outs[2] };   // ordre 1 / X / 2
    } else return null;
    const odds = {}, ids = {}, names = {};
    for (const [k, o] of Object.entries(sides)) { odds[k] = o.odds; ids[k] = o.id; names[k] = o.name; }
    return { odds, ids, names };
  }

  function ingest(json) {
    const out = [];
    const sp = json && json.data && json.data.s;
    if (!sp) return out;
    for (const t of sp.tournamentList || []) {
      for (const f of t.fixtureList || []) {
        const comps = f.data && f.data.competitors;
        if (!comps || comps.length !== 2 || f.data.isOutright || f.status === 'live') continue;
        let market = null;
        for (const g of f.groups || []) {
          if (g.name !== 'winner') continue;
          for (const tpl of g.templates || []) for (const m of tpl.markets || []) market = market || m;
        }
        if (!market || market.status !== 'active') continue;
        const mo = mapOutcomes(market.outcomes || [], comps);
        if (!mo || !mo.odds.home || !mo.odds.away) continue;
        const cat = t.category && t.category.slug;
        // adresse de la page du match : /fr/sports/<sport>/<catégorie>/<tournoi>/<id-équipes>/markets/all
        const url = (cat && t.slug && f.slug) ? 'https://stake.bet/fr/sports/' + sp.slug + '/' + cat + '/' + t.slug + '/' + f.slug + '/markets/all' : null;
        const m = { id: f.id, sport: sp.slug, tournament: t.name || '', start: f.data.startTime || null,
                    home: comps[0].name, away: comps[1].name, odds: mo.odds, outcome_ids: mo.ids, outcome_names: mo.names, url };
        api.byId[f.id] = m;
        api.seenAt[f.id] = Date.now();
        out.push(m);
      }
    }
    return out;
  }
  api.ingest = ingest;

  let hot = null;                    // sports à relire à chaque tour (donnés par le scanner en réponse) ; null = tous
  // Le scanner peut demander d'OUVRIR la page d'un match (quand une jambe Polymarket est prise) : un simple onglet, rien n'est cliqué ni envoyé.
  // Garde-fous : seulement des adresses https://stake.bet/..., et jamais deux fois la même en 2 minutes.
  api.opened = {};
  function openMatch(url, prefill) {
    if (typeof url !== 'string' || url.indexOf('https://stake.bet/') !== 0) return;
    if (api.opened[url] && Date.now() - api.opened[url] < 120000) return;
    api.opened[url] = Date.now();
    try {
      if (prefill && typeof GM_setValue === 'function') GM_setValue('surebet_prefill', JSON.stringify({ url, prefill, at: Date.now() }));
      GM_openInTab(url, { active: true, insert: true });
    } catch (e) { api.openErr = String(e); }
  }
  api.openMatch = openMatch;
  function send(matches, t0) {
    if (!matches.length) return;
    api.sent += matches.length;
    if (W.__STAKE_TEST) { api.last = matches; return; }
    GM_xmlhttpRequest({ method: 'POST', url: SERVER,
                        data: JSON.stringify({ ts: Date.now(), age_ms: Date.now() - t0, cycle_ms: api.cycleMs || null, gap_ms: api.gapMs || null, matches }),
                        headers: { 'Content-Type': 'application/json', 'X-Polystake': '1' },   // en-tête exigé par le scanner (une page web ne peut pas l'envoyer)
                        onload: (r) => {
                          api.postOk = (api.postOk || 0) + 1; api.postStatus = r.status;
                          try {
                            const j = JSON.parse(r.responseText);
                            if (Array.isArray(j.sports)) hot = j.sports.length ? j.sports : null;
                            if (Array.isArray(j.open)) j.open.forEach((u) => openMatch(u, j.prefill && j.prefill[u]));
                          } catch (e) {}
                        },
                        onerror: (e) => { api.postErr = (api.postErr || 0) + 1; api.postLastErr = 'erreur réseau/permission vers ' + SERVER; },
                        ontimeout: () => { api.postErr = (api.postErr || 0) + 1; api.postLastErr = 'timeout'; } });
  }

  async function fetchSport(sport) {
    const t0 = Date.now();             // âge des cotes compté depuis le DÉBUT de la lecture
    try {
      const res = await fetch(GRAPHQL, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-language': 'fr', 'x-operation-name': 'SurebetPrematch', 'x-operation-type': 'query' },
        body: JSON.stringify({ query: QUERY, variables: { groups: 'winner', type: TYPE, sport } }),
      });
      const json = await res.json();
      if (json.errors) api.err[sport] = JSON.stringify(json.errors).slice(0, 300); else delete api.err[sport];
      const matches = ingest(json);
      api.counts[sport] = matches.length;
      if (matches.length && !api.sample) api.sample = matches[0];
      send(matches, t0);
    } catch (e) { api.err[sport] = String(e); }
  }

  let busy = false, cycleNo = 0, lastStart = 0;
  async function cycle() {
    if (busy) return;                  // un tour plus long que 6 s : on n'empile pas
    busy = true;
    const t0 = Date.now();
    api.gapMs = lastStart ? t0 - lastStart : null;     // écart réel entre deux relectures (>> 6 s = onglet ralenti par Chrome)
    if (api.gapMs !== null) api.maxGapMs = Math.max(api.maxGapMs || 0, api.gapMs);
    lastStart = t0;
    try {
      const list = SPORTS.filter((s) => !hot || hot.includes(s) || cycleNo % FULL_EVERY === 0);
      await Promise.all(list.map(fetchSport));
      api.cycleMs = Date.now() - t0;
      api.maxCycleMs = Math.max(api.maxCycleMs || 0, api.cycleMs);
      api.lastSports = list;
      api.cycles++; cycleNo++;
    } finally { busy = false; }
  }
  api.cycle = cycle;

  // Chrome ralentit les minuteurs d'un onglet caché/en arrière-plan (une exécution par minute). Un Web Worker donne le
  // « top » toutes les CYCLE_MS sans ce ralentissement. Filet de sécurité : si le Worker est bloqué par la page (CSP) ou
  // muet, le minuteur normal ci-dessous continue de fonctionner (api.ticker / api.tickerErr le disent).
  function tick() { if (!busy && Date.now() - lastStart >= CYCLE_MS * 0.8) cycle(); }
  api.tick = tick;
  api.ticker = 'interval';
  try {
    const url = URL.createObjectURL(new Blob(['setInterval(function(){postMessage(1)},' + CYCLE_MS + ');'], { type: 'text/javascript' }));
    const w = new Worker(url);
    w.onmessage = tick;
    w.onerror = (e) => { api.tickerErr = 'Worker bloqué : repli sur le minuteur normal (' + ((e && e.message) || 'erreur') + ')'; api.ticker = 'interval'; };
    api.ticker = 'worker';
  } catch (e) { api.tickerErr = 'Worker impossible : ' + String(e); }
  setInterval(tick, CYCLE_MS);
  setTimeout(cycle, 3000);

  // ---- Diagnostic LECTURE SEULE : retrouver les champs qui donnent l'ADRESSE d'un match Stake ---------------------------
  // Console :  JSON.stringify(await __stakePrematch.discover('soccer'))   puis copie le résultat (ce sont des noms de champs
  // et des exemples publics de matchs ; aucune donnée personnelle). N'envoie aucune requête de pari.
  async function gql(query, variables) {
    const res = await fetch(GRAPHQL, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-language': 'fr', 'x-operation-name': 'SurebetDiscover', 'x-operation-type': 'query' },
      body: JSON.stringify({ query, variables }),
    });
    return res.json();
  }
  api.discover = async (sport) => {
    sport = sport || 'soccer';
    const out = { sport, introspection: {}, tests: {} };
    // 1. introspection (si Stake l'autorise) : liste complète des champs
    for (const name of ['SportFixture', 'SportTournament', 'SportCategory', 'Sport']) {
      try {
        const j = await gql('{ __type(name: "' + name + '") { fields { name } } }');
        const f = j && j.data && j.data.__type && j.data.__type.fields;
        out.introspection[name] = f ? f.map((x) => x.name) : (j && j.errors ? 'refusé : ' + String(j.errors[0].message).slice(0, 80) : 'type inconnu');
      } catch (e) { out.introspection[name] = 'erreur : ' + String(e).slice(0, 80); }
    }
    // 2. champs candidats essayés un par un sur 1 tournoi / 1 match (une requête qui échoue n'affecte pas les autres)
    const tryField = async (label, tSel, fSel) => {
      const q = 'query($type: SportSearchEnum!, $sport: String!) { s: slugSport(sport: $sport) { slug tournamentList(type: $type, limit: 1, offset: 0) { name ' + tSel +
                ' fixtureList(type: $type, limit: 1) { id ' + fSel + ' } } } }';
      try {
        const j = await gql(q, { type: TYPE, sport });
        if (j.errors) { out.tests[label] = 'non : ' + String(j.errors[0].message).slice(0, 70); return; }
        const t0 = j.data && j.data.s && j.data.s.tournamentList && j.data.s.tournamentList[0];
        const f0 = t0 && t0.fixtureList && t0.fixtureList[0];
        out.tests[label] = 'OUI : ' + JSON.stringify(fSel ? (f0 || {}) : Object.assign({}, t0, { fixtureList: undefined })).slice(0, 220);
      } catch (e) { out.tests[label] = 'erreur : ' + String(e).slice(0, 70); }
    };
    for (const f of ['slug', 'extId', 'externalId', 'name', 'url', 'path']) await tryField('fixture.' + f, '', f);
    for (const f of ['slug', 'category { name slug }', 'category { slug sport { slug } }']) await tryField('tournament.' + f, f, '');
    out.exemple = Object.values(api.byId).filter((m) => m.sport === sport).slice(0, 1).map((m) => ({ id: m.id, home: m.home, away: m.away, tournament: m.tournament }));
    console.log('[discover]', out);
    return out;
  };

  // ---- PRÉ-REMPLISSAGE du ticket sur la page d'un match (le clic « Placer le pari » reste TOUJOURS le tien) -------------
  // Le script : (1) clique sur le bouton de l'issue (data-testid="fixture-outcome", aria-label = nom de l'issue) SI la cote affichée
  // correspond à celle attendue ; (2) saisit la mise dans le champ du ticket. Il ne touche à aucun autre bouton.
  const numbers = (s) => (String(s).replace(/,/g, '.').match(/\d+(?:\.\d+)?/g) || []).map(Number);
  function findOutcomeButton(doc, name, expectedOdds) {
    const want = String(name || '').trim().toLowerCase();
    const same = Array.from(doc.querySelectorAll('button[data-testid="fixture-outcome"]'))
      .filter((b) => String(b.getAttribute('aria-label') || '').trim().toLowerCase() === want);
    if (!same.length) return null;
    // plusieurs marchés portent les mêmes noms (ex. « remboursé si nul ») : on garde celui dont la cote affichée correspond
    for (const b of same) {
      const shown = numbers(b.textContent).filter((x) => x > 1);
      const s = shown.length ? shown[shown.length - 1] : null;
      if (s !== null && s >= expectedOdds - 0.005 && s <= expectedOdds * 1.15) return { button: b, shown: s };
    }
    const first = numbers(same[0].textContent).filter((x) => x > 1);
    return { button: null, mismatch: true, shown: first.length ? first[first.length - 1] : null };
  }
  function findAmountInput(doc) {
    const visible = (e) => !!(e && (e.offsetParent !== null || (e.getClientRects && e.getClientRects().length)));
    const bad = ['hidden', 'checkbox', 'radio', 'search', 'email', 'password', 'file', 'submit', 'button'];
    const inputs = Array.from(doc.querySelectorAll('input')).filter((i) => visible(i) && bad.indexOf(i.type) === -1);
    const score = (i) => {
      const meta = [i.getAttribute('data-testid'), i.getAttribute('aria-label'), i.name, i.placeholder, i.id].join(' ').toLowerCase();
      let s = 0;
      if (/amount|montant|mise|stake|bet/.test(meta)) s += 3;
      if (i.type === 'number' || i.getAttribute('inputmode') === 'decimal') s += 2;
      if (i.closest && i.closest('[class*="betslip" i],[data-testid*="betslip" i],[class*="slip" i]')) s += 2;
      return s;
    };
    inputs.sort((a, b) => score(b) - score(a));
    return inputs.length && score(inputs[0]) > 0 ? inputs[0] : null;
  }
  // Devise du champ de mise : 'USD' (dollar ou stablecoin), un autre code, ou null si on ne sait pas. On remonte du champ vers le ticket et on
  // s'arrête au premier niveau qui affiche une devise. En cas de doute on ne remplit PAS : 5.20 saisi dans un ticket en SOL = 5,20 SOL.
  const OTHER_MONEY = /(?<![A-Za-z])(BTC|ETH|SOL|LTC|DOGE|BCH|XRP|TRX|EOS|BNB|ADA|SHIB|POL|LINK|UNI|TRUMP|EUR|GBP|CAD|AUD|JPY|BRL|INR|MXN|ARS|CLP|PEN|TRY|KRW|IDR|VND|DKK|PLN|CNY|RUB|NGN)(?![A-Za-z])|[€£¥₹₽₩]|(?<![A-Za-z])(?!US\$)[A-Z]{1,2}\$/;
  const DOLLAR = /\$|(?<![A-Za-z])(USD|USDT|USDC|BUSD|DAI)(?![A-Za-z])/;
  function detectCurrency(input) {
    const ATTRS = ['data-ds-icon', 'aria-label', 'title', 'alt', 'placeholder', 'data-currency'];
    const read = (e) => ATTRS.map((a) => (e.getAttribute && e.getAttribute(a)) || '')
      .concat(Array.from(e.childNodes || []).filter((n) => n.nodeType === 3).map((n) => n.textContent)).join(' ');
    let el = input, txt = read(input);
    for (let i = 0; i < 7; i++) {
      const other = txt.match(OTHER_MONEY);
      if (other) return other[0].toUpperCase();
      if (DOLLAR.test(txt)) return 'USD';
      el = el.parentElement;
      if (!el || el.tagName === 'BODY') return null;
      txt = [read(el)].concat(Array.from(el.querySelectorAll('*')).map(read)).join(' ');
    }
    return null;
  }
  function fillAmount(input, value) {
    // setter natif du prototype (contourne le suivi de valeur des frameworks) ; repli sur l'assignation simple
    let proto = Object.getPrototypeOf(input), desc = null;
    while (proto && !desc) { desc = Object.getOwnPropertyDescriptor(proto, 'value'); proto = Object.getPrototypeOf(proto); }
    if (desc && desc.set) desc.set.call(input, String(value)); else input.value = String(value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function banner(doc, text, ok) {
    try {
      let el = doc.getElementById('surebet-banner');
      if (!el) {
        el = doc.createElement('div'); el.id = 'surebet-banner';
        el.setAttribute('style', 'position:fixed;top:12px;right:12px;z-index:2147483647;max-width:340px;padding:10px 14px;border-radius:8px;font:600 13px/1.4 system-ui,sans-serif;color:#fff;box-shadow:0 4px 18px rgba(0,0,0,.45)');
        (doc.body || doc.documentElement).appendChild(el);
      }
      el.style.background = ok ? '#0b7a3b' : '#a32020';
      el.textContent = text;
    } catch (e) { /* bandeau facultatif */ }
  }
  // Attirer l'attention (un script ne peut pas amener Chrome devant les autres applications) : notification Windows cliquable,
  // titre d'onglet qui clignote, bip court (le navigateur peut bloquer le son : sans importance). Tout est facultatif.
  function alertUser(doc, title, text) {
    try { if (typeof GM_notification === 'function') GM_notification({ title, text, timeout: 30000, highlight: true, onclick: () => { try { window.focus(); } catch (e) {} } }); } catch (e) { /* facultatif */ }
    try {
      const base = String(doc.title || '').replace(/^(?:🔔|⏰) [^|]*\| /, '');
      let n = 0;
      if (api.titleTimer) clearInterval(api.titleTimer);
      api.titleTimer = setInterval(() => { doc.title = (n++ % 2 ? '⏰ ' : '🔔 ') + title + ' | ' + base; if (n > 40) { clearInterval(api.titleTimer); doc.title = base; } }, 800);
    } catch (e) { /* facultatif */ }
    try {
      const AC = (typeof window !== 'undefined') && (window.AudioContext || window.webkitAudioContext);
      if (AC) {
        const ctx = new AC(), o = ctx.createOscillator(), g = ctx.createGain();
        o.connect(g); g.connect(ctx.destination); o.frequency.value = 880; g.gain.value = 0.12;
        o.start(); o.stop(ctx.currentTime + 0.35);
      }
    } catch (e) { /* facultatif */ }
  }
  api.alertUser = alertUser;
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  async function until(fn, ms, every) {
    const end = Date.now() + ms;
    for (;;) { const v = fn(); if (v) return v; if (Date.now() > end) return null; await wait(every || 300); }
  }
  api.findOutcomeButton = findOutcomeButton; api.findAmountInput = findAmountInput; api.fillAmount = fillAmount; api.detectCurrency = detectCurrency;
  api.doPrefill = async (doc, pf) => {
    doc = doc || document;
    const rep = { outcome: pf.outcome, odds: pf.odds, amount_usd: pf.amount_usd, selected: false, filled: false, note: '' };
    api.prefillReport = rep;
    banner(doc, 'Surebet : préparation du ticket… (' + pf.outcome + ')', true);
    const hit = await until(() => { const r = findOutcomeButton(doc, pf.outcome, pf.odds); return r && (r.button || r.mismatch) ? r : null; }, 15000);
    if (!hit) { rep.note = 'bouton de l\'issue introuvable'; banner(doc, 'Surebet : bouton « ' + pf.outcome + ' » introuvable — rien n\'a été fait.', false); alertUser(doc, 'SUREBET : à vérifier', 'bouton « ' + pf.outcome + ' » introuvable'); return rep; }
    if (!hit.button) {
      rep.note = 'cote affichée ' + hit.shown + ' ≠ attendue ' + pf.odds;
      banner(doc, 'Surebet : la cote affichée (' + hit.shown + ') ne correspond plus à ' + pf.odds + ' — rien n\'a été fait, vérifie à la main.', false);
      alertUser(doc, 'SUREBET : cote changée', pf.outcome + ' affiché ' + hit.shown + ' ≠ ' + pf.odds + ' — vérifie à la main');
      return rep;
    }
    if (hit.button.getAttribute('data-testid') !== 'fixture-outcome') return rep;      // garde-fou : jamais un autre bouton
    hit.button.click();
    rep.selected = true;
    const input = await until(() => findAmountInput(doc), 8000);
    if (!input) {
      rep.note = 'champ de mise introuvable';
      banner(doc, 'Surebet : issue « ' + pf.outcome + ' » sélectionnée. Saisis la mise toi-même : ' + pf.amount_usd + ' $ (champ introuvable).', false);
      alertUser(doc, 'SUREBET : saisis la mise', pf.outcome + ' sélectionnée · mise ' + pf.amount_usd + ' $');
      return rep;
    }
    rep.currency = detectCurrency(input);
    if (rep.currency !== 'USD') {
      rep.note = 'devise du ticket : ' + (rep.currency || 'inconnue');
      banner(doc, 'Surebet : issue « ' + pf.outcome + ' » sélectionnée, mise NON saisie (devise du ticket : ' + (rep.currency || 'inconnue') + '). Mise à saisir : l\'équivalent de ' + pf.amount_usd + ' $ · cote ≥ ' + pf.odds + '.', false);
      alertUser(doc, 'SUREBET : saisis la mise', pf.outcome + ' · équivalent de ' + pf.amount_usd + ' $ · cote ≥ ' + pf.odds);
      return rep;
    }
    fillAmount(input, pf.amount_usd);
    rep.filled = true;
    banner(doc, 'Surebet prêt : « ' + pf.outcome + ' » · mise ' + pf.amount_usd + ' $ · cote ≥ ' + pf.odds + ' → vérifie, puis appuie sur Parier.', true);
    alertUser(doc, 'SUREBET PRÊT', pf.outcome + ' · mise ' + pf.amount_usd + ' $ · cote ≥ ' + pf.odds + ' → appuie sur Parier');
    return rep;
  };
  // Aide au diagnostic : décrit (sans valeurs) les champs de saisie visibles ; à lancer sur la page d'un match après avoir cliqué une cote.
  api.prefillProbe = (doc) => {
    doc = doc || document;
    return Array.from(doc.querySelectorAll('input')).map((i) => ({
      type: i.type, testid: i.getAttribute('data-testid'), aria: i.getAttribute('aria-label'), name: i.name, placeholder: i.placeholder,
      inputmode: i.getAttribute('inputmode'), id: i.id, cls: String(i.className).slice(0, 60), visible: !!(i.offsetParent !== null),
    }));
  };
  // Nouvel onglet ouvert par le scanner : lire l'instruction mémorisée et l'exécuter une seule fois (valable 90 s, même page).
  function pendingPrefill() {
    try {
      if (typeof GM_getValue !== 'function') return null;
      const raw = GM_getValue('surebet_prefill', '');
      if (!raw) return null;
      const d = JSON.parse(raw);
      if (Date.now() - d.at > 90000) { GM_deleteValue('surebet_prefill'); return null; }
      const strip = (u) => String(u).split('#')[0].split('?')[0];
      if (strip(location.href) !== strip(d.url)) return null;
      GM_deleteValue('surebet_prefill');
      return d.prefill;
    } catch (e) { return null; }
  }
  try {
    const pf = typeof location !== 'undefined' ? pendingPrefill() : null;
    if (pf) {
      const go = () => api.doPrefill(document, pf).then((r) => console.log('[prefill]', r)).catch((e) => console.error('[prefill]', e));
      if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', go); else go();
    }
  } catch (e) { /* jamais gêner la page */ }
})();
