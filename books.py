"""Autres sites de paris, en LECTURE SEULE : Kalshi, SX Bet, Cloudbet, et Pinnacle (via The Odds API) comme référence de prix.
Aucune fonction de ce fichier n'envoie de pari. Chaque source rend des `Event` avec le même vocabulaire :

  équipe « 1 » / équipe « 2 » (ordre de la source ; multi.py remet dans le même sens), « X » = nul, « O » / « U » = plus / moins
  marché ("win2",)          vainqueur, 2 issues
         ("win3",)          1X2 (football : 90 minutes)
         ("total", 2.5)     plus / moins, ligne en .5 seulement (jamais de remboursement)
         ("spread", -1.5)   handicap de l'équipe 1, ligne en .5 seulement

Règle des prolongations : foot = 90 minutes ; hockey, basket, foot US, baseball = prolongations comprises, comme sur Polymarket.
Un marché qui suit une autre règle est ignoré : le comparer créerait de faux surebets."""
from __future__ import annotations
import datetime as dt
import gzip
import json
import pathlib
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from arb import poly_effective_odds

UTC = dt.timezone.utc
LINE_SPORTS = {"soccer", "basketball", "ice-hockey", "american-football", "baseball"}   # sports où totaux et handicaps sont comparés
OMEGA = {"win2": {"1", "2"}, "win3": {"1", "X", "2"}, "total": {"O", "U"}, "spread": {"1", "2"}}


@dataclass
class Quote:
    market: tuple
    covers: frozenset
    odds: float                    # cote décimale EFFECTIVE (frais compris)
    avail: float = float("inf")    # mise max ($) à ce prix ; inf = non communiquée par le site
    label: str = ""
    ref: dict = field(default_factory=dict)
    ts: float = 0.0


@dataclass
class Event:
    source: str
    sport: str                     # vocabulaire de Stake
    names: tuple                   # (équipe 1, équipe 2)
    start: dt.datetime | None = None
    day: dt.date | None = None     # date à New York quand l'heure n'est pas donnée (Kalshi)
    codes: tuple = ()              # codes courts des équipes ("chi", "atl") si connus
    women: bool = False
    quotes: list = field(default_factory=list)
    ref: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- outils

_WOMEN = re.compile(r"women|femme|f[ée]minin|ladies|\bw(nba|cba|nbl|cbb|kbl)|cwbb|ncaaw|wncaa|\(w\)|\bwta\b", re.I)


def is_women(*texts: str) -> bool:
    return any(_WOMEN.search(t or "") for t in texts)


def half_line(x) -> bool:
    """Vrai pour 2.5, -1.5… : une ligne entière peut être remboursée, une ligne en quart réglée à moitié."""
    try:
        return abs(abs(float(x)) % 1 - 0.5) < 1e-9
    except (TypeError, ValueError):
        return False


def _nth_sunday(year: int, month: int, n: int) -> dt.date:
    d = dt.date(year, month, 1)
    return d + dt.timedelta(days=(6 - d.weekday()) % 7 + 7 * (n - 1))


def et_offset(day: dt.date) -> dt.timedelta:
    """Décalage de New York ce jour-là (calculé ici : Windows n'a pas la base des fuseaux horaires)."""
    summer = _nth_sunday(day.year, 3, 2) <= day < _nth_sunday(day.year, 11, 1)
    return dt.timedelta(hours=-4 if summer else -5)


def et_day(t: dt.datetime) -> dt.date:
    t = t.astimezone(UTC)
    return (t + et_offset(t.date())).date()


class HttpError(Exception):
    def __init__(self, code: int, host: str):
        super().__init__(f"HTTP {code} ({host})")      # ni adresse complète ni en-tête : ils peuvent contenir une clé
        self.code = code


class Http:
    """GET JSON, espacé d'au moins `gap` secondes ; attend et réessaie si le site répond « trop de requêtes »."""

    def __init__(self, gap: float = 0.3, headers: dict | None = None, retries: int = 5):
        self.gap, self.headers, self.retries = gap, headers or {}, retries
        self.lock = threading.Lock()
        self.last = 0.0
        self.resp_headers: dict = {}

    def get(self, url: str):
        host = urllib.parse.urlsplit(url).netloc
        for attempt in range(self.retries + 1):
            with self.lock:
                wait = self.last + self.gap - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json",
                                                       "Accept-Encoding": "gzip", **self.headers})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                    self.resp_headers = {k.lower(): v for k, v in r.headers.items()}
                    if self.resp_headers.get("content-encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return json.loads(raw)
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < self.retries:
                    time.sleep(1 + attempt)
                    continue
                raise HttpError(e.code, host) from None
        raise HttpError(429, host)


def _iso(s) -> dt.datetime | None:
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)
    except ValueError:
        return None


