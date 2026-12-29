"""Scanner surebet PREMATCH Polymarket x Stake. Papier par défaut : aucun ordre, aucun argent (ordres réels seulement avec --live-poly).
Lance ce script, laisse le userscript stake_prematch.user.js tourner dans ton navigateur (stake.bet ouvert).

    python scan.py                  # boucle
    python scan.py --once           # un seul tour
    python scan.py --min-margin 0.01 --tick 10

Rythmes : liste des matchs Polymarket toutes les 10 min ; carnets Polymarket à chaque tick (3 s) ; cotes Stake poussées par le
navigateur toutes les 6 s.
Un surebet n'est envoyé qu'UNE SEULE FOIS sur Discord (mémorisé dans data/alerts_sent.json).
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import os
import pathlib
import threading
import time
import traceback
from collections import Counter

import notify
from logger import configure as configure_logger, log
import pm_prematch as pm
from arb import Leg, best_cover
from bankroll import Bankroll
from live_sequence import wait_fresh_odds
from names import match_pair, norm, set_aliases
from stake_feed import StakeFeed, StakeMatch

DATA = pathlib.Path(__file__).parent / "data"
ALIASES_FILE = pathlib.Path(__file__).parent / "aliases.json"
TIME_TOL = dt.timedelta(hours=2)       # écart max d'heure de début entre Stake et Polymarket
SUSPECT_MARGIN = 0.08                  # au-delà : probablement un faux appariement -> signalé
SLOW_GAP = 15.0                        # secondes : écart entre deux relectures Stake au-delà duquel on signale un onglet ralenti
SIM_METHOD = 2                         # version de la simulation : seuls les essais de cette version comptent dans les statistiques
FRESH_LIMIT = 10.0                     # secondes : âge max voulu des cotes (Stake et Polymarket) des matchs appariés
try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Europe/Amsterdam")
except Exception:                      # pas de base de fuseaux : on reste en UTC
    LOCAL_TZ = dt.timezone.utc


# ---------------------------------------------------------------- appariement
def match_games(games: list[pm.PolyGame], stake: list[StakeMatch], thr: float = 0.85):
    """Associe les matchs Polymarket et Stake, UN POUR UN. Renvoie [(game, stake_match, mapping, qualité)].
    Garde-fous contre les faux appariements (deux matchs entre les mêmes équipes, ex. aller/retour NHL) :
     - même sport des deux côtés quand il est connu (les mêmes équipes esport jouent à Dota 2 ET à Counter-Strike) ;
     - heure de début : Stake et Polymarket à moins de TIME_TOL l'un de l'autre quand l'heure Stake est connue ;
     - un match Stake ne peut aller qu'à UN match Polymarket, et inversement ;
     - plusieurs candidats aussi bons des deux côtés (heure Stake inconnue, p. ex.) : on n'apparie PAS."""
    cands: dict[tuple[str, str], tuple] = {}
    by_g: dict[str, list] = {}
    by_s: dict[str, list] = {}
    for g in games:
        for s in stake:
            if s.start is not None and abs(s.start - g.start) > TIME_TOL:
                continue
            if g.stake_sport and g.stake_sport != s.sport:
                continue
            if ("draw" in s.odds) != g.has_draw:       # marchés incompatibles (1X2 vs 2 issues)
                continue
            r = match_pair(g.names, s.home, s.away, thr)
            if r:
                cands[(g.id, s.id)] = (g, s, r[0], r[1])
                by_g.setdefault(g.id, []).append((r[1], s.id))
                by_s.setdefault(s.id, []).append((r[1], g.id))

    def best(lst):
        """Meilleur candidat, ou None si le 2e est presque aussi bon (ambigu)."""
        lst = sorted(lst, key=lambda c: -c[0])
        if len(lst) > 1 and lst[0][0] - lst[1][0] < 0.03:
            return None
        return lst[0][1]

    best_s = {gid: best(l) for gid, l in by_g.items()}     # pour chaque match Polymarket : son match Stake
    best_g = {sid: best(l) for sid, l in by_s.items()}     # pour chaque match Stake : son match Polymarket
    out = []
    for (gid, sid), c in cands.items():
        if best_s.get(gid) == sid and best_g.get(sid) == gid:   # choix mutuel et sans ambiguïté
            out.append(c)
    return out


