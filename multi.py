"""Comparaison entre sites, en LECTURE SEULE et sur le papier. Tourne dans son propre fil, à côté du bot Polymarket × Stake :
une panne ici n'arrête jamais le reste, et rien ici ne peut envoyer un ordre.

Trois résultats, à ne pas confondre :
  - surebet entre sites  : toutes les issues couvertes, prix relus juste avant d'être annoncés ;
  - ordre posé (maker)   : on attend sur Polymarket à un meilleur prix, sans frais ; rien n'est gagné tant que l'ordre n'est pas pris ;
  - value bet            : cote plus haute que le prix juste estimé d'après Pinnacle ; CE N'EST PAS un surebet, on peut perdre."""
from __future__ import annotations
import datetime as dt
import itertools
import json
import pathlib
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pm_prematch as pm
from arb import Leg, best_cover, poly_effective_odds
from books import (LINE_SPORTS, OMEGA, UTC, Cloudbet, Event, Kalshi, Pinnacle, Quote, SXBet, et_day, half_line, is_women)
from logger import log
from names import match_pair

TIME_TOL = dt.timedelta(hours=2)
MIN_SIM = 0.85
TIE_GAP = 0.05               # deux matchs presque aussi ressemblants : on refuse de choisir
MAX_PROB_GAP = 0.12          # vainqueur : écart de probabilité entre deux sites au-delà duquel ce n'est sans doute pas le même match
SUSPECT = 0.15               # marge ou avantage au-delà : erreur probable, ignoré
MAX_AGE = 180.0              # s : une cote plus vieille ne sert même pas à repérer
CONFIRM_AGE = 10.0           # s : âge max des cotes au moment d'annoncer
PINNACLE_AGE = 900.0         # s : âge max du prix de référence
FLIP = {"1": "2", "2": "1"}
NO_WOMEN_CHECK = {"tennis", "mma"}


# --------------------------------------------------------------------------- événements Polymarket et Stake

def _slug_base(slug: str) -> str:
    """« aus-bri-per-2026-12-30-more-markets » -> « aus-bri-per-2026-12-30 »."""
    m = re.match(r"^(.*?\d{4}-\d{2}-\d{2})", slug or "")
    return m[1] if m else slug or ""


def poly_events(raw: list[dict], days: float) -> list[Event]:
    """Matchs Polymarket avec vainqueur, totaux et handicaps. Les prix sont ajoutés ensuite (carnets)."""
    extra = defaultdict(list)
    for e in raw:
        if not e.get("ended") and not e.get("live"):
            for m in e.get("markets") or []:
                if m.get("sportsMarketType") in ("totals", "spreads") and m.get("acceptingOrders") and m.get("clobTokenIds"):
                    extra[_slug_base(e.get("slug"))].append(m)
    out = []
    for g in pm.parse_games(raw, days):
        if not g.stake_sport or g.stake_sport == "esports" or g.has_draw != (g.stake_sport == "soccer"):
            continue
        base = _slug_base(g.slug)
        parts = base.split("-")
        codes = (parts[1], parts[2]) if len(parts) == 6 else ()
        ev = Event("polymarket", g.stake_sport, tuple(g.names), g.start, et_day(g.start), codes,
                   is_women(parts[0], g.sport, g.title), ref={"slug": g.slug, "title": g.title})
        side = {g.names[0]: "1", g.names[1]: "2", "Draw": "X"}
        market = ("win3",) if g.has_draw else ("win2",)
        for t in g.tokens:
            ev.quotes.append(Quote(market, frozenset(side[c] for c in t.covers), 0.0, 0.0, t.label,
                                   {"token_id": t.token_id, "fee_rate": t.fee_rate, "fee_exp": t.fee_exp}))
        if ev.sport in LINE_SPORTS:
            for m in extra.get(base, ()):
                ev.quotes += _poly_line(m, g.names)
        out.append(ev)
    return out