class Source:
    """Une source garde ses derniers événements ; `refresh(now, wanted)` les relit, `confirm(quote)` relit UNE cote."""
    name = ""

    def refresh(self, now: dt.datetime, wanted) -> list[Event]:
        raise NotImplementedError

    def confirm(self, q: Quote) -> Quote | None:
        raise NotImplementedError


# --------------------------------------------------------------------------- Kalshi (sans clé)

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_FEE = 0.07                              # frais preneur : 0,07 × p × (1 − p) par contrat
KALSHI_TAG = {"soccer": "soccer", "basketball": "basketball", "hockey": "ice-hockey", "football": "american-football",
              "baseball": "baseball", "tennis": "tennis", "mma": "mma"}
KALSHI_ESPORT = (("CS2", "counter-strike"), ("VALORANT", "valorant"), ("LOL", "league-of-legends"), ("DOTA", "dota-2"))
_K_SERIES = re.compile(r"^KX(.+?)(GAME|MATCH|FIGHT|SPREAD|TOTAL)$")
_K_PART = re.compile(r"(\d(H|Q|P)|TEAM|F5|SERIES|MAP|SET|GOALEVERY|ASIN|ESOCCER)$")       # mi-temps, quart, équipe seule… : ignorés
_K_SUFFIX = re.compile(r"^(\d{2})([A-Z]{3})(\d{2})(\d{4})?(.+)$")
_MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}


def kalshi_sport(ticker: str, tags) -> str:
    for mark, sport in KALSHI_ESPORT:
        if mark in ticker:
            return sport
    found = {KALSHI_TAG[t.lower()] for t in tags or [] if t.lower() in KALSHI_TAG}
    return found.pop() if len(found) == 1 else ""


def _kalshi_when(suffix: str):
    """« 26DEC291130LIOTTS » -> (date à New York, début UTC ou None, « LIOTTS »)."""
    m = _K_SUFFIX.match(suffix)
    if not m or m[2] not in _MONTHS:
        return None
    try:
        day = dt.date(2000 + int(m[1]), _MONTHS[m[2]], int(m[3]))
        start = None
        if m[4]:
            start = dt.datetime(day.year, day.month, day.day, int(m[4][:2]), int(m[4][2:]), tzinfo=UTC) - et_offset(day)
    except ValueError:
        return None
    return day, start, m[5]


def _k_quotes(m: dict, market: tuple, yes: frozenset, no: frozenset, what: str) -> list[Quote]:
    out = []
    for side, cov, mk, ask, size in (("yes", yes, market, m.get("yes_ask_dollars"), m.get("yes_ask_size_fp")),
                                     ("no", no, market, m.get("no_ask_dollars"), m.get("yes_bid_size_fp"))):
        try:
            p, n = float(ask), float(size)
        except (TypeError, ValueError):
            continue
        if not 0 < p < 1 or n <= 0:
            continue
        out.append(Quote(mk, cov, poly_effective_odds(p, KALSHI_FEE), n * p, f"{what} ({side.upper()})",
                         {"ticker": m["ticker"], "side": side, "price": p}, time.time()))
    return out


