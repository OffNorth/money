"""Comparaison entre sites : formats des API (exemples recopiés des vraies réponses), appariement, calculs. Aucun accès réseau."""
import argparse
import datetime as dt
import json
import time

import pytest

import books
import multi
import pm_prematch as pm
import scan
from arb import Leg, poly_effective_odds
from books import Event, Quote

NOW = dt.datetime.now(books.UTC).replace(microsecond=0)
START = NOW + dt.timedelta(hours=5)
ONE, TWO, X, O, U = (frozenset(c) for c in "12XOU")


def q(market, cov, odds, avail=1000.0, ts=None, **ref):
    return Quote(market, frozenset(cov), odds, avail, "".join(sorted(cov)), ref, ts or time.time())


def ev(src, names, quotes=(), sport="basketball", start=START, **kw):
    return Event(src, sport, names, start, quotes=list(quotes), ref=kw.pop("ref", {"slug": "s", "id": "s"}), **kw)


# --------------------------------------------------------------- outils

@pytest.mark.parametrize("line,ok", [(2.5, True), (-1.5, True), ("0.5", True), (2, False), (2.25, False), (-0.75, False), (None, False)])
def test_seules_les_lignes_en_demi(line, ok):
    assert books.half_line(line) is ok


def test_jour_a_new_york_ete_hiver():
    f = lambda *a: books.et_day(dt.datetime(*a, tzinfo=books.UTC))
    assert f(2026, 12, 30, 0) == dt.date(2026, 12, 29) and f(2026, 12, 30, 5) == dt.date(2026, 12, 30)
    assert f(2026, 7, 1, 4) == dt.date(2026, 7, 1) and f(2026, 7, 1, 3) == dt.date(2026, 6, 30)
    assert books.et_offset(dt.date(2026, 3, 7)) == dt.timedelta(hours=-5) and books.et_offset(dt.date(2026, 3, 8)) == dt.timedelta(hours=-4)
    assert books.et_offset(dt.date(2026, 10, 31)) == dt.timedelta(hours=-4) and books.et_offset(dt.date(2026, 11, 1)) == dt.timedelta(hours=-5)


@pytest.mark.parametrize("text,w", [("WNBA", True), ("NCAAWB", True), ("cwbb", True), ("Femmes - Division 1", True), ("NBA", False), ("KXWCGAME", False), ("cbb", False)])
def test_competitions_feminines(text, w):
    assert books.is_women(text) is w


def test_erreur_http_sans_adresse_ni_cle(monkeypatch):
    import urllib.error

    def boom(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "non", {}, None)
    monkeypatch.setattr(books.urllib.request, "urlopen", boom)
    with pytest.raises(books.HttpError) as e:
        books.Http(0, {"x-api-key": "SECRET"}).get("https://exemple.test/a?cle=SECRET")
    assert "SECRET" not in str(e.value) and e.value.code == 401


# --------------------------------------------------------------- Kalshi

def km(ticker, sub, ya, na, strike=None, **kw):
    return {"ticker": ticker, "yes_sub_title": sub, "yes_ask_dollars": ya, "no_ask_dollars": na, "yes_ask_size_fp": "100.00", "yes_bid_size_fp": "50.00",
            "floor_strike": strike, "strike_type": "greater" if strike else "structured", "status": "active"} | kw


NBA = [{"event_ticker": "KXNBAGAME-26DEC29CHIATL", "title": "Chicago vs Atlanta", "markets": [
            km("KXNBAGAME-26DEC29CHIATL-ATL", "Atlanta", "0.6400", "0.3700"), km("KXNBAGAME-26DEC29CHIATL-CHI", "Chicago", "0.3700", "0.6400")]},
       {"event_ticker": "KXNBASPREAD-26DEC29CHIATL", "title": "Chicago vs Atlanta: Spread", "markets": [
            km("KXNBASPREAD-26DEC29CHIATL-ATL5", "Atlanta wins by over 4.5 points", "0.5000", "0.5100", 4.5),
            km("KXNBASPREAD-26DEC29CHIATL-CHI5", "Chicago wins by over 4.5 points", "0.2000", "0.8100", 4.5)]},
       {"event_ticker": "KXNBATOTAL-26DEC29CHIATL", "title": "Chicago vs Atlanta: Total Points", "markets": [
            km("KXNBATOTAL-26DEC29CHIATL-204", "Over 203.5 points", "0.9600", "0.0500", 203.5),
            km("KXNBATOTAL-26DEC29CHIATL-205", "Over 204 points", "0.9600", "0.0500", 204)]}]