def _poly_line(m: dict, names: list[str]) -> list[Quote]:
    if not half_line(m.get("line")):
        return []
    outs, toks, line = json.loads(m["outcomes"]), json.loads(m["clobTokenIds"]), float(m["line"])
    fee = m.get("feeSchedule") or {}
    if m["sportsMarketType"] == "totals":
        if [o.lower() for o in outs] != ["over", "under"]:
            return []
        market, covers = ("total", line), ("O", "U")
    else:                                              # la ligne est celle de la première équipe citée
        if set(outs) != set(names) or not str(m.get("question") or "").startswith(f"Spread: {outs[0]} ("):
            return []
        first = "1" if outs[0] == names[0] else "2"
        market, covers = ("spread", line if first == "1" else -line), (first, FLIP[first])
    label = (lambda o: f"{o} {line:g}") if market[0] == "total" else (lambda o: f"{o} {line if o == outs[0] else -line:+g}")
    return [Quote(market, frozenset(c), 0.0, 0.0, label(o), {"token_id": t, "fee_rate": fee.get("rate", 0.0), "fee_exp": fee.get("exponent", 1.0)})
            for o, t, c in zip(outs, toks, covers)]


def price_poly(q: Quote, top: dict | None) -> bool:
    """Pose le prix du carnet sur la cote. Faux si rien n'est à vendre."""
    q.ref["top"] = top or {}
    ask = q.ref["top"].get("ask")
    if not ask or not 0 < ask < 1:
        q.odds = 0.0
        return False
    q.odds, q.avail, q.ts = poly_effective_odds(ask, q.ref["fee_rate"], q.ref["fee_exp"]), ask * q.ref["top"]["ask_size"], time.time()
    return True


def stake_events(matches: list) -> list[Event]:
    out = []
    for s in matches:
        draw = "draw" in s.odds
        if draw != (s.sport == "soccer") or not s.start:
            continue
        market = ("win3",) if draw else ("win2",)
        ev = Event("stake", s.sport, (s.home, s.away), s.start, women=is_women(s.tournament, s.home), ref={"id": s.id, "url": s.url})
        for k, r in (("home", "1"), ("away", "2"), ("draw", "X")):
            if s.odds.get(k, 0) > 1:
                ev.quotes.append(Quote(market, frozenset(r), s.odds[k], label=s.outcome_names.get(k) or k, ref={"id": s.id, "k": k}, ts=s.ts or time.time()))
        out.append(ev)
    return out


# --------------------------------------------------------------------------- appariement

@dataclass
class Cluster:
    """Un même match vu par plusieurs sites, tout ramené au sens du premier (équipe 1 / équipe 2)."""
    base: Event
    parts: dict = field(default_factory=dict)          # source -> [(Quote, marché, issues)] dans le sens de base
    urls: dict = field(default_factory=dict)

    def add(self, ev: Event, swap: bool):
        self.parts[ev.source] = [(q, *orient(q.market, q.covers, swap)) for q in ev.quotes]

    @property
    def title(self) -> str:
        return " vs ".join(self.base.names)

    @property
    def key(self) -> str:
        return str(self.base.ref.get("slug") or self.base.ref.get("id"))


def orient(market: tuple, covers: frozenset, swap: bool):
    if not swap or market[0] == "total":
        return market, covers
    m = ("spread", -market[1]) if market[0] == "spread" else market
    return m, frozenset(FLIP.get(c, c) for c in covers)


def link(ev: Event, base: Event) -> tuple[float, bool] | None:
    """(qualité, équipes inversées ?) si les deux événements semblent être le même match."""
    if ev.sport != base.sport or (ev.women != base.women and ev.sport not in NO_WOMEN_CHECK):
        return None
    if ev.start and base.start:
        if abs(ev.start - base.start) > TIME_TOL:
            return None
    elif not ev.day or not base.start or ev.day != et_day(base.start):
        return None
    if ev.codes and base.codes and set(ev.codes) == set(base.codes) and len(set(ev.codes)) == 2:
        return 1.0, ev.codes[0] != base.codes[0]
    m = match_pair(list(base.names), ev.names[0], ev.names[1], MIN_SIM)
    return (m[1], m[0]["home"] != base.names[0]) if m else None