def parse_kalshi(events: list[dict], sport: str, league: str) -> list[Event]:
    """Assemble GAME, SPREAD et TOTAL d'un même match (même fin de ticker). Sans marché GAME, le match est ignoré."""
    by_suffix: dict[str, dict] = {}
    for e in events:
        series, _, suffix = e["event_ticker"].partition("-")
        k = _K_SERIES.match(series)
        if k and suffix:
            kind = {"MATCH": "GAME", "FIGHT": "GAME"}.get(k[2], k[2])
            by_suffix.setdefault(suffix, {})[kind] = e
    out = []
    for suffix, parts in by_suffix.items():
        when, game = _kalshi_when(suffix), parts.get("GAME")
        if not when or not game:
            continue
        day, start, rest = when
        active = lambda e: [m for m in e.get("markets") or [] if m.get("status") in (None, "active", "open")]
        ms = {m["ticker"].rsplit("-", 1)[-1]: m for m in active(game)}
        tie = ms.pop("TIE", None)
        if len(ms) != 2 or (sport == "soccer") != bool(tie):       # qualification au foot, nul possible ailleurs : autre règle
            continue
        c1, c2 = sorted(ms, key=lambda c: not rest.startswith(c))
        names = (ms[c1].get("yes_sub_title") or "", ms[c2].get("yes_sub_title") or "")
        if not all(names):
            continue
        ev = Event("kalshi", sport, names, start, day, (c1.lower(), c2.lower()),
                   is_women(league, game.get("title"), ms[c1].get("rules_primary")),
                   ref={"ticker": game["event_ticker"]})
        market = ("win3",) if tie else ("win2",)
        omega = OMEGA[market[0]]
        for m, r, what in ((ms[c1], "1", names[0]), (ms[c2], "2", names[1]), (tie, "X", "Nul")):
            if m:
                ev.quotes += _k_quotes(m, market, frozenset({r}), frozenset(omega - {r}), what)
        if sport in LINE_SPORTS:
            for m in active(parts.get("TOTAL") or {}):
                if m.get("strike_type") == "greater" and half_line(m.get("floor_strike")):
                    ln = float(m["floor_strike"])
                    ev.quotes += _k_quotes(m, ("total", ln), frozenset("O"), frozenset("U"), f"Plus de {ln:g}")
            for m in active(parts.get("SPREAD") or {}):
                team = re.sub(r"\d+$", "", m["ticker"].rsplit("-", 1)[-1])
                if m.get("strike_type") != "greater" or not half_line(m.get("floor_strike")) or team not in (c1, c2):
                    continue
                ln, r = float(m["floor_strike"]), "1" if team == c1 else "2"
                ev.quotes += _k_quotes(m, ("spread", -ln if r == "1" else ln), frozenset(r), frozenset("12") - {r},
                                       f"{names[r == '2']} -{ln:g}")
        out.append(ev)
    return out


class Kalshi(Source):
    name = "kalshi"
    DISCOVER_EVERY = 6 * 3600.0
    QUIET_EVERY = 1800.0                       # compétition sans match commun : relue rarement

    def __init__(self, data: pathlib.Path, http: Http | None = None):
        self.http = http or Http(gap=0.35)
        self.file = data / "kalshi_series.json"
        self.leagues: dict[str, dict] = {}     # "NBA" -> {"sport", "series": [...]}
        self.discovered = 0.0
        self.cache: dict[str, tuple] = {}      # ligue -> (instant, événements)
        try:
            d = json.loads(self.file.read_text(encoding="utf-8"))
            self.leagues, self.discovered = d["leagues"], float(d["ts"])
        except Exception:
            pass

    def discover(self):
        """Liste des compétitions qui ont des matchs ouverts (~1 min, gardée 6 h dans data/)."""
        tags = {s["ticker"]: s.get("tags") for s in self.http.get(f"{KALSHI}/series?category=Sports").get("series") or []}
        found, cursor = set(), ""
        for _ in range(200):
            d = self.http.get(f"{KALSHI}/events?status=open&limit=200" + (f"&cursor={cursor}" if cursor else ""))
            found |= {e["series_ticker"] for e in d.get("events") or []}
            cursor = d.get("cursor")
            if not cursor:
                break
        leagues: dict[str, dict] = {}
        for s in sorted(found & set(tags)):
            m = _K_SERIES.match(s)
            sport = kalshi_sport(s, tags[s])
            if m and sport and not _K_PART.search(m[1]):
                leagues.setdefault(m[1], {"sport": sport, "series": []})["series"].append(s)
        self.leagues = {k: v for k, v in leagues.items() if any(not s.endswith(("SPREAD", "TOTAL")) for s in v["series"])}
        self.discovered = time.time()
        self.file.write_text(json.dumps({"ts": self.discovered, "leagues": self.leagues}), encoding="utf-8")

    def _league(self, lg: str, only_game: bool = False) -> list[Event]:
        info, evs = self.leagues[lg], []
        for s in info["series"]:
            if only_game and s.endswith(("SPREAD", "TOTAL")):
                continue
            d = self.http.get(f"{KALSHI}/events?series_ticker={s}&status=open&with_nested_markets=true&limit=200")
            evs += d.get("events") or []
        return parse_kalshi(evs, info["sport"], lg)

    def refresh(self, now, wanted) -> list[Event]:
        if time.time() - self.discovered > self.DISCOVER_EVERY:
            self.discover()
        for lg in self.leagues:
            ts, evs = self.cache.get(lg, (0.0, []))
            useful = any(wanted(e) for e in evs)
            if ts and not useful and time.time() - ts < self.QUIET_EVERY:
                continue
            t0 = time.time()
            evs = self._league(lg, only_game=not useful)
            if not useful and any(wanted(e) for e in evs):          # match commun : totaux et handicaps en plus
                evs = self._league(lg)
            self.cache[lg] = (t0, evs)
        return [e for _, evs in self.cache.values() for e in evs]

    def confirm(self, q: Quote) -> Quote | None:
        m = self.http.get(f"{KALSHI}/markets/{q.ref['ticker']}").get("market") or {}
        if m.get("status") != "active":
            return None
        return next((n for n in _k_quotes(m, q.market, q.covers, q.covers, "") if n.ref["side"] == q.ref["side"]), None)