def test_kalshi_assemble_vainqueur_handicap_total():
    e, = books.parse_kalshi(NBA, "basketball", "NBA")
    assert e.names == ("Chicago", "Atlanta") and e.codes == ("chi", "atl") and e.day == dt.date(2026, 12, 29) and e.start is None
    got = {(x.market, x.covers): x for x in e.quotes}
    assert set(got) == {(("win2",), ONE), (("win2",), TWO), (("spread", 4.5), ONE), (("spread", 4.5), TWO),
                        (("spread", -4.5), ONE), (("spread", -4.5), TWO), (("total", 203.5), O), (("total", 203.5), U)}
    atl = got[("spread", 4.5), TWO]                    # Atlanta gagne de plus de 4.5 = Chicago +4.5 perdu
    assert atl.odds == pytest.approx(1 / (0.5 + 0.07 * 0.25)) and atl.avail == 50.0
    assert got[("spread", 4.5), ONE].avail == pytest.approx(50 * 0.51)      # côté NON : profondeur des acheteurs du OUI


def test_kalshi_heure_dans_le_ticker_est_a_new_york():
    assert books._kalshi_when("26DEC291130LIOTTS") == (dt.date(2026, 12, 29), dt.datetime(2026, 12, 29, 16, 30, tzinfo=books.UTC), "LIOTTS")
    assert books._kalshi_when("BIDON") is None


def test_kalshi_foot_avec_nul_et_qualification_ignoree():
    t = "KXEPLGAME-26DEC29HULLEE"
    ms = [km(f"{t}-HUL", "Hull City", "0.2", "0.81"), km(f"{t}-LEE", "Leeds United", "0.53", "0.48"), km(f"{t}-TIE", "Tie", "0.27", "0.74")]
    e, = books.parse_kalshi([{"event_ticker": t, "title": "", "markets": ms}], "soccer", "EPL")
    assert {x.covers for x in e.quotes} == {ONE, TWO, X, frozenset("2X"), frozenset("1X"), frozenset("12")}
    assert books.parse_kalshi([{"event_ticker": t, "title": "", "markets": ms[:2]}], "soccer", "EPL") == []      # sans nul : qualification
    assert books.parse_kalshi([{"event_ticker": t, "title": "", "markets": ms}], "ice-hockey", "X") == []        # nul au hockey : 60 min


def test_kalshi_decouverte_ecarte_mi_temps_et_esoccer(tmp_path):
    class H:
        def get(self, url):
            names = ["KXNBAGAME", "KXNBASPREAD", "KXNBA1HTOTAL", "KXNBATEAMTOTAL", "KXESOCCERGAME", "KXCS2GAME", "KXNFLTOTAL", "KXAUTRE"]
            if "/series" in url:
                return {"series": [{"ticker": n, "tags": ["Esports" if "CS2" in n else "Football" if "NFL" in n else "Soccer" if "SOCCER" in n else "Basketball"]} for n in names]}
            return {"events": [{"series_ticker": n} for n in names], "cursor": ""}
    k = books.Kalshi(tmp_path, H())
    k.discover()
    assert k.leagues == {"NBA": {"sport": "basketball", "series": ["KXNBAGAME", "KXNBASPREAD"]}, "CS2": {"sport": "counter-strike", "series": ["KXCS2GAME"]}}
    assert books.Kalshi(tmp_path, H()).leagues == k.leagues       # gardé sur disque : redémarrage rapide


def test_kalshi_confirme_la_bonne_face():
    class H:
        def get(self, url):
            return {"market": km("T", "x", "0.40", "0.62")}
    k = books.Kalshi.__new__(books.Kalshi)
    k.http = H()
    n = k.confirm(q(("win2",), "2", 1.5, ticker="T", side="no"))
    assert n.odds == pytest.approx(poly_effective_odds(0.62, 0.07)) and n.covers == TWO


# --------------------------------------------------------------- SX Bet

