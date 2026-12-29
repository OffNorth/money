"""Polymarket : découverte des matchs À VENIR (Gamma API) + carnets d'ordres (CLOB API). Lecture seule."""
from __future__ import annotations
import datetime as dt
import gzip
import json
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from arb import Leg, poly_effective_odds

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json", "Accept-Encoding": "gzip"}


def _http(url: str, body=None):
    data, h = None, dict(HEADERS)
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=40) as f:
        raw = f.read()
        if f.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw)


# étiquette (tag) Polymarket -> slug du sport chez Stake
TAG_SPORT = {"soccer": "soccer", "basketball": "basketball", "hockey": "ice-hockey", "tennis": "tennis", "baseball": "baseball", "mlb": "baseball",
             "mma": "mma", "ufc": "mma", "cfb": "american-football", "nfl": "american-football", "american-football": "american-football",
             "dota-2": "dota-2", "counter-strike": "counter-strike", "counter-strike-2": "counter-strike", "cs2": "counter-strike",
             "league-of-legends": "league-of-legends", "lol": "league-of-legends", "valorant": "valorant"}


def sport_of(event: dict) -> str:
    """Sport de l'événement, dans le vocabulaire de Stake ; « esports » si jeu non suivi ; "" si inconnu ou contradictoire."""
    tags = {str(t.get("slug") or "").lower() for t in event.get("tags") or []} | {str(event.get("seriesSlug") or "").lower()}
    found = {TAG_SPORT[t] for t in tags if t in TAG_SPORT}
    if len(found) == 1:
        return found.pop()
    return "esports" if not found and "esports" in tags else ""


@dataclass
class PolyToken:
    token_id: str
    label: str
    covers: frozenset
    fee_rate: float
    fee_exp: float


@dataclass
class PolyGame:
    id: str
    slug: str
    title: str
    sport: str
    start: dt.datetime        # UTC
    names: list[str]
    has_draw: bool
    tokens: list[PolyToken] = field(default_factory=list)
    stake_sport: str = ""     # même sport dans le vocabulaire de Stake ("" = inconnu)

    @property
    def omega(self) -> set:
        return set(self.names) | ({"Draw"} if self.has_draw else set())


def _parse_iso(s: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)
    except Exception:
        return None


def fetch_upcoming_events(days: int = 3) -> list[dict]:
    """Événements sport actifs se terminant dans les `days`+1 prochains jours (on filtre ensuite sur le début).
    Fenêtres d'1 jour (l'API refuse offset > ~2100) ; dédoublonnage par id."""
    now = dt.datetime.now(dt.timezone.utc)
    seen: dict[str, dict] = {}
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    for d in range(days + 1):
        lo, hi = now + dt.timedelta(days=d), now + dt.timedelta(days=d + 1)
        offset = 0
        while offset <= 2000:
            q = urllib.parse.urlencode(dict(active="true", closed="false", tag_id=1,
                                            end_date_min=lo.strftime(fmt), end_date_max=hi.strftime(fmt),
                                            limit=100, offset=offset))
            try:
                page = _http(f"{GAMMA}/events?{q}")
            except urllib.error.HTTPError as e:
                if e.code == 422:      # offset trop grand : on s'arrête pour cette fenêtre
                    break
                raise
            for e in page:
                seen[str(e["id"])] = e
            if len(page) < 100:
                break
            offset += 100
    return list(seen.values())