# --------------------------------------------------------------------------- SX Bet (clé gratuite)

SX = "https://api.sx.bet"
SX_SPORT = {1: "basketball", 2: "ice-hockey", 3: "baseball", 5: "soccer", 6: "tennis", 7: "mma", 8: "american-football"}
SX_ESPORT = (("lol", "league-of-legends"), ("league of legends", "league-of-legends"), ("cs2", "counter-strike"),
             ("counter", "counter-strike"), ("dota", "dota-2"), ("valorant", "valorant"))
SX_COMMISSION = 0.01                           # 1 % du gain net d'un pari preneur gagnant (taux par défaut)
SX_ONE = 10 ** 20


def sx_market(m: dict) -> tuple | None:
    """(sport, marché, issues de « outcomeOne ») ou None si le marché n'est pas comparable."""
    league = str(m.get("leagueLabel") or "")
    sport = SX_SPORT.get(m.get("sportId"))
    if m.get("sportId") == 9:
        sport = next((s for k, s in SX_ESPORT if league.lower().startswith(k)), None)
    if not sport or m.get("isQuarterLineMarket"):
        return None
    t, one = m.get("type"), str(m.get("outcomeOneName") or "")
    ot = sport in ("basketball", "ice-hockey", "american-football", "baseball")
    if t == 1 and sport == "soccer":           # 52 au foot = remboursé si nul : autre règle, ignoré
        side = {m["teamOneName"]: "1", m["teamTwoName"]: "2", "Tie": "X", "Draw": "X"}.get(one)
        return (sport, ("win3",), frozenset(side)) if side else None
    if (t == 226 and ot) or (t == 52 and not ot and sport != "soccer"):
        return (sport, ("win2",), frozenset("1")) if one == m["teamOneName"] else None
    if sport not in LINE_SPORTS or not half_line(m.get("line")):
        return None
    if t == (28 if ot else 2) and one.startswith("Over"):
        return sport, ("total", float(m["line"])), frozenset("O")
    if t == (342 if ot else 3) and one.startswith(m["teamOneName"]):
        return sport, ("spread", float(m["line"])), frozenset("1")
    return None


def sx_quote(level: dict | None, commission: float = SX_COMMISSION):
    """Niveau d'un parieur qui attend sur l'AUTRE issue -> (cote nette pour nous, mise max en $)."""
    if not level:
        return None
    maker = int(level["percentageOdds"])
    if not 0 < maker < SX_ONE:
        return None
    price = (SX_ONE - maker) / SX_ONE
    capacity = int(level["size"]) * (SX_ONE - maker) // maker / 1e6
    return 1 + (1 / price - 1) * (1 - commission), capacity