def sxm(type_, one, two, line=None, sport=1, league="NCAA", **kw):
    return {"marketHash": "0x1", "teamOneName": "Florida State", "teamTwoName": "Syracuse", "outcomeOneName": one, "outcomeTwoName": two, "type": type_,
            "sportId": sport, "leagueLabel": league, "gameTime": int(START.timestamp()), "sportXeventId": "L1", "isQuarterLineMarket": False, "line": line} | kw


@pytest.mark.parametrize("m,want", [
    (sxm(226, "Florida State", "Syracuse"), ("basketball", ("win2",), ONE)),
    (sxm(52, "Florida State", "Syracuse"), None),                                  # temps réglementaire au basket
    (sxm(342, "Florida State -3.5", "Syracuse +3.5", -3.5), ("basketball", ("spread", -3.5), ONE)),
    (sxm(3, "Florida State -3.5", "Syracuse +3.5", -3.5), None),
    (sxm(28, "Over 160.5", "Under 160.5", 160.5), ("basketball", ("total", 160.5), O)),
    (sxm(28, "Over 160.0", "Under 160.0", 160), None),
    (sxm(1, "Tie", "Not tie", sport=5), ("soccer", ("win3",), X)),
    (sxm(1, "Syracuse", "Not Syracuse", sport=5), ("soccer", ("win3",), TWO)),
    (sxm(52, "Florida State", "Syracuse", sport=5), None),                          # remboursé si nul
    (sxm(2, "Over 2.75", "Under 2.75", 2.75, sport=5, isQuarterLineMarket=True), None),
    (sxm(52, "Florida State", "Syracuse", sport=9, league="LoL LEC"), ("league-of-legends", ("win2",), ONE)),
    (sxm(3, "Florida State +1.5", "Syracuse -1.5", 1.5, sport=9, league="LoL LEC"), None),
    (sxm(52, "BTC above", "BTC below", sport=14, league="Bitcoin"), None)])
def test_sx_marches_comparables(m, want):
    assert books.sx_market(m) == want


def test_sx_on_joue_contre_celui_qui_attend():
    m = sxm(226, "Florida State", "Syracuse")
    best = {"outcomeOne": {"percentageOdds": str(6 * 10 ** 19), "size": "3000000"}, "outcomeTwo": None}
    one, = books.SXBet._quotes(m, ("win2",), ONE, best)
    # quelqu'un attend sur l'équipe 1 à 60 % pour 3 $ : nous pouvons jouer l'équipe 2 à 40 %, pour 2 $ au plus
    assert one.covers == TWO and one.avail == pytest.approx(2.0) and one.odds == pytest.approx(1 + 1.5 * 0.99)


# --------------------------------------------------------------- Cloudbet

def cb(sport, markets, **kw):
    return {"id": 7, "status": "TRADING", "home": {"name": "Miami Heat"}, "away": {"name": "Los Angeles Lakers"},
            "startTime": START.isoformat().replace("+00:00", "Z"), "markets": markets} | kw


def sel(outcome, price, params="", **kw):
    return {"outcome": outcome, "params": params, "price": price, "status": "SELECTION_ENABLED", "side": "BACK"} | kw


def test_cloudbet_prolongations_et_handicap():
    e = books.parse_cloudbet(cb("basketball", {
        "basketball.handicap": {"submarkets": {"period=ot&period=ft": {"selections": [sel("home", 1.9, "handicap=-8.5"), sel("away", 1.95, "handicap=-8.5"), sel("home", 1.9, "handicap=-8")]}}},
        "basketball.moneyline": {"submarkets": {"period=ot&period=ft": {"selections": [sel("home", 1.26), sel("away", 4.0, status="SELECTION_DISABLED")]},
                                                "period=ft": {"selections": [sel("home", 9.0)]}, "period=1q": {"selections": [sel("home", 9.0)]}}}}), "basketball", "NBA")
    assert [(x.market, x.covers, x.odds) for x in e.quotes] == [(("spread", -8.5), ONE, 1.9), (("spread", -8.5), TWO, 1.95), (("win2",), ONE, 1.26)]
    assert books.parse_cloudbet(cb("basketball", {}, status="TRADING_LIVE"), "basketball") is None
    assert books.parse_cloudbet(cb("basketball", {}, home=None), "basketball") is None