class Index:
    """Matchs de référence (Polymarket, puis ceux que seul Stake propose), rangés par sport."""

    def __init__(self, bases: list[Event]):
        self.by_sport = defaultdict(list)
        for b in bases:
            self.by_sport[b.sport].append(b)

    def find(self, ev: Event):
        found = sorted(((r, b) for b in self.by_sport.get(ev.sport, ()) if (r := link(ev, b))), key=lambda x: -x[0][0])
        if not found or (len(found) > 1 and found[0][0][0] - found[1][0][0] < TIE_GAP):
            return None
        (quality, swap), base = found[0]
        return base, quality, swap


def cluster(bases: list[Event], others: list[Event]) -> list[Cluster]:
    idx = Index(bases)
    cl = {id(b): Cluster(b) for b in bases}
    for b in bases:
        cl[id(b)].add(b, False)
    best: dict[tuple, tuple] = {}
    for ev in others:
        if not ev.quotes or not (f := idx.find(ev)):
            continue
        base, quality, swap = f
        best.setdefault((id(base), ev.source), []).append((quality, swap, ev))
    for (bid, _), lst in best.items():
        lst.sort(key=lambda x: -x[0])
        if len(lst) > 1 and lst[0][0] - lst[1][0] < TIE_GAP:          # deux matchs de la source pour un seul ici : ambigu
            continue
        cl[bid].add(lst[0][2], lst[0][1])
    return list(cl.values())


def win_prob(part: list) -> float | None:
    """Probabilité de l'équipe 1 d'après les cotes « vainqueur » d'un site (marge du site retirée)."""
    p = {}
    for q, market, cov in part:
        if market[0] in ("win2", "win3") and len(cov) == 1 and q.odds > 1:
            r = next(iter(cov))
            p[r] = min(p.get(r, 9), 1 / q.odds)
    need = {"1", "2", "X"} if any(m == ("win3",) for _, m, _ in part) else {"1", "2"}
    return p["1"] / sum(p.values()) if set(p) == need else None