class SXBet(Source):
    name = "sxbet"
    MARKETS_EVERY = 600.0

    def __init__(self, key: str, days: float = 3, http: Http | None = None):
        self.http = http or Http(gap=0.15, headers={"x-sx-api-key": key})
        self.days, self.markets, self.markets_ts = days, [], 0.0

    def _load_markets(self, now):
        out, key, limit = [], None, now.timestamp() + self.days * 86400
        for _ in range(150):
            d = self.http.get(f"{SX}/markets/active?type=1,2,3,28,342,226,52&pageSize=100"
                              + (f"&paginationKey={key}" if key else ""))["data"]
            for m in d["markets"]:
                k = sx_market(m) if m.get("gameTime", 0) < limit else None
                if k:
                    out.append((m, k))
            key = d.get("nextKey")
            if not key or not d["markets"]:
                break
        self.markets, self.markets_ts = out, time.time()

    def _best(self, hashes: list[str]) -> dict:
        out = {}
        for i in range(0, len(hashes), 100):
            d = self.http.get(f"{SX}/orders-v3/odds/best?marketHashes=" + ",".join(hashes[i:i + 100]))
            out.update({b["marketHash"]: b for b in d["data"]["bestOdds"]})
        return out

    @staticmethod
    def _quotes(m, market, one, best) -> list[Quote]:
        out, two = [], frozenset(OMEGA[market[0]]) - one
        # pour jouer « outcomeOne », on prend l'offre de ceux qui attendent sur « outcomeTwo », et inversement
        for side, cov, level, name in (("one", one, best.get("outcomeTwo"), m["outcomeOneName"]),
                                       ("two", two, best.get("outcomeOne"), m["outcomeTwoName"])):
            r = sx_quote(level)
            if r and r[1] > 0:
                out.append(Quote(market, cov, r[0], r[1], name, {"hash": m["marketHash"], "side": side, "m": m}, time.time()))
        return out

    def refresh(self, now, wanted) -> list[Event]:
        if time.time() - self.markets_ts > self.MARKETS_EVERY:
            self._load_markets(now)
        evs: dict[str, Event] = {}
        kept = []
        for m, (sport, market, one) in self.markets:
            start = dt.datetime.fromtimestamp(m["gameTime"], UTC)
            if start <= now:
                continue
            e = evs.setdefault(m["sportXeventId"], Event("sxbet", sport, (m["teamOneName"], m["teamTwoName"]), start,
                                                         women=is_women(m.get("leagueLabel"), m["teamOneName"])))
            kept.append((e, m, market, one))
        useful = {id(e) for e in evs.values() if wanted(e)}
        kept = [k for k in kept if id(k[0]) in useful]
        best = self._best([m["marketHash"] for _, m, _, _ in kept])
        for e, m, market, one in kept:
            e.quotes += self._quotes(m, market, one, best.get(m["marketHash"]) or {})
        return list(evs.values())

    def confirm(self, q: Quote) -> Quote | None:
        m = q.ref["m"]
        best = self._best([m["marketHash"]]).get(m["marketHash"]) or {}
        k = sx_market(m)
        return next((n for n in self._quotes(m, k[1], k[2], best) if n.ref["side"] == q.ref["side"]), None) if k else None


# --------------------------------------------------------------------------- Cloudbet (clé du compte)

CLOUDBET = "https://sports-api.cloudbet.com/pub/v2/odds"
CB_SPORT = {"soccer": "soccer", "basketball": "basketball", "ice-hockey": "ice-hockey", "american-football": "american-football",
            "baseball": "baseball", "tennis": "tennis", "mma": "mma", "counter-strike": "counter-strike", "dota-2": "dota-2",
            "league-of-legends": "league-of-legends", "valorant": "valorant"}
CB_KIND = {"matchodds": "win3", "moneyline": "win2", "winner": "win2", "total": "total", "totals": "total", "totalgoals": "total",
           "handicap": "spread", "asianhandicap": "spread", "runline": "spread", "puckline": "spread", "spread": "spread"}