def test_cloudbet_foot_90_minutes():
    e = books.parse_cloudbet(cb("soccer", {"soccer.match_odds": {"submarkets": {"period=ft": {"selections": [sel("home", 2.0), sel("draw", 3.4), sel("away", 4.0)]},
                                                                               "period=ot&period=ft": {"selections": [sel("home", 9.0)]}}},
                                          "soccer.total_goals": {"submarkets": {"period=ft": {"selections": [sel("over", 1.9, "total=2.5"), sel("over", 1.9, "total=2.75")]}}}}), "soccer")
    assert [(x.market, x.covers) for x in e.quotes] == [(("win3",), ONE), (("win3",), X), (("win3",), TWO), (("total", 2.5), O)]


# --------------------------------------------------------------- Pinnacle

def oa(home="Tampa Bay Buccaneers", away="Dallas Cowboys", age=0):
    seen = (NOW - dt.timedelta(seconds=age)).isoformat().replace("+00:00", "Z")
    return {"home_team": home, "away_team": away, "commence_time": START.isoformat().replace("+00:00", "Z"), "bookmakers": [
        {"key": "fanduel", "markets": [{"key": "h2h", "outcomes": [{"name": home, "price": 99}]}]},
        {"key": "pinnacle", "last_update": seen, "markets": [
            {"key": "h2h", "outcomes": [{"name": away, "price": 3.0}, {"name": home, "price": 1.45}]},
            {"key": "spreads", "outcomes": [{"name": away, "price": 1.9, "point": 6.5}, {"name": home, "price": 1.95, "point": -6.5}]}]}]}


def test_pinnacle_seul_et_handicap_de_l_equipe_1():
    e = books.parse_oddsapi(oa(), "american-football")
    assert [(x.market, x.covers, x.odds) for x in e.quotes] == [(("win2",), TWO, 3.0), (("win2",), ONE, 1.45), (("spread", -6.5), TWO, 1.9), (("spread", -6.5), ONE, 1.95)]


def test_pinnacle_respecte_le_budget_meme_apres_redemarrage(tmp_path):
    class H:
        def __init__(self):
            self.paid, self.resp_headers = [], {"x-requests-remaining": "400"}

        def get(self, url):
            if url.endswith("/sports/"):
                return [{"key": "americanfootball_nfl", "group": "American Football", "active": True, "has_outrights": False}]
            if url.endswith("/events"):
                return [oa()]
            self.paid.append(url)
            return [oa()]
    h = H()
    mk = lambda: books.Pinnacle("k", tmp_path, daily=6, every=0, http=h)
    p = mk()
    assert p.refresh(NOW, lambda e: False) == [] and h.paid == []           # aucun match commun : rien dépensé
    for _ in range(3):
        assert len(p.refresh(NOW, lambda e: True)) == 1
    p2 = mk()
    p2.refresh(NOW, lambda e: True)
    assert len(h.paid) == 2 and p2.spent_today() == 6 and "bookmakers=pinnacle" in h.paid[0]


# --------------------------------------------------------------- Polymarket : totaux et handicaps

def pm_market(kind, outcomes, line=None, question="", ids=("a", "b"), **kw):
    return {"sportsMarketType": kind, "outcomes": json.dumps(outcomes), "clobTokenIds": json.dumps(ids), "acceptingOrders": True, "line": line,
            "question": question, "feeSchedule": {"rate": 0.05, "exponent": 1}} | kw


def pm_event(slug="nba-chi-atl-2026-12-29", markets=(), names=("Bulls", "Hawks"), id="1", tag="basketball"):
    return {"id": id, "slug": slug, "title": f"{names[0]} vs. {names[1]}", "startTime": START.isoformat().replace("+00:00", "Z"), "tags": [{"slug": tag}],
            "seriesSlug": "nba", "markets": list(markets)}


ML = pm_market("moneyline", ["Bulls", "Hawks"], ids=("m1", "m2"))