def parse_games(events: list[dict], horizon_days: float = 3.0) -> list[PolyGame]:
    now = dt.datetime.now(dt.timezone.utc)
    games: dict[str, PolyGame] = {}
    fee = lambda m: ((m.get("feeSchedule") or {}).get("rate", 0.0), (m.get("feeSchedule") or {}).get("exponent", 1.0))
    for e in events:
        if e.get("ended") or e.get("live"):
            continue
        start = _parse_iso(e.get("startTime") or "")
        if not start or start <= now or start > now + dt.timedelta(days=horizon_days):
            continue
        ml = [m for m in e.get("markets", [])
              if m.get("sportsMarketType") == "moneyline" and m.get("acceptingOrders") and m.get("clobTokenIds")]
        if not ml:
            continue
        gid = str(e.get("gameId") or e["id"])
        if gid in games:
            continue
        outcomes0 = json.loads(ml[0]["outcomes"])
        g = PolyGame(gid, e["slug"], e.get("title", ""), e.get("seriesSlug") or "?", start, [], False,
                     stake_sport=sport_of(e))
        if len(ml) == 1 and set(outcomes0) != {"Yes", "No"}:
            m = ml[0]
            g.names = list(outcomes0)
            fr, fx = fee(m)
            for name, t in zip(outcomes0, json.loads(m["clobTokenIds"])):
                g.tokens.append(PolyToken(t, name, frozenset({name}), fr, fx))
        else:
            titles = []
            for m in ml:
                if set(json.loads(m["outcomes"])) != {"Yes", "No"} or not m.get("groupItemTitle"):
                    titles = None
                    break
                t = m["groupItemTitle"]
                titles.append("Draw" if t.startswith("Draw") else t)
            if not titles or len(set(titles)) < 2:
                continue
            g.has_draw = "Draw" in titles
            g.names = [t for t in titles if t != "Draw"]
            omega = set(titles)
            for m, t in zip(ml, titles):
                yes, no = json.loads(m["clobTokenIds"])
                fr, fx = fee(m)
                g.tokens.append(PolyToken(yes, f"{t} (Yes)", frozenset({t}), fr, fx))
                g.tokens.append(PolyToken(no, f"{t} (No)", frozenset(omega - {t}), fr, fx))
        if len(g.names) == 2 and g.tokens and len(set(g.names)) == 2:
            games[gid] = g
    return list(games.values())


def event_finished(slug: str):
    """True si l'événement Polymarket est clos/terminé, False sinon, None si introuvable ou erreur réseau."""
    try:
        ev = _http(f"{GAMMA}/events?" + urllib.parse.urlencode({"slug": slug}))
    except Exception:
        return None
    if not ev:
        return None
    return bool(ev[0].get("closed") or ev[0].get("ended"))


def fetch_book(token_id: str) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Carnet complet d'un jeton : (asks du moins cher au plus cher, bids du plus cher au moins cher), en (prix, parts)."""
    books = _http(f"{CLOB}/books", [{"token_id": token_id}])
    b = books[0] if books else {}
    asks = sorted((float(a["price"]), float(a["size"])) for a in b.get("asks", []))
    bids = sorted(((float(a["price"]), float(a["size"])) for a in b.get("bids", [])), reverse=True)
    return asks, bids


def fetch_asks_depth(token_ids: list[str], chunk: int = 100, workers: int = 8) -> dict[str, list[tuple[float, float]]]:
    """token_id -> liste (prix, taille en shares) des asks, du moins cher au plus cher.
    Les requêtes (100 tokens chacune) partent en parallèle : ~1000 tokens en ~1-2 s."""
    chunks = [token_ids[i:i + chunk] for i in range(0, len(token_ids), chunk)]
    if not chunks:
        return {}

    def one(tokens):
        return _http(f"{CLOB}/books", [{"token_id": t} for t in tokens])

    out: dict[str, list[tuple[float, float]]] = {}
    with ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as ex:
        for books in ex.map(one, chunks):
            for b in books:
                out[b["asset_id"]] = sorted((float(a["price"]), float(a["size"])) for a in b.get("asks", []))
    return out


def game_legs(g: PolyGame, asks: dict[str, list[tuple[float, float]]]) -> list[Leg]:
    legs = []
    for t in g.tokens:
        book = asks.get(t.token_id)
        if not book or not (0 < book[0][0] < 1):
            continue
        price, size = book[0]
        odds = poly_effective_odds(price, t.fee_rate, t.fee_exp)
        legs.append(Leg("polymarket", t.label, t.covers, odds, avail=size * price,
                        ref={"token_id": t.token_id, "ask": price, "shares": size,
                             "fee_rate": t.fee_rate, "fee_exp": t.fee_exp}))
    return legs


def fetch_tops(token_ids: list[str], chunk: int = 200, workers: int = 4) -> dict[str, dict]:
    """token_id -> {"ask", "ask_size", "bid", "tick", "min_size"} : meilleurs prix seulement (None si le côté est vide)."""
    chunks = [token_ids[i:i + chunk] for i in range(0, len(token_ids), chunk)]
    if not chunks:
        return {}
    out = {}
    with ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as ex:
        for books in ex.map(lambda c: _http(f"{CLOB}/books", [{"token_id": t} for t in c]), chunks):
            for b in books:
                ask = min(((float(a["price"]), float(a["size"])) for a in b.get("asks", [])), default=(None, 0.0))
                bid = max((float(a["price"]) for a in b.get("bids", [])), default=None)
                out[b["asset_id"]] = {"ask": ask[0], "ask_size": ask[1], "bid": bid, "tick": float(b.get("tick_size") or 0.01),
                                      "min_size": float(b.get("min_order_size") or 5)}
    return out