def parse_cloudbet(e: dict, sport: str, league: str = "") -> Event | None:
    if not e.get("home") or not e.get("away") or e.get("status") != "TRADING":     # TRADING_LIVE = match commencé
        return None
    start = _iso(e.get("startTime") or e.get("cutoffTime"))
    ev = Event("cloudbet", sport, (e["home"]["name"], e["away"]["name"]), start,
               women=is_women(league, e["home"]["name"]), ref={"id": e["id"]})
    ot = sport in ("basketball", "ice-hockey", "american-football", "baseball")
    for key, mk in (e.get("markets") or {}).items():
        kind = CB_KIND.get(key.split(".", 1)[-1].replace("_", "").replace("-", "").lower())
        if not kind or (kind == "win3") != (sport == "soccer") and kind in ("win2", "win3"):
            continue
        if kind in ("total", "spread") and sport not in LINE_SPORTS:
            continue
        for period, sub in (mk.get("submarkets") or {}).items():
            periods = {p.partition("=")[2] for p in period.split("&") if p.startswith("period=")}
            full = "ft" in periods and "ot" in periods if ot else periods in ({"ft"}, set()) or (sport != "soccer" and periods <= {"ft", "ot"})
            if not full:
                continue
            for s in sub.get("selections") or []:
                if s.get("status") != "SELECTION_ENABLED" or s.get("side", "BACK") != "BACK":
                    continue
                cov = {"home": "1", "away": "2", "draw": "X", "over": "O", "under": "U"}.get(s.get("outcome"))
                params = dict(urllib.parse.parse_qsl(s.get("params") or ""))
                line = params.get("total" if kind == "total" else "handicap")
                extra = set(params) - {"total", "handicap"}
                if extra or cov not in OMEGA[kind] or not float(s.get("price") or 0) > 1:
                    continue
                if kind in ("total", "spread"):
                    if not half_line(line):
                        continue
                    market = (kind, float(line))               # handicap : ligne de l'équipe à domicile pour les deux issues
                else:
                    market = (kind,)
                ev.quotes.append(Quote(market, frozenset(cov), float(s["price"]), float("inf"),   # mise max : dans la devise du compte, donc non lue
                                      
                                       f"{s['outcome']} {line or ''}".strip(), {"id": e["id"], "sport": sport}, time.time()))
    return ev


class Cloudbet(Source):
    name = "cloudbet"
    LIST_EVERY, QUIET_EVERY = 3600.0, 1800.0

    def __init__(self, key: str, http: Http | None = None):
        self.http = http or Http(gap=0.3, headers={"X-API-Key": key})
        self.comps: list[tuple] = []           # (clé, sport)
        self.comps_ts = 0.0
        self.cache: dict[str, tuple] = {}

    def refresh(self, now, wanted) -> list[Event]:
        if time.time() - self.comps_ts > self.LIST_EVERY:
            comps = []
            for s in self.http.get(f"{CLOUDBET}/sports").get("sports") or []:
                if s.get("eventCount") and s["key"] in CB_SPORT:
                    d = self.http.get(f"{CLOUDBET}/sports/{s['key']}")
                    comps += [(c["key"], CB_SPORT[s["key"]]) for cat in d.get("categories") or []
                              for c in cat.get("competitions") or [] if c.get("eventCount")]
            self.comps, self.comps_ts = comps, time.time()
            self.cache = {k: v for k, v in self.cache.items() if k in {c for c, _ in comps}}
        for key, sport in self.comps:
            ts, evs = self.cache.get(key, (0.0, []))
            if ts and not any(wanted(e) for e in evs) and time.time() - ts < self.QUIET_EVERY:
                continue
            t0 = time.time()
            d = self.http.get(f"{CLOUDBET}/competitions/{key}")
            evs = [x for x in (parse_cloudbet(e, sport, f"{d.get('name')} {key}") for e in d.get("events") or []) if x]
            self.cache[key] = (t0, evs)
        return [e for _, evs in self.cache.values() for e in evs]

    def confirm(self, q: Quote) -> Quote | None:
        ev = parse_cloudbet(self.http.get(f"{CLOUDBET}/events/{q.ref['id']}"), q.ref["sport"])
        return next((n for n in ev.quotes if n.market == q.market and n.covers == q.covers), None) if ev else None


# --------------------------------------------------------------------------- Pinnacle, par The Odds API (référence seulement)

ODDSAPI = "https://api.the-odds-api.com/v4"
OA_GROUP = {"Soccer": "soccer", "Basketball": "basketball", "American Football": "american-football", "Ice Hockey": "ice-hockey",
            "Baseball": "baseball", "Tennis": "tennis", "Mixed Martial Arts": "mma"}