def test_polymarket_totaux_et_handicaps():
    raw = [pm_event(markets=[ML, pm_market("spreads", ["Hawks", "Bulls"], -4.5, "Spread: Hawks (-4.5)", ("s1", "s2"))]),
           pm_event("nba-chi-atl-2026-12-29-more-markets", [pm_market("totals", ["Over", "Under"], 203.5, "O/U", ("t1", "t2")),
                                                           pm_market("totals", ["Over", "Under"], 204, "O/U", ("t3", "t4"))], id="2")]
    e, = multi.poly_events(raw, 3)
    assert e.codes == ("chi", "atl")
    assert {(x.market, x.covers): x.ref["token_id"] for x in e.quotes} == {
        (("win2",), ONE): "m1", (("win2",), TWO): "m2", (("spread", 4.5), TWO): "s1", (("spread", 4.5), ONE): "s2",
        (("total", 203.5), O): "t1", (("total", 203.5), U): "t2"}


def test_fetch_tops(monkeypatch):
    monkeypatch.setattr(pm, "_http", lambda url, body: [{"asset_id": "a", "asks": [{"price": "0.6", "size": "5"}, {"price": "0.55", "size": "7"}],
                                                         "bids": [{"price": "0.4", "size": "1"}, {"price": "0.5", "size": "1"}], "tick_size": "0.001", "min_order_size": "5"},
                                                        {"asset_id": "b", "asks": [], "bids": []}])
    t = pm.fetch_tops(["a", "b"])
    assert t["a"] == {"ask": 0.55, "ask_size": 7.0, "bid": 0.5, "tick": 0.001, "min_size": 5.0} and t["b"]["ask"] is None


# --------------------------------------------------------------- appariement

def test_homonyme_feminin_refuse():
    base = ev("polymarket", ("Brisbane Roar FC", "Perth Glory FC"), sport="soccer", codes=("bri", "per"))
    other = Event("kalshi", "soccer", ("Brisbane Roar", "Perth Glory"), None, books.et_day(START), ("bri", "per"), women=True)
    assert multi.link(other, base) is None                                  # vrai cas vu le 29/12 : mêmes codes, même jour
    other.women = False
    assert multi.link(other, base) == (1.0, False)


def test_heure_jour_et_sport():
    base = ev("polymarket", ("Bulls", "Hawks"), codes=("chi", "atl"))
    k = lambda **kw: Event(**({"source": "kalshi", "sport": "basketball", "names": ("Atlanta", "Chicago"), "day": books.et_day(START), "codes": ("atl", "chi")} | kw))
    assert multi.link(k(), base) == (1.0, True)                             # noms différents mais codes identiques, ordre inversé
    assert multi.link(k(day=books.et_day(START) + dt.timedelta(days=1)), base) is None
    assert multi.link(k(sport="ice-hockey"), base) is None
    assert multi.link(k(start=START + dt.timedelta(hours=3)), base) is None


def test_orientation_du_handicap():
    assert multi.orient(("spread", -4.5), ONE, True) == (("spread", 4.5), TWO)
    assert multi.orient(("total", 2.5), O, True) == (("total", 2.5), O)
    assert multi.orient(("win3",), frozenset("1X"), True) == (("win3",), frozenset("2X"))


def test_deux_candidats_refuses():
    base = ev("polymarket", ("Real Madrid", "Barcelona"))
    a, b = (ev("sxbet", ("Real Madrid", "Barcelona"), [q(("win2",), "1", 2.0)]) for _ in range(2))
    c, = multi.cluster([base], [a, b])
    assert set(c.parts) == {"polymarket"}


def test_favori_different_ecarte():
    w = lambda p: [q(("win2",), "1", 1 / p), q(("win2",), "2", 1 / (1 - p))]
    c = multi.Cluster(ev("polymarket", ("A", "B")))
    c.add(ev("polymarket", ("A", "B"), w(.6)), False)
    c.add(ev("kalshi", ("A", "B"), w(.58)), False)
    c.add(ev("sxbet", ("A", "B"), w(.35)), False)
    assert multi.drop_strangers(c) == ["sxbet"] and set(c.parts) == {"polymarket", "kalshi"}
    c.parts.pop("kalshi")
    c.add(ev("sxbet", ("A", "B"), w(.35)), False)
    multi.drop_strangers(c)
    assert len(c.parts) < 2                                                 # à deux : plus rien à comparer, le match est ignoré


# --------------------------------------------------------------- calculs

def leg(p, cov, odds, avail=1000.0, **top):
    x = q(("win2",), cov, odds, avail, top=top)
    return Leg(p, p, frozenset(cov), odds, avail, {"q": x})