def drop_strangers(c: Cluster) -> list[str]:
    """Retire un site dont le favori ne ressemble pas à celui des autres : presque toujours un autre match (homonymes, U20, féminines)."""
    probs = {s: w for s, part in c.parts.items() if (w := win_prob(part)) is not None}
    if len(probs) < 2:
        return []
    ref = probs.get("pinnacle", probs.get(c.base.source))
    if ref is None:
        ref = sorted(probs.values())[len(probs) // 2]
    bad = [s for s, w in probs.items() if abs(w - ref) > MAX_PROB_GAP]
    for s in bad:
        c.parts.pop(s, None)
    return bad


# --------------------------------------------------------------------------- calculs

def legs_by_market(c: Cluster, now: float, max_age: float = MAX_AGE) -> dict[tuple, list[Leg]]:
    out = defaultdict(list)
    for src, part in c.parts.items():
        if src == "pinnacle":                                         # référence de prix, jamais une jambe
            continue
        for q, market, cov in part:
            if q.odds > 1 and now - q.ts <= max_age:
                out[market].append(Leg(src, q.label, cov, q.odds, q.avail, {"q": q}))
    return out


def find_arb(market: tuple, legs: list[Leg]):
    """Meilleur surebet entre deux sites. Polymarket × Stake seul est laissé au bot principal."""
    best = None
    for a, b in itertools.combinations(sorted({l.platform for l in legs}), 2):
        if {a, b} == {"polymarket", "stake"}:
            continue
        o = best_cover(OMEGA[market[0]], [l for l in legs if l.platform in (a, b)], 3)
        if o and (best is None or o.margin > best.margin):
            best = o
    return best


def maker_price(top: dict) -> float | None:
    """Prix où poser : un pas au-dessus du meilleur acheteur, sans jamais toucher le vendeur (sinon on paie les frais)."""
    bid, ask, tick = top.get("bid"), top.get("ask"), top.get("tick") or 0.01
    if not bid or not ask:
        return None
    p = round(min(bid + tick, ask - tick), 6)
    return p if p >= bid and 0 < p < 1 else None


def find_maker(market: tuple, legs: list[Leg]):
    """Meilleur ordre à poser sur Polymarket, couvert par un autre site quand il sera pris. Renvoie (Opportunity, Leg Polymarket, prix)."""
    best = None
    others = [l for l in legs if l.platform != "polymarket"]
    for l in legs:
        if l.platform != "polymarket" or not (p := maker_price(l.ref["q"].ref.get("top") or {})):
            continue
        mk = Leg("polymarket", l.label, l.covers, 1 / p, float("inf"), l.ref)
        for site in {o.platform for o in others}:
            o = best_cover(OMEGA[market[0]], [mk] + [x for x in others if x.platform == site], 3)
            if o and (best is None or o.margin > best[0].margin):
                best = o, mk, p
    return best


def fair_probs(part: list, now: float, max_age: float = PINNACLE_AGE) -> dict[tuple, dict]:
    """marché -> {issue: probabilité} : la marge de Pinnacle est retirée au prorata."""
    raw = defaultdict(dict)
    for q, market, cov in part:
        if q.odds > 1 and now - q.ts <= max_age and len(cov) == 1:
            raw[market][next(iter(cov))] = 1 / q.odds
    return {m: {r: p / sum(d.values()) for r, p in d.items()} for m, d in raw.items() if set(d) == OMEGA[m[0]]}


def find_values(c: Cluster, legs: dict[tuple, list[Leg]], now: float, min_edge: float) -> list[tuple]:
    out = []
    for market, fair in fair_probs(c.parts.get("pinnacle") or [], now).items():
        for l in legs.get(market, ()):
            p = sum(fair[r] for r in l.covers)
            edge = p * l.odds - 1
            if min_edge <= edge <= SUSPECT:
                kelly = min(0.02, 0.25 * edge / (l.odds - 1))         # quart de Kelly, 2 % du capital au plus
                out.append((edge, market, l, p, kelly))
    return sorted(out, key=lambda x: -x[0])


def market_name(m: tuple) -> str:
    return {"win2": "vainqueur", "win3": "1X2"}.get(m[0]) or (f"total {m[1]:g}" if m[0] == "total" else f"handicap {m[1]:+g} (équipe 1)")


# --------------------------------------------------------------------------- boucle

class Multi:
    def __init__(self, data: pathlib.Path, sources: list, stake_fetch=lambda: [], notify=None, days: float = 3, min_margin: float = 0.005,
                 maker_margin: float = 0.01, value_edge: float = 0.03, per_match: float = 100.0, every: float = 45.0,
                 min_stake: float = 10.0):
        self.data, self.sources, self.stake_fetch, self.notify = data, sources, stake_fetch, notify
        self.days, self.min_margin, self.maker_margin, self.value_edge = days, min_margin, maker_margin, value_edge
        self.per_match, self.every, self.min_stake = per_match, every, min_stake
        self.raw: list[dict] = []
        self.latest: dict[str, list] = {}
        self.active: dict[str, dict] = {}              # surebets visibles : clé -> {first, last, best}
        self.values_seen: set = set()
        self.errors: dict[str, tuple] = {}
        self.stats_file = data / "multi_stats.json"
        try:
            st = json.loads(self.stats_file.read_text(encoding="utf-8"))
        except Exception:
            st = {}
        self.stats = {"arbs": 0, "arb_gain": 0.0, "posted": 0, "filled": 0, "maker_gain": 0.0, "values": 0} | st.get("stats", {})
        self.orders: dict[str, dict] = {}              # ordres posés FICTIFS : match -> détail (perdus au redémarrage)
        self.last: dict = {}
        self.stop = threading.Event()

    # -- petits outils
    def _write(self, name: str, row: dict):
        now = dt.datetime.now(UTC)
        with open(self.data / f"{name}_{now:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now.isoformat(timespec="seconds")} | row, ensure_ascii=False) + "\n")

    def _save(self):
        self.stats_file.write_text(json.dumps({"stats": self.stats}), encoding="utf-8")

    def _alert(self, text: str):
        if self.notify:
            try:
                self.notify(text)
            except Exception:
                pass

    def _error(self, name: str, e: Exception):
        """Une même erreur n'est affichée qu'une fois par heure."""
        msg = f"{type(e).__name__}: {e}"[:200]
        if self.errors.get(name, ("", 0))[0] != msg or time.time() - self.errors[name][1] > 3600:
            hint = " → clé absente, fausse ou expirée ?" if getattr(e, "code", 0) in (401, 403) else ""
            log(f"  [multi] {name} illisible : {msg}{hint} (les autres sites continuent)")
            self.errors[name] = (msg, time.time())

    # -- un tour
    def cycle(self, now: dt.datetime | None = None):
        now = now or dt.datetime.now(UTC)
        bases = [e for e in poly_events(self.raw, self.days) if e.start > now]
        idx = Index(bases)
        stake = [e for e in stake_events(self.stake_fetch()) if e.start > now]
        bases += [e for e in stake if not idx.find(e)]
        idx = Index(bases)

        def load(src):
            try:
                self.latest[src.name] = src.refresh(now, lambda e: idx.find(e) is not None)
                self.errors.pop(src.name, None)
            except Exception as e:
                self._error(src.name, e)
                self.latest[src.name] = []             # rien de périmé
        if self.sources:
            with ThreadPoolExecutor(max_workers=len(self.sources)) as ex:
                list(ex.map(load, self.sources))
        stake = stake_events(self.stake_fetch())       # relues : la lecture des autres sites a pu durer
        others = [e for s in self.sources for e in self.latest[s.name] if not e.start or e.start > now]
        own = {id(b) for b in bases}
        names_of_bases = {b.ref.get("id") for b in bases if b.source == "stake"}
        others += [e for e in stake if id(e) not in own and e.ref["id"] not in names_of_bases]
        clusters = [c for c in cluster(bases, others) if len(c.parts) > 1]
        self._price(clusters)
        dropped = sum(bool(drop_strangers(c)) for c in clusters)
        clusters = [c for c in clusters if len(c.parts) > 1]
        best = self._evaluate(clusters, now)
        self.last = {"matchs": len(clusters), "ecartes": dropped, "best": best,
                     "sites": {s.name: sum(s.name in c.parts for c in clusters) for s in self.sources}
                     | {"stake": sum("stake" in c.parts for c in clusters)}}
        self._save()
        return clusters

    def _price(self, clusters: list[Cluster]):
        """Lit les carnets Polymarket des seuls marchés proposés aussi ailleurs."""
        todo = []
        for c in clusters:
            elsewhere = {m for s, part in c.parts.items() if s != "polymarket" for _, m, _ in part}
            keep = [x for x in c.parts.get("polymarket", ()) if x[1] in elsewhere]
            if "polymarket" in c.parts:
                c.parts["polymarket"] = keep
                todo += [q for q, _, _ in keep]
        tops = pm.fetch_tops([q.ref["token_id"] for q in todo]) if todo else {}
        for q in todo:
            price_poly(q, tops.get(q.ref["token_id"]))

    def _evaluate(self, clusters: list[Cluster], now: dt.datetime):
        t, seen, best, makers = time.time(), set(), None, {}
        for c in clusters:
            legs = legs_by_market(c, t)
            for market, ls in legs.items():
                o = find_arb(market, ls)
                if o and o.margin <= SUSPECT and (best is None or o.margin > best[0]):
                    best = o.margin, c.title, market_name(market), [l.platform for l in o.legs]
                if o and self.min_margin <= o.margin <= SUSPECT and o.max_stake >= self.min_stake:
                    key = f"{c.key}|{market}"
                    if self._arb(key, c, market, o, now):
                        seen.add(key)
                mk = find_maker(market, ls)
                if mk and self.maker_margin <= mk[0].margin <= SUSPECT and (c.key not in makers or mk[0].margin > makers[c.key][0][0].margin):
                    makers[c.key] = mk, c, market
            for v in find_values(c, legs, t, self.value_edge):
                self._value(c, *v)
        for key in [k for k in self.active if k not in seen]:
            a = self.active.pop(key)
            self._write("multi_lifetimes", {"key": key, "seconds": round(a["last"] - a["first"]), "best": round(a["best"], 4)})
        self._makers(makers, {c.key: c for c in clusters}, now)
        return best

    # -- surebets
    def confirm(self, market: tuple, opp):
        """Relit chaque jambe sur son site, puis recalcule. None si une cote a disparu ou si la marge n'y est plus."""
        by_name = {s.name: s for s in self.sources}

        def reread(l: Leg):
            q = l.ref["q"]
            try:
                if l.platform == "polymarket":
                    n = Quote(q.market, q.covers, 0, 0, q.label, dict(q.ref))
                    ok = price_poly(n, pm.fetch_tops([q.ref["token_id"]]).get(q.ref["token_id"]))
                    n = n if ok else None
                elif l.platform == "stake":
                    s = next((s for s in self.stake_fetch() if s.id == q.ref["id"]), None)
                    n = Quote(q.market, q.covers, s.odds[q.ref["k"]], label=q.label, ref=q.ref, ts=s.ts) if s and s.odds.get(q.ref["k"], 0) > 1 else None
                else:
                    n = by_name[l.platform].confirm(q)
            except Exception as e:
                self._error(l.platform, e)
                n = None
            return Leg(l.platform, l.label, l.covers, n.odds, n.avail, {"q": n}) if n and n.odds > 1 else None
        with ThreadPoolExecutor(max_workers=3) as ex:
            legs = list(ex.map(reread, opp.legs))
        if not all(legs) or any(time.time() - l.ref["q"].ts > CONFIRM_AGE for l in legs):
            return None
        o = best_cover(OMEGA[market[0]], legs, 3)
        return o if o and self.min_margin <= o.margin <= SUSPECT and o.max_stake >= self.min_stake else None

    def _arb(self, key, c: Cluster, market, opp, now) -> bool:
        o = self.confirm(market, opp)
        if not o:
            return False
        if key in self.active:
            self.active[key] |= {"last": time.time(), "best": max(self.active[key]["best"], o.margin)}
            return True
        self.active[key] = {"first": time.time(), "last": time.time(), "best": o.margin}
        stake = min(self.per_match, o.max_stake)
        self.stats["arbs"] += 1
        self.stats["arb_gain"] += stake * o.margin
        rows = [{"site": l.platform, "pari": l.label, "cote_nette": round(l.odds, 4), "mise": round(stake * f, 2)} for l, f in zip(o.legs, o.fractions)]
        self._write("multi_arbs", {"match": c.title, "sport": c.base.sport, "start": c.base.start.isoformat(), "marche": market_name(market),
                                   "marge": round(o.margin, 5), "mise": round(stake, 2), "jambes": rows})
        text = (f"[papier] surebet {o.margin * 100:+.2f} % · {c.title} · {market_name(market)} · "
                + " + ".join(f"{r['site']} « {r['pari']} » {r['cote_nette']:.2f} ({r['mise']:.0f} $)" for r in rows))
        log("  [multi] " + text)
        self._alert(text + "\nVérifie les règles des deux sites (prolongations, abandon, report) avant tout pari réel.")
        return True

    # -- ordres posés, fictifs
    def _makers(self, found: dict, by_key: dict, now: dt.datetime):
        for key, od in list(self.orders.items()):
            c = by_key.get(key)
            part = next((x for x in (c.parts.get("polymarket") or []) if x[0].ref["token_id"] == od["token"]), None) if c else None
            top = part[0].ref.get("top") if part else None
            if not part or not top or now >= c.base.start:
                del self.orders[key]
                self._write("multi_maker", {"event": "annule", "raison": "marché plus lisible ou match commencé"} | od["row"])
                continue
            # couverture disponible maintenant chez les autres sites, pour un achat à notre prix
            mk = Leg("polymarket", od["row"]["pari"], part[2], 1 / od["price"], float("inf"), {})
            rest = [l for l in legs_by_market(c, time.time()).get(part[1], ()) if l.platform != "polymarket"]
            opts = [o for s in {l.platform for l in rest} if (o := best_cover(OMEGA[part[1][0]], [mk] + [l for l in rest if l.platform == s], 3))]
            o = max(opts, key=lambda x: x.margin, default=None)
            if top.get("ask") and top["ask"] <= od["price"]:           # le marché est descendu jusqu'à nous : ordre pris
                del self.orders[key]
                margin = o.margin if o else -1.0
                gain = od["mise"] * margin if o else -od["mise"] * (od["price"] - (top.get("bid") or 0)) / od["price"]   # pas de couverture : revente
                self.stats["filled"] += 1
                self.stats["maker_gain"] += gain
                self._write("multi_maker", {"event": "pris", "marge_au_remplissage": round(margin, 5) if o else None, "gain": round(gain, 2)} | od["row"])
                log(f"  [multi] [papier] ordre posé PRIS · {c.title} · {gain:+.2f} $ après couverture")
            elif not o or o.margin < self.maker_margin / 2:
                del self.orders[key]
                self._write("multi_maker", {"event": "annule", "raison": "couverture devenue trop chère"} | od["row"])
        for key, ((o, leg, price), c, market) in found.items():
            if key in self.orders or c.base.start - now < dt.timedelta(minutes=10):
                continue
            stake = min(self.per_match, o.max_stake)
            if stake < self.min_stake:
                continue
            fraction = o.fractions[o.legs.index(leg)]
            if stake * fraction / price < leg.ref["q"].ref["top"]["min_size"]:
                continue
            hedge = next(l.platform for l in o.legs if l is not leg)
            row = {"match": c.title, "marche": market_name(market), "pari": leg.label, "prix": price, "couverture": hedge, "marge_si_pris": round(o.margin, 5)}
            self.orders[key] = {"token": leg.ref["q"].ref["token_id"], "price": price, "mise": stake, "row": row}
            self.stats["posted"] += 1
            self._write("multi_maker", {"event": "pose"} | row)

    # -- value bets
    def _value(self, c: Cluster, edge, market, leg, prob, kelly):
        key = (c.key, market, leg.platform, leg.covers)
        if key in self.values_seen:
            return
        self.values_seen.add(key)
        self.stats["values"] += 1
        self._write("multi_values", {"match": c.title, "start": c.base.start.isoformat(), "marche": market_name(market), "site": leg.platform, "pari": leg.label,
                                     "cote_nette": round(leg.odds, 4), "proba_pinnacle": round(prob, 4), "avantage": round(edge, 4),
                                     "part_capital": round(kelly, 4)})
        text = (f"[papier] value bet (PAS un surebet, peut perdre) {edge * 100:+.1f} % · {c.title} · {market_name(market)} · "
                f"{leg.platform} « {leg.label} » {leg.odds:.2f} · proba Pinnacle {prob * 100:.0f} % · mise max {kelly * 100:.1f} % du capital")
        log("  [multi] " + text)
        self._alert(text)

    def line(self) -> str:
        if not self.last:
            return "[multi] premier relevé des autres sites en cours (3 à 4 min au tout premier lancement)"
        s, b = self.stats, self.last["best"]
        sites = " · ".join(f"{k} {n}" for k, n in self.last["sites"].items() if n) or "aucun"
        return (f"[multi] {self.last['matchs']} matchs communs ({sites})"
                + (f" | meilleure marge {b[0] * 100:+.2f} % ({b[1][:32]}, {b[2]}, {'+'.join(b[3])})" if b else "")
                + f" | papier : {s['arbs']} surebets {s['arb_gain']:+.2f} $ · {s['filled']}/{s['posted']} ordres pris {s['maker_gain']:+.2f} $ · {s['values']} value bets")

    def run(self):
        while not self.stop.is_set():
            t0 = time.time()
            if self.raw:
                try:
                    self.cycle()
                except Exception as e:
                    self._error("comparaison", e)
            self.stop.wait(max(5.0, self.every - (time.time() - t0)) if self.raw else 1.0)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="multi").start()


def build_sources(names: list[str], env: dict, data: pathlib.Path, days: float) -> list:
    """Sources demandées. Une source à clé sans clé est simplement laissée de côté, avec une ligne d'explication."""
    out = []
    keyed = {"sxbet": ("SX_API_KEY", lambda k: SXBet(k, days)), "cloudbet": ("CLOUDBET_API_KEY", Cloudbet),
             "pinnacle": ("ODDS_API_KEY", lambda k: Pinnacle(k, data, int(env.get("ODDS_API_DAILY") or 15)))}
    for n in names:
        if n == "kalshi":
            out.append(Kalshi(data))
        elif n in keyed:
            var, make = keyed[n]
            if env.get(var):
                out.append(make(env[var]))
            else:
                log(f"Autres sites : {n} désactivé (pas de {var} dans .env)")
        else:
            raise ValueError(f"site inconnu : {n} (possibles : kalshi, sxbet, cloudbet, pinnacle)")
    return out