def parse_oddsapi(e: dict, sport: str, league: str = "", with_quotes: bool = True) -> Event | None:
    if not e.get("home_team") or not e.get("away_team"):
        return None
    home, away = e["home_team"], e["away_team"]
    ev = Event("pinnacle", sport, (home, away), _iso(e.get("commence_time")), women=is_women(league))
    book = next((b for b in e.get("bookmakers") or [] if b.get("key") == "pinnacle"), None) if with_quotes else None
    for mk in (book or {}).get("markets") or []:
        seen = _iso(mk.get("last_update") or book.get("last_update"))
        for o in mk.get("outcomes") or []:
            side = {home: "1", away: "2", "Draw": "X", "Over": "O", "Under": "U"}.get(o.get("name"))
            if mk["key"] == "h2h":
                market = ("win3",) if sport == "soccer" else ("win2",)
            elif not half_line(o.get("point")) or sport not in LINE_SPORTS:
                continue
            elif mk["key"] == "totals":
                market = ("total", float(o["point"]))
            elif mk["key"] == "spreads":
                market = ("spread", float(o["point"]) * (1 if side == "1" else -1))
            else:
                continue
            if side in OMEGA[market[0]] and float(o.get("price") or 0) > 1:
                ev.quotes.append(Quote(market, frozenset(side), float(o["price"]), label=str(o["name"]),
                                       ts=seen.timestamp() if seen else time.time()))
    return ev


class Pinnacle(Source):
    """Le forfait gratuit donne ~500 crédits par mois : chaque relevé coûte 1 crédit par type de marché.
    On ne dépense donc que pour la compétition qui a le plus de matchs communs bientôt, dans un budget par jour."""
    name = "pinnacle"

    def __init__(self, key: str, data: pathlib.Path, daily: int = 15, every: float = 3600.0, soon_h: float = 6.0, http: Http | None = None):
        self.http = http or Http(gap=0.3, headers={"x-api-key": key}, retries=2)
        self.daily, self.every, self.soon = daily, every, dt.timedelta(hours=soon_h)
        self.file = data / "oddsapi_usage.json"
        self.sports: list[tuple] = []
        self.sports_ts = self.last = 0.0
        self.upcoming: dict[str, list] = {}
        self.cache: dict[str, list] = {}
        self.remaining: int | None = None
        try:
            self.usage = json.loads(self.file.read_text(encoding="utf-8"))
        except Exception:
            self.usage = {}

    def spent_today(self) -> int:
        return int(self.usage.get(dt.datetime.now(UTC).date().isoformat(), 0))

    def _spend(self, n: int):
        self.usage = {dt.datetime.now(UTC).date().isoformat(): self.spent_today() + n}
        self.file.write_text(json.dumps(self.usage), encoding="utf-8")

    def refresh(self, now, wanted) -> list[Event]:
        if time.time() - self.last >= self.every and self.spent_today() < self.daily:
            if time.time() - self.sports_ts > 6 * 3600:            # listes : gratuites
                self.sports = [(s["key"], OA_GROUP[s["group"]]) for s in self.http.get(f"{ODDSAPI}/sports/")
                               if s.get("active") and not s.get("has_outrights") and s.get("group") in OA_GROUP]
                self.upcoming = {k: [x for x in (parse_oddsapi(e, sp, k, False) for e in self.http.get(f"{ODDSAPI}/sports/{k}/events")) if x]
                                 for k, sp in self.sports}
                self.sports_ts = time.time()
            near = lambda e: e.start and now < e.start < now + self.soon and wanted(e)
            count = {k: sum(map(near, evs)) for k, evs in self.upcoming.items()}
            order = sorted((k for k in count if count[k]), key=lambda k: (k in self.cache, -count[k]))
            for k in order[:1]:
                sport = dict(self.sports)[k]
                markets = "h2h,spreads,totals" if sport in LINE_SPORTS else "h2h"
                cost = markets.count(",") + 1
                if self.spent_today() + cost > self.daily or (self.remaining is not None and self.remaining < cost):
                    break
                self._spend(cost)                                   # compté avant l'appel : jamais sous-estimé
                self.last = time.time()
                q = urllib.parse.urlencode({"bookmakers": "pinnacle", "markets": markets, "oddsFormat": "decimal"})
                self.cache[k] = [x for x in (parse_oddsapi(e, sport, k) for e in self.http.get(f"{ODDSAPI}/sports/{k}/odds?{q}")) if x]
                try:
                    self.remaining = int(float(self.http.resp_headers.get("x-requests-remaining")))
                except (TypeError, ValueError):
                    pass
        self.cache = {k: v for k, v in ((k, [e for e in evs if e.start and e.start > now]) for k, evs in self.cache.items()) if v}
        return [e for evs in self.cache.values() for e in evs]