def test_surebet_entre_sites_mais_pas_polymarket_stake():
    m = ("win2",)
    o = multi.find_arb(m, [leg("polymarket", "1", 2.1), leg("kalshi", "2", 2.1)])
    assert o.margin == pytest.approx(0.05)
    assert multi.find_arb(m, [leg("polymarket", "1", 2.1), leg("stake", "2", 2.1)]) is None      # déjà traité par le bot principal
    assert multi.find_arb(m, [leg("kalshi", "1", 2.1), leg("kalshi", "2", 2.1)]) is None


def test_prix_d_un_ordre_pose():
    f = multi.maker_price
    assert f({"bid": .40, "ask": .45, "tick": .01}) == .41 and f({"bid": .44, "ask": .45, "tick": .01}) == .44      # ne touche jamais le vendeur
    assert f({"bid": None, "ask": .45, "tick": .01}) is None and f({"bid": .4, "ask": None}) is None


def test_ordre_pose_sans_frais():
    legs = [leg("polymarket", "1", poly_effective_odds(.45, .05), bid=.40, ask=.45, tick=.01), leg("stake", "2", 1.80)]
    o, l, p = multi.find_maker(("win2",), legs)
    assert p == .41 and o.margin == pytest.approx(1 / (.41 + 1 / 1.8) - 1)


def test_value_bet_face_a_pinnacle_recent_seulement():
    c = multi.Cluster(ev("polymarket", ("A", "B")))
    pin = lambda age: ev("pinnacle", ("A", "B"), [q(("win2",), "1", 1.9, ts=time.time() - age), q(("win2",), "2", 1.9, ts=time.time() - age)])
    c.add(pin(0), False)
    legs = {("win2",): [leg("stake", "1", 2.10), leg("kalshi", "2", 2.02), leg("sxbet", "2", 2.9)]}
    (edge, _, l, p, kelly), = multi.find_values(c, legs, time.time(), .03)       # 2.02 : trop peu ; 2.90 : trop beau pour être vrai
    assert l.platform == "stake" and p == .5 and edge == pytest.approx(.05) and kelly == pytest.approx(.25 * .05 / 1.1)
    c.add(pin(3600), False)
    assert multi.find_values(c, legs, time.time(), .03) == []
    assert "pinnacle" not in {x.platform for v in multi.legs_by_market(c, time.time(), 1e9).values() for x in v}   # jamais une jambe


# --------------------------------------------------------------- tour complet

class Fake(books.Source):
    name = "kalshi"

    def __init__(self, odds, again=None):
        self.odds, self.again, self.confirms = odds, again, 0

    def refresh(self, now, wanted):
        if isinstance(self.odds, Exception):
            raise self.odds
        e = Event("kalshi", "basketball", ("Atlanta", "Chicago"), START, codes=("atl", "chi"),
                  quotes=[q(("win2",), "1", self.odds, 500), q(("win2",), "2", 1.9, 500)])
        assert wanted(e)
        return [e]

    def confirm(self, x):
        self.confirms += 1
        return q(x.market, x.covers, self.again or self.odds, 500)


def book(monkeypatch, ask=.45, bid=.40):
    state = {"ask": ask, "bid": bid}
    monkeypatch.setattr(pm, "fetch_tops", lambda ids: {t: {"ask": state["ask"] if t == "m1" else .60, "ask_size": 400, "bid": state["bid"] if t == "m1" else .55,
                                                           "tick": .01, "min_size": 5} for t in ids})
    return state


def rows(tmp_path, name):
    return [json.loads(x) for f in tmp_path.glob(f"{name}_*.jsonl") for x in f.read_text(encoding="utf-8").splitlines()]


def test_surebet_annonce_une_fois_puis_duree(tmp_path, monkeypatch):
    book(monkeypatch)
    sent, src = [], Fake(2.0)
    m = multi.Multi(tmp_path, [src], notify=sent.append)
    m.raw = [pm_event(markets=[ML])]
    m.cycle()
    m.cycle()
    a, = rows(tmp_path, "multi_arbs")
    want = 1 / (.45 + .05 * .45 * .55 + .5) - 1
    assert a["marge"] == pytest.approx(want, abs=1e-5) and len(sent) == 1 and "[papier]" in sent[0]
    assert {j["site"] for j in a["jambes"]} == {"polymarket", "kalshi"} and sum(j["mise"] for j in a["jambes"]) == pytest.approx(100, abs=.02)
    src.odds = 1.5
    m.cycle()
    assert len(rows(tmp_path, "multi_lifetimes")) == 1 and m.stats["arbs"] == 1
    assert multi.Multi(tmp_path, []).stats["arbs"] == 1                      # compteurs gardés au redémarrage