def load_aliases(path: pathlib.Path = ALIASES_FILE) -> int:
    """aliases.json : {"nom côté Stake": "nom côté Polymarket"}. Créé avec un exemple s'il n'existe pas."""
    if not path.exists():
        path.write_text(json.dumps({"_exemple": "clés commençant par _ ignorées",
                                    "Man Utd": "Manchester United"}, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        pairs = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"  aliases.json illisible ({e}) : ignoré")
        pairs = {}
    set_aliases({k: v for k, v in pairs.items() if isinstance(v, str)})
    return sum(1 for k in pairs if not k.startswith("_"))


def _tokens(*names: str) -> set:
    return {tok for n in names for tok in norm(n).split() if len(tok) > 2}


def matching_report(games, stake, matched, thr: float = 0.85) -> dict:
    """Aide à repérer les noms qui diffèrent : appariés douteux + matchs Stake presque appariés (near-miss)
    + matchs refusés uniquement à cause de l'écart d'heure de début (time_misses)."""
    matched_ids = {s.id for _, s, _, _ in matched}
    doubtful = [{"quality": round(q, 3), "poly": g.title, "stake": f"{s.home} vs {s.away}", "stake_tournament": s.tournament,
                 "start": g.start.isoformat(timespec="minutes"),
                 "stake_start": s.start.isoformat(timespec="minutes") if s.start else None}
                for g, s, _, q in matched if q < 0.95]
    gtok = {g.id: _tokens(*g.names) for g in games}
    near, time_misses = [], []
    for s in stake:
        if s.id in matched_ids:
            continue
        stok = _tokens(s.home, s.away)
        best = tmiss = None
        for g in games:
            if not (stok & gtok[g.id]) or (g.stake_sport and g.stake_sport != s.sport):      # aucun mot en commun, ou autre sport
                continue
            r = match_pair(g.names, s.home, s.away, 0.0)
            if not r:
                continue
            gap = abs(s.start - g.start) if s.start is not None else None
            if gap is not None and gap > TIME_TOL:
                if r[1] >= thr and (tmiss is None or gap < tmiss[0]):
                    tmiss = (gap, g, r[1])
                continue
            if best is None or r[1] > best[0]:
                best = (r[1], g)
        if best and best[0] >= 0.5:
            g = best[1]
            reason = ("marché 1X2 vs 2 issues" if ("draw" in s.odds) != g.has_draw
                      else "ambigu (2 candidats proches)" if best[0] >= thr else "noms trop différents")
            near.append({"score": round(best[0], 3), "reason": reason, "stake": f"{s.home} vs {s.away}",
                         "stake_tournament": s.tournament, "poly": g.title, "poly_names": g.names,
                         "start": g.start.isoformat(timespec="minutes"),
                         "alias_a_ajouter": {s.home: "?", s.away: "?"}})
        elif tmiss:
            gap, g, q = tmiss
            time_misses.append({"gap_hours": round(gap.total_seconds() / 3600, 2), "stake": f"{s.home} vs {s.away}",
                                "stake_tournament": s.tournament, "poly": g.title,
                                "stake_start": s.start.isoformat(timespec="minutes"),
                                "poly_start": g.start.isoformat(timespec="minutes"), "name_quality": round(q, 3)})
    near.sort(key=lambda d: -d["score"])
    time_misses.sort(key=lambda d: d["gap_hours"])
    return {"stake_total": len(stake), "matched": len(matched), "stake_unmatched": len(stake) - len(matched),
            "doubtful_matches": sorted(doubtful, key=lambda d: d["quality"]), "near_misses": near,
            "time_misses": time_misses}


# ---------------------------------------------------------------- simulation de la séquence (papier)
def _fee(price: float, rate: float, exp: float) -> float:
    return rate * (price * (1 - price)) ** exp


def sim_outcome(job: dict, asks: list, bids: list, stake_odds_now, stake_age: float | None, max_stake_age: float = 10.0) -> dict:
    """Rejoue sur le papier la séquence « Polymarket d'abord, Stake ~3 s après » avec les prix de l'instant :
     1. ordre Polymarket « tout ou rien » au prix limite détecté (job['price']) : rempli seulement si le carnet a ASSEZ de parts à ce prix ou moins ;
     2. si rempli et cote Stake >= cote détectée : OK (marge réelle recalculée : mise Stake = parts / cote Stake) ;
     3. si rempli mais cote Stake plus basse (ou inconnue/périmée) : revente de la jambe Polymarket dans les offres d'achat (perte = coût - produit).
    Pur et testable : aucune requête réseau ici."""
    n = job["shares"]
    limit = job["price"] + 1e-9
    got, cost = 0.0, 0.0
    for price, size in asks:
        if price > limit or got >= n:
            break
        take = min(size, n - got)
        cost += take * (price + _fee(price, job["fee_rate"], job["fee_exp"]))
        got += take
    best_ask = asks[0][0] if asks else None
    base = {"shares": round(n, 3), "limit_price": job["price"], "best_ask_now": best_ask,
            "odds_detected": job["odds_detected"], "stake_odds_now": stake_odds_now}
    if got + 1e-9 < n:                                   # « tout ou rien » : pas assez de parts au prix limite
        return {**base, "result": "poly_non_rempli", "filled_shares": round(got, 3), "loss": 0.0}
    avg_cost = cost / n
    stale = stake_odds_now is None or stake_age is None or stake_age > max_stake_age
    if not stale and stake_odds_now >= job["odds_detected"] - 1e-9:
        x = n / stake_odds_now                           # mise Stake pour que les deux jambes paient autant
        margin = n / (cost + x) - 1
        return {**base, "result": "ok", "poly_avg_cost": round(avg_cost, 5), "margin_real": round(margin, 5),
                "margin_detected": job["margin_detected"], "stake_amount": round(x, 2), "loss": 0.0}
    sold, proceeds = 0.0, 0.0                            # revente dans les offres d'achat
    for price, size in bids:
        if sold >= n:
            break
        take = min(size, n - sold)
        proceeds += take * (price - _fee(price, job["fee_rate"], job["fee_exp"]))
        sold += take
    loss = avg_cost * sold - proceeds
    res = "stake_baisse_revente" if sold + 1e-9 >= n else "stake_baisse_revente_partielle"
    if stale:
        res = res.replace("stake_baisse", "stake_inconnu")
    return {**base, "result": res, "poly_avg_cost": round(avg_cost, 5), "sold_shares": round(sold, 3),
            "unsold_shares": round(n - sold, 3), "loss": round(loss, 4)}


# ---------------------------------------------------------------- surebets
def stake_legs(g: pm.PolyGame, s: StakeMatch, mapping: dict) -> list[Leg]:
    legs = []
    for side, odds in s.odds.items():
        if side == "draw":
            if not g.has_draw:
                continue
            covers, label = frozenset({"Draw"}), "Stake Nul"
        else:
            name = mapping[side]
            covers, label = frozenset({name}), f"Stake {name}"
        legs.append(Leg("stake", label, covers, odds,
                        ref={"stake_id": s.id, "side": side, "outcome_id": s.outcome_ids.get(side)}))
    return legs


def evaluate(matched, asks):
    """Pour chaque match apparié : meilleure couverture à 2 paris max (Stake + Polymarket). Marge peut être négative."""
    rows = []
    for g, s, mapping, q in matched:
        legs = pm.game_legs(g, asks) + stake_legs(g, s, mapping)
        opp = best_cover(g.omega, legs, max_legs=2, cross_only=True)
        if opp:
            rows.append((g, s, q, opp))
    return rows


def arb_key(g, s, opp) -> str:
    return f"{g.id}|{s.id}|{'/'.join(sorted(l.label for l in opp.legs))}"


def fmt_row(g, s, q, opp, mins_to_start):
    legs = " + ".join(f"{l.platform[:2].upper()} {l.label} @{l.odds:.3f}" for l in opp.legs)
    flag = "  [SUSPECT]" if opp.margin > SUSPECT_MARGIN else ""
    return (f"{opp.margin * 100:+6.2f}%  {g.title[:48]:48}  {legs}  max~{opp.max_stake:.0f}$  "
            f"q={q:.2f}  T-{mins_to_start / 60:.1f}h{flag}")


def row_dict(g, s, q, opp, now):
    return {
        "ts": now.isoformat(timespec="seconds"), "margin": round(opp.margin, 5), "title": g.title, "sport": g.sport,
        "start": g.start.isoformat(timespec="minutes"), "poly_slug": g.slug, "stake_id": s.id,
        "stake_names": [s.home, s.away], "stake_tournament": s.tournament,
        "stake_start": s.start.isoformat(timespec="minutes") if s.start else None,
        "stake_url": s.url or None, "match_quality": round(q, 3),
        "max_stake_usd": round(opp.max_stake, 2), "suspect": opp.margin > SUSPECT_MARGIN,
        "legs": [{"platform": l.platform, "label": l.label, "odds": round(l.odds, 4), "fraction": round(f, 4),
                  "ref": l.ref} for l, f in zip(opp.legs, opp.fractions)],
    }


def alert_text(g, s, q, opp, now, stake: float | None = None, reason: str = "", bank_status: str = "",
               prev: tuple | None = None) -> str:
    """Message Discord : marge, mise conseillée (règles bankroll) et mise maximale possible
    (limitée par la profondeur Polymarket au meilleur prix). prev = (déjà engagé, meilleure marge prise) si re-entrée."""
    S = stake if stake else 0.0
    lines = [f"**{'RE-ENTRÉE' if prev else 'SUREBET'} {opp.margin * 100:+.2f} %** — {g.title}"]
    if prev:
        lines.append(f"Déjà engagé sur ce match : {prev[0]:,.2f} $ à {prev[1] * 100:.2f} % → marge supérieure, on remise.")
    start_local = g.start.astimezone(LOCAL_TZ)
    delta = g.start - now
    h, m = divmod(int(delta.total_seconds() // 60), 60)
    lines.append(f"Début {start_local:%d/%m %H:%M} (dans {h} h {m:02d}) · Stake : {s.tournament or s.sport}")
    if s.start is None:
        lines.append("⚠️ heure de début Stake inconnue : vérifie que c'est bien le même match (date) des deux côtés")
    else:
        lines.append(f"Stake : {s.home} vs {s.away}, début {s.start.astimezone(LOCAL_TZ):%d/%m %H:%M}")
    for l, f in zip(opp.legs, opp.fractions):
        extra = f" (ask {l.ref['ask']:.4f})" if l.platform == "polymarket" else ""
        amount = f" = {S * f:,.2f} $" if S else ""
        lines.append(f"• {l.label if l.platform == 'stake' else 'Polymarket ' + l.label} @{l.odds:.3f}{extra}"
                     f" → {f * 100:.1f} % de la mise{amount}")
    if stake is None:
        lines.append(f"**Mise maxi possible (Polymarket) : {opp.max_stake:,.0f} $**")
    elif S:
        lines.append(f"**Mise conseillée : {S:,.2f} $** (maxi possible Polymarket : {opp.max_stake:,.0f} $) · "
                     f"gain garanti ≈ {S * opp.margin:,.2f} $")
    else:
        lines.append(f"**Pas de mise : {reason}** (maxi possible Polymarket : {opp.max_stake:,.0f} $)")
    if bank_status:
        lines.append(bank_status)
    age = max(0.0, time.time() - s.ts) if s.ts else None
    lines.append(f"Cotes Stake lues il y a {age:.0f} s · appariement {q:.2f}" if age is not None else f"appariement {q:.2f}")
    if opp.margin > SUSPECT_MARGIN:
        lines.append(f"⚠️ marge > {SUSPECT_MARGIN * 100:.0f} % : vérifier que c'est bien le même match des deux côtés")
    if s.url:
        lines.append(f"Stake : {s.url}")
    lines.append(f"https://polymarket.com/event/{g.slug}")
    return "\n".join(lines)


# ---------------------------------------------------------------- garde-fous de l'ARGENT RÉEL
import re as _re
_BLOCK = _re.compile(r"youth|junior|\bu-?1[6-9]\b|\bu-?2[0-3]\b|reserve|r[ée]serve|academy|acad[ée]mie|amateur", _re.I)
_WOMEN = _re.compile(r"femme|women|f[ée]minin|\bw\b|ladies", _re.I)


def live_guard(g, s, margin: float, max_margin: float = 0.15) -> str | None:
    """Raison pour laquelle on N'envoie PAS d'ordre réel sur ce surebet (None = autorisé). Évite les faux appariements qui coûteraient
    de l'argent : jeunes/réserves (ex. Liverpool UCL vs Youth League), féminin d'un côté et masculin de l'autre, marge anormale."""
    if g.stake_sport != s.sport:
        return f"sport non confirmé (Polymarket {g.stake_sport or g.sport or 'inconnu'}, Stake {s.sport})"
    tour = s.tournament or ""
    if _BLOCK.search(tour) or _BLOCK.search(g.title):
        return f"tournoi jeunes/réserve/amateur ({tour or g.title[:30]})"
    poly_w = bool(_WOMEN.search(g.title.replace("(W)", " w ")))
    stake_w = bool(_WOMEN.search(tour))
    if poly_w != stake_w:
        return f"féminin/masculin différent (Polymarket {'féminin' if poly_w else 'masculin'}, Stake {'féminin' if stake_w else 'masculin'})"
    if margin > max_margin:
        return f"marge {margin * 100:.1f} % > {max_margin * 100:.0f} % : trop belle pour être vraie, vérifie à la main"
    return None


# ---------------------------------------------------------------- boucle
class Scanner:
    def __init__(self, feed: StakeFeed, args, webhook: str | None = None, notify_fn=notify.post):
        # notify_fn(url, texte, ping) ; args doit porter bankroll, per_match, min_bet, lock_hours, min_margin, days
        self.feed, self.args, self.webhook, self.notify_fn = feed, args, webhook, notify_fn
        self.games: list[pm.PolyGame] = []
        self.events_ts = 0.0
        self.n_events = 0
        self.matched: list = []
        self.match_sig = None
        self.asks: dict = {}
        self.asks_ts: dict[str, float] = {}     # token -> instant du dernier relevé du carnet
        self.spent: dict[str, float] = {}      # token Polymarket -> $ déjà pris depuis le dernier rafraîchissement du carnet
        self.tick_no = 0
        self.multi = None                      # comparaison avec d'autres sites (multi.py), lecture seule
        self.live: dict[str, dict] = {}        # surebets actuellement visibles : clé -> {first, last, max_margin, row}
        DATA.mkdir(exist_ok=True)
        self.bank = Bankroll(DATA / "bankroll.json", args.bankroll, args.per_match, args.min_bet,
                             getattr(args, "per_match_pct", None))
        if self.bank.topped_up:
            log(f"Injection de {self.bank.topped_up:,.0f} $ dans la bankroll (gains et positions conservés) | {self.bank.status()}")
        self.last_release = 0.0
        self.sim_lock = threading.Lock()
        self.sim_stats: Counter = Counter()
        self._load_sim_stats()
        self.sent_file = DATA / "alerts_sent.json"
        try:
            self.sent: set[str] = set(json.loads(self.sent_file.read_text(encoding="utf-8")))
        except Exception:
            self.sent = set()

    def _load_sim_stats(self):
        try:
            for line in open(DATA / "sim_sequence.jsonl", encoding="utf-8"):
                r = json.loads(line)
                if r.get("method") != SIM_METHOD:            # anciens essais : cote Stake parfois lue AVANT l'ordre, trop optimistes
                    continue
                self.sim_stats[r["result"]] += 1
                self.sim_stats["_loss"] += r.get("loss", 0.0)
                self.sim_stats["_n"] += 1
        except Exception:
            pass

    # -- réseau
    def refresh_games(self):
        events = pm.fetch_upcoming_events(self.args.days)
        self.n_events = len(events)
        if self.multi:
            self.multi.raw = events            # la comparaison entre sites réutilise ce relevé
        self.games = pm.parse_games(events, self.args.days)
        self.events_ts = time.time()
        self.match_sig = None                  # force un nouvel appariement

    def refresh_books(self, now: dt.datetime):
        """Carnets Polymarket de TOUS les matchs appariés, à chaque tick (requêtes en parallèle : ~1 s)."""
        tokens = [t.token_id for g, *_ in self.matched for t in g.tokens]
        if tokens:
            books = pm.fetch_asks_depth(tokens)
            ts = time.time()
            for t in tokens:                   # carnet frais : il reflète déjà ce qui a été pris
                self.spent.pop(t, None)
                if t in books:
                    self.asks[t], self.asks_ts[t] = books[t], ts
                else:                          # absent de la réponse : ne pas garder un ancien prix comme s'il était frais
                    self.asks.pop(t, None)
                    self.asks_ts.pop(t, None)

    # -- logique pure (testable sans réseau)
    def rematch(self, stake: list[StakeMatch], now: dt.datetime):
        self.games = [g for g in self.games if g.start > now]
        sig = (len(self.games), frozenset(s.id for s in stake))
        if sig != self.match_sig:
            self.matched = match_games(self.games, stake)
            self.match_sig = sig
            self.feed.hot_sports = {s.sport for _, s, _, _ in self.matched}   # le navigateur relit ces sports à chaque tour

    def process(self, stake: list[StakeMatch], now: dt.datetime) -> list:
        self.rematch(stake, now)
        return self.evaluate_track(stake, now)

    def evaluate_track(self, stake: list[StakeMatch], now: dt.datetime) -> list:
        cur = {s.id: s for s in stake}
        matched = [(g, cur[s.id], m, q) for g, s, m, q in self.matched if s.id in cur]   # cotes Stake les plus récentes
        rows = evaluate(matched, self.asks)
        rows.sort(key=lambda r: -r[3].margin)
        self.track([r for r in rows if r[3].margin > self.args.min_margin], now)
        return rows

    def track(self, arbs, now):
        day = now.strftime("%Y-%m-%d")
        seen = set()
        for g, s, q, opp in arbs:
            key = arb_key(g, s, opp)
            seen.add(key)
            rec = self.live.get(key)
            if rec:
                rec["last"] = time.time()
                rec["max_margin"] = max(rec["max_margin"], opp.margin)
                self.alert(key, g, s, q, opp, now)       # re-entrée éventuelle si la marge a monté (sinon silence)
                continue
            d = row_dict(g, s, q, opp, now)
            self.live[key] = {"first": time.time(), "last": time.time(), "max_margin": opp.margin, "row": d}
            with open(DATA / f"arbs_{day}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")
            log(f"[{now:%H:%M:%S}] NOUVEAU  " + fmt_row(g, s, q, opp, (g.start - now).total_seconds() / 60))
            self.alert(key, g, s, q, opp, now)
        for key in [k for k in self.live if k not in seen]:      # surebet disparu -> durée de vie
            rec = self.live.pop(key)
            life = {"ts_end": now.isoformat(timespec="seconds"), "duration_s": round(rec["last"] - rec["first"], 1),
                    "max_margin": round(rec["max_margin"], 5), "title": rec["row"]["title"], "key": key}
            life.update(self.disappearance_cause(rec["row"]))
            with open(DATA / "lifetimes.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(life, ensure_ascii=False) + "\n")
            log(f"[{now:%H:%M:%S}] disparu après {life['duration_s']:.0f} s : {life['title'][:60]} (marge max {life['max_margin'] * 100:.2f} %)"
                f" — cause : {life.get('cause', '?')} ({life.get('detail', '')})")

    def disappearance_cause(self, row: dict) -> dict:
        """Quel site a bougé quand le surebet a disparu : on compare les cotes de DÉTECTION (row) aux cotes ACTUELLES.
        cause = « stake » (cote Stake baissée / retirée), « polymarket » (prix d'achat monté / carnet vide), « les deux » ou « autre »
        (ni l'un ni l'autre : profondeur Polymarket réduite, frais, arrondis ou appariement perdu)."""
        try:
            sl = next(l for l in row["legs"] if l["platform"] == "stake")
            pl = next(l for l in row["legs"] if l["platform"] == "polymarket")
            s_det, p_det = float(sl["odds"]), float(pl["ref"]["ask"])
            s_now, _age = self._stake_now(sl["ref"]["stake_id"], sl["ref"]["side"])
            book = self.asks.get(pl["ref"]["token_id"]) or []
            p_now = book[0][0] if book else None
            stake_moved = s_now is None or s_now < s_det - 1e-9
            poly_moved = p_now is None or p_now > p_det + 1e-9
            cause = "les deux" if stake_moved and poly_moved else "stake" if stake_moved else "polymarket" if poly_moved else "autre"
            return {"cause": cause, "stake_odds_det": s_det, "stake_odds_now": s_now, "poly_ask_det": p_det, "poly_ask_now": p_now,
                    "detail": f"Stake {s_det} → {s_now if s_now is not None else 'absente'} · Polymarket {p_det} → {p_now if p_now is not None else 'carnet vide'}"}
        except Exception as e:
            return {"cause": "inconnue", "detail": type(e).__name__}

    def _save_sent(self):
        self.sent_file.write_text(json.dumps(sorted(self.sent)), encoding="utf-8")

    def _send(self, g, s, q, opp, now, stake, reason, prev, ping):
        if not self.webhook:
            log("  (pas de webhook Discord configuré : alerte non envoyée)")
            return
        code = self.notify_fn(self.webhook, alert_text(g, s, q, opp, now, stake, reason, self.bank.status(), prev), ping)
        if code not in (200, 204):
            log(f"  [discord] envoi échoué (code {code})")

    def alert(self, key, g, s, q, opp, now):
        """Deux seuils :
         - marge <= take_margin (ex. 0,3 %) : alerte envoyée UNE fois, sans @everyone, aucune mise ;
         - marge >  take_margin : mise + alerte @everyone. Un surebet d'abord alerté « sans prise » qui dépasse ensuite
           le seuil est pris à ce moment-là.
        Sur un match où on a DÉJÀ une position : on ne remise que si la marge dépasse la meilleure marge déjà prise
        (+ reentry_step) ET que la liquidité Polymarket, le plafond du match et la bankroll le permettent ;
        une alerte « RE-ENTRÉE » part alors, même si ce surebet avait déjà été alerté."""
        low_key = key + "#low"
        first = key not in self.sent
        was_low = low_key in self.sent                   # alerté sans prise, jamais encore pris
        fresh = first or was_low                         # pas encore d'alerte « prise » pour ce surebet
        if opp.margin <= self.args.take_margin:
            if not first:
                return                                   # déjà signalé
            self.sent.update({key, low_key})
            self._save_sent()
            reason = f"sous le seuil de prise ({self.args.take_margin * 100:.2f} %)"
            log(f"  -> pas de mise ({reason}) | {self.bank.status()}")
            self._send(g, s, q, opp, now, 0.0, reason, None, False)      # une fois, sans @everyone
            return
        held = self.bank.best_margin(g.id)               # meilleure marge déjà prise sur ce match (None = rien)
        step = self.args.reentry_step
        if held is not None and opp.margin <= held + step:
            if not fresh:
                return                                   # simple continuation : silence
            stake, reason = 0.0, (f"marge ≤ celle déjà prise sur ce match ({held * 100:.2f} %"
                                  f"{f' + {step * 100:.2f} pt' if step else ''})")
        else:
            # liquidité Polymarket restante : on retire ce qu'on a déjà pris depuis le dernier rafraîchissement du carnet
            pl = next(l for l in opp.legs if l.platform == "polymarket")
            pf = opp.fractions[opp.legs.index(pl)]
            tok = pl.ref["token_id"]
            opp.max_stake = max(0.0, pl.avail - self.spent.get(tok, 0.0)) / pf
            poly_min = getattr(self.args, "min_poly_leg", 1.0)
            stake, reason = self.bank.plan_stake(g.id, opp.max_stake, poly_min / pf if poly_min else 0.0, poly_min)
            if stake == 0 and reason.startswith(Bankroll.POLY_MIN_REASON):
                # jambe Polymarket sous le minimum de l'interface : impossible à jouer. Signalé UNE fois, sans @everyone,
                # sans mise ; pris plus tard (avec alerte @everyone) si la liquidité remonte (même mécanisme que « sous le seuil »).
                if not first:
                    return
                self.sent.update({key, low_key})
                self._save_sent()
                log(f"  -> pas de mise ({reason}) | {self.bank.status()}")
                self._send(g, s, q, opp, now, 0.0, reason, None, False)
                return
            if not fresh and held is None:
                return                                   # déjà alerté, aucune position : pas de re-déclenchement
            if not fresh and not stake:
                return                                   # re-entrée impossible (plafond / bankroll / liquidité) : silence
        prev = (self.bank.committed(g.id), held) if (held is not None and stake) else None
        if fresh:
            self.sent.add(key)
            self.sent.discard(low_key)
            self._save_sent()                            # avant l'envoi : jamais de doublon
        if stake:
            pid = self.bank.open(key, g.id, g.slug, g.title, g.start, stake, opp.margin, now)
            self.spent[tok] = self.spent.get(tok, 0.0) + stake * pf
            if getattr(self.args, "sim_delay", None):
                self.schedule_sim(key, g, s, opp, stake, pl, pf, pid)
            if getattr(self, "live_seq", None):
                self.schedule_live(g, s, opp, pl, pf)
        log(("  RE-ENTRÉE " if prev else "  ") + f"-> mise {stake:.2f} $" + (f" ({reason})" if reason else "") +
            " | " + self.bank.status())
        self._send(g, s, q, opp, now, stake, reason, prev, True)

    # -- mode RÉEL (--live-poly) : ordre Polymarket réel, puis décision Stake ; le pari Stake reste un clic humain
    def enable_live(self, webhook):
        import real_bankroll as rb
        from live_sequence import LiveSequence, poly_balance_usd
        from poly_account import load_env
        env = load_env()
        if env.get("POLY_LIVE") != "YES":
            log("--live-poly refusé : ajoute la ligne POLY_LIVE=YES dans .env (double confirmation).")
            raise SystemExit(1)
        if str(env.get("POLY_SIGNATURE_TYPE", "1")).strip() == "3":
            # compte « portefeuille de dépôt » : SDK officiel polymarket-client (l'ancien py-clob-client ne signe pas ce type)
            try:
                import polymarket  # noqa: F401
            except ImportError:
                log("--live-poly impossible : SDK officiel absent (lance  py -3.12 -m pip install polymarket-client  puis  py -3.12 scan.py ).")
                raise SystemExit(1)
            from poly_sdk import SDKTrader as Trader
            log("Compte portefeuille de dépôt (type 3) : SDK officiel polymarket-client. Avant le premier ordre réel, "
                "vérifie  py -3.12 poly_sdk.py sign  (signature à blanc).")
        else:
            try:
                import py_clob_client  # noqa: F401
            except ImportError:
                log("--live-poly impossible : bibliothèque py-clob-client absente (lance le scanner avec  py -3.12 scan.py ).")
                raise SystemExit(1)
            from poly_orders import PolyTrader as Trader

        # messages de l'argent RÉEL (« à jouer sur Stake », « cote baissée »…) : webhook dédié s'il existe, sinon le webhook habituel
        live_hook = notify.load_webhook("discord_live_webhook.txt", "DISCORD_LIVE_WEBHOOK") or webhook
        notify_fn = self.live_notifier(live_hook)
        log("Discord (argent réel) : " + ("webhook dédié" if live_hook != webhook else "webhook habituel (pas de discord_live_webhook.txt)"))

        trader = Trader(env=env, live=True)
        self.live_seq = LiveSequence(trader, self._stake_now, pm.fetch_book, notify_fn, log=log, delay=self.args.sim_delay or 3.0,
                                  on_drop=getattr(self.args, "on_stake_drop", "hedge"),
                                  pct=getattr(self.args, "live_pct", 0.10), open_url=self.feed.queue_open,
                                  time_tiers=getattr(self.args, "live_time_tiers", False))
        self.live_lock = threading.Lock()
        log(f"⚠ MODE RÉEL ACTIVÉ : des ordres Polymarket réels seront envoyés ({getattr(self.args, 'live_pct', 0.10) * 100:.0f} % de la bankroll max par pari"
            f"{', 20 % à moins de 3 h du match, 30 % à moins de 1 h' if getattr(self.args, 'live_time_tiers', False) else ''}). "
            "Pour tout arrêter : crée un fichier nommé STOP dans le dossier du bot.")
        try:
            log("  " + rb.status(poly_balance_usd(trader), rb.stake_balance()))
        except Exception as e:
            log(f"  solde Polymarket illisible au démarrage ({type(e).__name__}) : vérifie  py -3.12 poly_account.py")

    def live_notifier(self, hook):
        """Fonction d'envoi des messages du mode réel vers le webhook `hook` (ne fait rien s'il est absent)."""
        def notify_fn(text, ping=True):
            if hook:
                code = self.notify_fn(hook, text, ping)
                if code not in (200, 204):
                    log(f"[réel] ⚠ alerte Discord NON envoyée (code {code}) : {text}")
        return notify_fn

    def schedule_live(self, g, s, opp, pl, pf):
        why = live_guard(g, s, opp.margin, getattr(self.args, "live_max_margin", 0.15))
        if why:
            log(f"[réel] {g.title[:45]} : aucun ordre réel — {why}")
            return
        sl = next(l for l in opp.legs if l.platform == "stake")
        job = {"match_id": g.id, "title": g.title, "token_id": pl.ref["token_id"], "price": pl.ref["ask"], "poly_odds": pl.odds,
               "pf": pf, "max_stake": opp.max_stake, "stake_id": s.id, "side": sl.ref["side"],
               "stake_label": sl.label.replace("Stake ", "", 1), "poly_label": pl.label, "odds_detected": sl.odds,
               "tournament": s.tournament, "margin": opp.margin, "stake_url": s.url,
               "stake_outcome": s.outcome_names.get(sl.ref["side"]), "start_ts": g.start.timestamp()}
        threading.Thread(target=self._run_live, args=(job,), daemon=True).start()

    def _run_live(self, job):
        if not self.live_lock.acquire(blocking=False):
            log(f"[réel] {job['title'][:45]} : une séquence réelle est déjà en cours → ignoré")
            return
        try:
            self.live_seq.run(job)
        except Exception:
            err = traceback.format_exc().splitlines()[-1]
            log("[réel] erreur : " + err)
            tell = getattr(self.live_seq, "notify", None)
            if tell:                           # l'erreur a pu survenir APRÈS l'achat Polymarket : il faut prévenir
                tell(f"**⚠ SÉQUENCE RÉELLE INTERROMPUE** — {job['title']}\nErreur {err.split(':')[0]}. "
                     "Vérifie tes positions Polymarket : une jambe est peut-être ouverte.", True)
        finally:
            self.live_lock.release()

    # -- simulation papier de la séquence Polymarket -> +3 s -> Stake
    def schedule_sim(self, key, g, s, opp, stake, pl, pf, pid=None):
        sl = next(l for l in opp.legs if l.platform == "stake")
        poly_usd = stake * pf
        job = {"key": key, "position": pid, "sent_at": time.time(), "method": SIM_METHOD, "title": g.title, "slug": g.slug, "token_id": pl.ref["token_id"], "price": pl.ref["ask"],
               "fee_rate": pl.ref["fee_rate"], "fee_exp": pl.ref["fee_exp"], "shares": poly_usd * pl.odds,
               "poly_usd": round(poly_usd, 2), "odds_detected": sl.odds, "stake_id": s.id, "side": sl.ref["side"],
               "margin_detected": round(opp.margin, 5), "total_stake": stake, "delay": self.args.sim_delay,
               "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
        timer = threading.Timer(self.args.sim_delay, self._run_sim, args=(job,))
        timer.daemon = True
        timer.start()

    def _stake_now(self, stake_id, side):
        for m in self.feed.fetch():
            if m.id == stake_id:
                return m.odds.get(side), (time.time() - m.ts) if m.ts else None
        return None, None

    def _run_sim(self, job):
        try:
            asks, bids = pm.fetch_book(job["token_id"])
            # comme en réel : seule une cote Stake lue APRÈS l'envoi (fictif) de l'ordre compte
            odds_now, age = wait_fresh_odds(lambda: self._stake_now(job["stake_id"], job["side"]), job["sent_at"])
            res = {**job, **sim_outcome(job, asks, bids, odds_now, age)}
            self.record_sim(res)
        except Exception:
            log("  [sim] erreur : " + traceback.format_exc().splitlines()[-1])

    def record_sim(self, res: dict):
        if res.get("position"):
            self.bank.settle_sim(res["position"], res)       # la bankroll papier suit le résultat simulé, pas le gain théorique
        with self.sim_lock:
            with open(DATA / "sim_sequence.jsonl", "a", encoding="utf-8") as f:      # d'abord le fichier, ensuite les compteurs
                f.write(json.dumps(res, ensure_ascii=False) + "\n")
            self.sim_stats[res["result"]] += 1
            self.sim_stats["_loss"] += res.get("loss", 0.0)
            self.sim_stats["_n"] += 1
        r = res["result"]
        if r == "ok":
            msg = (f"OK — Polymarket rempli (coût moyen {res['poly_avg_cost']:.3f}), Stake {res['stake_odds_now']} ≥ {res['odds_detected']} "
                   f"→ marge réelle {res['margin_real'] * 100:+.2f} % (détectée {res['margin_detected'] * 100:+.2f} %)")
        elif r == "poly_non_rempli":
            msg = (f"Polymarket NON rempli (meilleur prix {res['best_ask_now']} > limite {res['limit_price']} ou pas assez de parts) "
                   f"→ rien joué, perte 0")
        else:
            msg = (f"{r} — Stake {res['stake_odds_now']} < {res['odds_detected']} : revente Polymarket, perte {res['loss']:.2f} $"
                   + (f", {res['unsold_shares']} parts invendables" if res.get("unsold_shares") else ""))
        log(f"[sim +{res['delay']:g} s] {res['title'][:45]} : {msg}")

    def sim_line(self) -> str:
        n = self.sim_stats["_n"]
        if not n:
            return ""
        ok = self.sim_stats["ok"]
        nof = self.sim_stats["poly_non_rempli"]
        rest = n - ok - nof
        return (f"séquence +{self.args.sim_delay:g} s (papier) : {n} simulées | OK {ok} ({ok / n * 100:.0f} %) | Polymarket non rempli {nof} | "
                f"Stake baissé/inconnu {rest} (perte de revente {self.sim_stats['_loss']:.2f} $)")

    def release(self, now: dt.datetime):
        """Rend à la bankroll l'argent des matchs finis (vérifié sur Polymarket, d'office après lock_hours)."""
        for rec in self.bank.release_finished(now, pm.event_finished, self.args.lock_hours):
            log(f"[{now:%H:%M:%S}] match fini ({rec['how']}) : {rec['title'][:50]} -> +{rec['gain']:.2f} $ | {self.bank.status()}")

    def tick(self):
        now = dt.datetime.now(dt.timezone.utc)
        if time.time() - self.events_ts > self.args.events_every:
            self.refresh_games()
        if time.time() - self.last_release > 120:
            self.last_release = time.time()
            self.release(now)
        stake = self.feed.fetch()
        self.rematch(stake, now)
        self.refresh_books(now)
        rows = self.evaluate_track(stake, now)
        self.tick_no += 1
        return stake, rows, now

    def ages(self, stake: list[StakeMatch]) -> tuple[float, float]:
        """Âge maximal (s) des cotes Stake et des carnets Polymarket des matchs appariés."""
        now = time.time()
        cur = {s.id: s for s in stake}
        st = [now - cur[s.id].ts for _, s, _, _ in self.matched if s.id in cur and cur[s.id].ts]
        po = [now - self.asks_ts[t.token_id] for g, *_ in self.matched for t in g.tokens if t.token_id in self.asks_ts]
        return (max(st) if st else 0.0), (max(po) if po else 0.0)

    def freshness(self, stake: list[StakeMatch]) -> str:
        """Objectif : cotes de tous les matchs appariés relues en < 10 s sur les DEUX plateformes."""
        smax, pmax = self.ages(stake)
        cyc = f" · tour Stake {self.feed.cycle_ms / 1000:.1f} s" if self.feed.cycle_ms else ""
        line = f"fraîcheur max : Stake {smax:.1f} s · Polymarket {pmax:.1f} s{cyc}"
        if smax > FRESH_LIMIT:
            line += f"  ⚠ cotes Stake > {FRESH_LIMIT:.0f} s (onglet Stake caché/réduit ? userscript v0.4 actif ?)"
        if pmax > FRESH_LIMIT:
            line += f"  ⚠ carnets Polymarket > {FRESH_LIMIT:.0f} s"
        if self.feed.gap_ms and self.feed.gap_ms > SLOW_GAP * 1000:
            line += (f"  ⚠ onglet Stake ralenti : relecture toutes les {self.feed.gap_ms / 1000:.0f} s "
                     f"(fenêtre Stake visible ? userscript v0.5 ?)")
        return line

    def real_status(self) -> str | None:
        """Bankroll RÉELLE (Polymarket on-chain + Stake enregistré) en mode --live-poly ; None sinon."""
        seq = getattr(self, "live_seq", None)
        if not seq:
            return None
        try:
            import real_bankroll as rb
            return rb.status(seq.get_poly_balance(), rb.stake_balance(), getattr(seq, "pct", rb.PCT))
        except Exception as e:
            return f"bankroll réelle illisible ({type(e).__name__})"

    def summary(self, stake, rows, now):
        arbs = [r for r in rows if r[3].margin > self.args.min_margin]
        s = {"ts": now.isoformat(timespec="seconds"), "poly_events": self.n_events, "poly_games": len(self.games),
             "stake_matches": len(stake), "matched": len(self.matched), "evaluated": len(rows), "arbs_now": len(arbs),
             "stake_feed_age_s": round(time.time() - self.feed.last_post, 1) if self.feed.last_post else None,
             "max_age_stake_s": round(self.ages(stake)[0], 1), "max_age_poly_s": round(self.ages(stake)[1], 1),
             "stake_cycle_ms": self.feed.cycle_ms, "stake_gap_ms": self.feed.gap_ms, "tick_s": self.args.tick,
             "stake_no_start": sum(1 for x in stake if x.start is None),
             "top": [{"margin": round(r[3].margin, 4), "title": r[0].title, "sport": r[0].sport} for r in rows[:15]]}
        with open(DATA / f"scan_log_{now:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
        rep = matching_report(self.games, stake, self.matched)
        (DATA / "matching_report.json").write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")
        best = f" | meilleure marge {rows[0][3].margin * 100:+.2f} % ({rows[0][0].title[:40]})" if rows else ""
        log(f"[{now:%H:%M:%S}] poly {len(self.games)} | stake {len(stake)} | appariés {len(self.matched)} | "
              f"surebets en cours {len(arbs)}{best}")
        log("  " + self.bank.status())
        real = self.real_status()
        if real:
            log("  [réel] " + real)
        log("  " + self.freshness(stake))
        if self.multi:
            log("  " + self.multi.line())
        if self.sim_line():
            log("  " + self.sim_line())
        if rep.get("time_misses"):
            tm = rep["time_misses"]
            log(f"  ℹ {len(tm)} matchs refusés pour écart d'heure Stake/Polymarket > {TIME_TOL.total_seconds() / 3600:.0f} h "
                f"(détail : data/matching_report.json → time_misses ; le plus proche : {tm[0]['gap_hours']} h)")
        nostart = sum(1 for x in stake if x.start is None)
        if nostart:
            log(f"  ⚠ {nostart} matchs Stake sans heure de début : appariement plus prudent (ambigus refusés)")
        if self.feed.refused:
            log(f"  ⚠ {self.feed.refused} requêtes refusées sur le port Stake : userscript plus ancien que v0.14 ? (réinstalle stake_prematch.user.js)")
        if not stake:
            log("  (aucune cote Stake reçue : userscript actif ? stake.bet ouvert dans le navigateur ?)")


def make_multi(args, feed, webhook, ap=None):
    """Comparaison avec les autres sites (lecture seule), ou None si désactivée."""
    wanted = [n.strip().lower() for n in args.books.split(",") if n.strip()]
    if not wanted or wanted in (["aucun"], ["none"]):
        return None
    import multi
    from poly_account import load_env
    keys = ("SX_API_KEY", "CLOUDBET_API_KEY", "ODDS_API_KEY", "ODDS_API_DAILY")
    env = load_env()
    env = {k: os.environ.get(k) or env.get(k) or "" for k in keys}      # aucune autre ligne de .env n'est transmise
    try:
        sources = multi.build_sources(wanted, env, DATA, args.days)
    except ValueError as e:
        if ap:
            ap.error(str(e))
        raise
    if not sources:
        return None
    log("Autres sites (lecture seule, papier) : " + ", ".join(s.name for s in sources))
    return multi.Multi(DATA, sources, feed.fetch, (lambda text: notify.post(webhook, text)) if webhook else None, days=args.days,
                       min_margin=args.multi_margin, maker_margin=args.maker_margin, value_edge=args.value_edge, per_match=args.per_match)


def main():
    ap = argparse.ArgumentParser(description="Scanner surebet prématch Polymarket x Stake (papier par défaut)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--tick", type=float, default=3.0, help="secondes entre deux évaluations (tous les carnets Polymarket des matchs appariés sont relus à chaque tick)")
    ap.add_argument("--stake-max-age", type=float, default=20.0, help="cotes Stake plus vieilles que N secondes : ignorées")
    ap.add_argument("--events-every", type=float, default=600.0, help="secondes entre deux relevés de la liste des matchs Polymarket")
    ap.add_argument("--summary-every", type=float, default=60.0, help="secondes entre deux lignes de statut")
    ap.add_argument("--days", type=int, default=3, help="horizon : matchs commençant dans les N prochains jours")
    ap.add_argument("--min-margin", type=float, default=0.001, help="marge > ce seuil = surebet signalé sur Discord, une fois, sans @everyone (0.001 = 0,1 pour cent)")
    ap.add_argument("--take-margin", type=float, default=0.003, help="marge > ce seuil = on PREND le surebet (mise + @everyone) (0.003 = 0,3 pour cent)")
    ap.add_argument("--bankroll", type=float, default=5000.0, help="capital TOTAL investi (papier). Si la bankroll existante en a moins, la différence est injectée (gains conservés)")
    ap.add_argument("--per-match", type=float, default=100.0, help="mise totale max par match (2 jambes)")
    ap.add_argument("--per-match-pct", type=float, default=None,
                    help="plafond par match en FRACTION de la bankroll actuelle (0.10 = 10 %%, argent réel : 10 $ pour 100 $) ; remplace --per-match")
    ap.add_argument("--reentry-step", type=float, default=0.005,
                    help="re-entrée sur un match déjà joué seulement si marge > meilleure marge prise + ce pas (0.005 = +0,5 point)")
    ap.add_argument("--sim-delay", type=float, default=3.0,
                    help="simulation papier de la séquence : secondes entre l'ordre Polymarket et la décision Stake (0 = désactivée)")
    ap.add_argument("--live-poly", action="store_true",
                    help="MODE RÉEL : envoie de vrais ordres Polymarket (10 %% de la bankroll réelle max par pari). Exige POLY_LIVE=YES dans .env et py -3.12")
    ap.add_argument("--live-pct", type=float, default=0.10,
                    help="mode réel : part de la bankroll réelle misée par pari (0.10 = 10 %%, la règle) ; c'est un MAXIMUM. Premiers essais : 0.06 (en dessous de ~5 %%, la jambe Polymarket est souvent < 5 parts, minimum de Polymarket)")
    ap.add_argument("--live-time-tiers", action="store_true",
                    help="mode réel : autorise un plafond plus haut près du match (20 %% à moins de 3 h, 30 %% à moins de 1 h), au-dessus de --live-pct")
    ap.add_argument("--live-max-margin", type=float, default=0.15,
                    help="mode réel : au-dessus de cette marge (0.15 = 15 %%), aucun ordre réel (probable faux appariement) ; alerte seulement")
    ap.add_argument("--on-stake-drop", choices=("hedge", "alert"), default="hedge",
                    help="mode réel, cote Stake plus basse après le remplissage Polymarket : hedge = on prépare quand même la couverture Stake (règle en test), alert = alerte seulement")
    ap.add_argument("--min-poly-leg", type=float, default=1.0,
                    help="jambe Polymarket minimale en $ (minimum de l'interface) : en dessous, le surebet n'est pas pris et n'envoie pas de @everyone")
    ap.add_argument("--min-bet", type=float, default=1.0, help="mise totale minimale (en dessous : pas de mise)")
    ap.add_argument("--lock-hours", type=float, default=12.0, help="argent libéré d'office N h après le début si Polymarket ne marque pas le match fini")
    ap.add_argument("--reset-bankroll", action="store_true", help="repart de zéro (efface data/bankroll.json)")
    ap.add_argument("--books", default="kalshi,sxbet,cloudbet,pinnacle",
                    help="autres sites comparés, en lecture seule et sur le papier (« aucun » pour désactiver) ; sxbet, cloudbet et pinnacle demandent une clé dans .env")
    ap.add_argument("--multi-margin", type=float, default=0.005, help="autres sites : marge minimale d'un surebet signalé (0.005 = 0,5 %%)")
    ap.add_argument("--maker-margin", type=float, default=0.01, help="autres sites : marge minimale d'un ordre posé fictif sur Polymarket (0.01 = 1 %%)")
    ap.add_argument("--value-edge", type=float, default=0.03, help="autres sites : avantage minimal d'une value bet face à Pinnacle (0.03 = 3 %%)")
    ap.add_argument("--port", type=int, default=8766)
    args = ap.parse_args()
    if not args.sim_delay:
        args.sim_delay = None

    if args.reset_bankroll:
        (DATA / "bankroll.json").unlink(missing_ok=True)
        log("Bankroll remise à zéro.")
    logs_url = notify.load_webhook("discord_logs_webhook.txt", "DISCORD_LOGS_WEBHOOK")
    live_logs_url = notify.load_webhook("discord_live_logs_webhook.txt", "DISCORD_LIVE_LOGS_WEBHOOK")
    logger = configure_logger(logs_url, live_url=live_logs_url)
    log("Logs Discord : " + ("chaque ligne est aussi envoyée sur le webhook de logs" if logs_url else "PAS de webhook de logs (discord_logs_webhook.txt absent)"))
    log("Logs Discord (argent réel) : " + ("chaque ligne est aussi envoyée sur le webhook dédié" if live_logs_url else "pas de webhook dédié (discord_live_logs_webhook.txt absent)"))
    log(f"Alias de noms chargés : {load_aliases()}")
    webhook = notify.load_webhook()
    log("Discord : " + ("webhook configuré (1 alerte par surebet)" if webhook else "PAS de webhook (discord_webhook.txt absent)"))
    feed = StakeFeed(port=args.port, max_age=args.stake_max_age)
    log(f"Récepteur Stake prématch sur 127.0.0.1:{args.port} — le bot ne place jamais de pari Stake (clic humain ; ordres Polymarket réels seulement avec --live-poly).")
    sc = Scanner(feed, args, webhook)
    if args.live_poly:
        sc.enable_live(webhook)
    sc.multi = make_multi(args, feed, webhook, ap)
    if sc.multi and not args.once:
        sc.multi.start()
    last_summary = 0.0
    try:
        while True:
            t0 = time.time()
            try:
                stake, rows, now = sc.tick()
                if args.once and sc.multi:
                    log("Autres sites : un relevé complet (plusieurs minutes la première fois)…")
                    sc.multi.cycle()
                if args.once or time.time() - last_summary >= args.summary_every:
                    sc.summary(stake, rows, now)
                    last_summary = time.time()
            except Exception:
                log(traceback.format_exc())
            if args.once:
                break
            time.sleep(max(1.0, args.tick - (time.time() - t0)))
    except KeyboardInterrupt:
        log("Scanner arrêté (Ctrl+C).")
    finally:
        logger.close()                      # envoie les dernières lignes en attente


if __name__ == "__main__":
    main()