def test_surebet_disparu_a_la_relecture_non_annonce(tmp_path, monkeypatch):
    book(monkeypatch)
    src = Fake(2.0, again=1.7)
    m = multi.Multi(tmp_path, [src])
    m.raw = [pm_event(markets=[ML])]
    m.cycle()
    assert src.confirms and rows(tmp_path, "multi_arbs") == []


def test_ordre_pose_pris_au_prix_de_couverture_du_moment(tmp_path, monkeypatch):
    st, src = book(monkeypatch), Fake(1.80)
    m = multi.Multi(tmp_path, [src])
    m.raw = [pm_event(markets=[ML])]
    m.cycle()
    assert m.stats["posted"] == 1 and m.stats["filled"] == 0 and m.stats["maker_gain"] == 0        # posé n'est pas gagné
    st.update(ask=.41, bid=.35)
    src.odds = 1.60                                                         # la couverture a bougé avec le marché
    m.cycle()
    assert m.stats["filled"] == 1
    r = [x for x in rows(tmp_path, "multi_maker") if x["event"] == "pris"][0]
    assert r["marge_au_remplissage"] == pytest.approx(1 / (.41 + 1 / 1.6) - 1, abs=1e-5) and m.stats["maker_gain"] < 0


def test_ordre_pose_annule_si_couverture_trop_chere(tmp_path, monkeypatch):
    book(monkeypatch)
    src = Fake(1.80)
    m = multi.Multi(tmp_path, [src])
    m.raw = [pm_event(markets=[ML])]
    m.cycle()
    src.odds = 1.60
    m.cycle()
    assert m.orders == {} and m.stats["filled"] == 0


def test_panne_d_un_site_n_arrete_rien(tmp_path, monkeypatch):
    book(monkeypatch)
    lines = []
    monkeypatch.setattr(multi, "log", lines.append)
    m = multi.Multi(tmp_path, [Fake(books.HttpError(401, "exemple.test"))])
    m.raw = [pm_event(markets=[ML])]
    m.cycle()
    m.cycle()
    assert sum("illisible" in x for x in lines) == 1 and "clé" in lines[0]


# --------------------------------------------------------------- branchement

def args(**kw):
    return argparse.Namespace(**({"books": "kalshi,sxbet,cloudbet,pinnacle", "days": 3, "multi_margin": .005, "maker_margin": .01, "value_edge": .03, "per_match": 100.0} | kw))


def test_sites_sans_cle_laisses_de_cote(tmp_path, monkeypatch):
    import poly_account
    monkeypatch.setattr(scan, "DATA", tmp_path)
    for k in ("SX_API_KEY", "CLOUDBET_API_KEY", "ODDS_API_KEY", "ODDS_API_DAILY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(poly_account, "load_env", lambda: {})
    feed = argparse.Namespace(fetch=list)
    assert [s.name for s in scan.make_multi(args(), feed, None).sources] == ["kalshi"]
    monkeypatch.setattr(poly_account, "load_env", lambda: {"SX_API_KEY": "a", "ODDS_API_KEY": "b", "ODDS_API_DAILY": "9"})
    s = scan.make_multi(args(), feed, None).sources
    assert [x.name for x in s] == ["kalshi", "sxbet", "pinnacle"] and s[2].daily == 9
    assert scan.make_multi(args(books="aucun"), feed, None) is None
    with pytest.raises(ValueError):
        scan.make_multi(args(books="bidon"), feed, None)


def test_aucune_fonction_d_ordre():
    """Ces modules ne doivent jamais pouvoir parier : ni module d'ordres importé, ni requête d'écriture."""
    import pathlib
    for f in (books.__file__, multi.__file__):
        src = pathlib.Path(f).read_text(encoding="utf-8")
        assert not any(w in src for w in ("poly_orders", "poly_sdk", "live_sequence", 'method="POST"', "data="))
