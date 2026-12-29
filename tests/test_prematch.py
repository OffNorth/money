import sys
import pathlib
import datetime as dt
import json
import urllib.request

import pm_prematch as pm
import scan
from arb import Leg, best_cover, poly_effective_odds
from names import match_pair
from stake_feed import StakeFeed

UTC = dt.timezone.utc


def test_two_way_arb_cross_only():
    legs = [Leg("stake", "S A", frozenset({"A"}), 2.2), Leg("polymarket", "P B", frozenset({"B"}), 2.0),
            Leg("stake", "S B", frozenset({"B"}), 1.5)]
    opp = best_cover({"A", "B"}, legs, max_legs=2)
    assert opp and abs(opp.margin - (1 / (1 / 2.2 + 1 / 2.0) - 1)) < 1e-9
    assert {l.platform for l in opp.legs} == {"stake", "polymarket"}


def test_same_platform_cover_ignored():
    legs = [Leg("stake", "S A", frozenset({"A"}), 3.0), Leg("stake", "S B", frozenset({"B"}), 3.0)]
    assert best_cover({"A", "B"}, legs, max_legs=2) is None


def test_football_two_legs_uses_no_token():
    legs = [Leg("stake", "S A", frozenset({"A"}), 4.0), Leg("polymarket", "P A(No)", frozenset({"B", "Draw"}), 1.5),
            Leg("stake", "S D", frozenset({"Draw"}), 3.0)]
    opp = best_cover({"A", "B", "Draw"}, legs, max_legs=2)
    assert opp and len(opp.legs) == 2 and opp.margin > 0.0


def test_fee_lowers_odds():
    assert poly_effective_odds(0.5, 0.03, 1.0) < 2.0


def test_name_matching_and_category_guard():
    assert match_pair(["Real Madrid", "Barcelona"], "Real Madrid CF", "FC Barcelona")
    assert match_pair(["Real Madrid", "Barcelona"], "Barcelona", "Real Madrid")[0] == {"home": "Barcelona", "away": "Real Madrid"}
    assert match_pair(["Real Madrid", "Barcelona"], "Real Madrid Castilla", "FC Barcelona") is None   # équipe réserve
    assert match_pair(["Arsenal", "Chelsea"], "Arsenal W", "Chelsea W") is None                          # féminin vs masculin
    assert match_pair(["A. Mayo", "J. Smith"], "Mayo, Aidan", "Smith, John")


def _game(names, start, draw=False):
    return pm.PolyGame("1", "slug", f"{names[0]} vs. {names[1]}", "x", start, names, draw)


def test_match_games_time_guard_and_ambiguity():
    t0 = dt.datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [
        {"id": "ok", "sport": "t", "home": "Player One", "away": "Player Two", "start": t0.isoformat(), "odds": {"home": 2.0, "away": 2.0}},
        {"id": "far", "sport": "t", "home": "Player One", "away": "Player Two", "start": (t0 + dt.timedelta(days=1)).isoformat(),
         "odds": {"home": 2.0, "away": 2.0}}]})
    m = scan.match_games([_game(["Player One", "Player Two"], t0)], feed.fetch())
    assert len(m) == 1 and m[0][1].id == "ok"          # le match du lendemain est écarté


def test_draw_market_mismatch_skipped():
    t0 = dt.datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [{"id": "1", "sport": "s", "home": "Alpha", "away": "Beta", "start": t0.isoformat(),
                              "odds": {"home": 2.0, "away": 3.0, "draw": 3.3}}]})
    assert scan.match_games([_game(["Alpha", "Beta"], t0, draw=False)], feed.fetch()) == []


def test_receiver_http_roundtrip():
    feed = StakeFeed(port=18766)
    body = json.dumps({"matches": [{"id": "x", "sport": "tennis", "tournament": "T", "home": "A", "away": "B",
                                    "start": "2026-12-01T10:00:00Z", "odds": {"home": 1.8, "away": 2.1}}]}).encode()
    req = urllib.request.Request("http://127.0.0.1:18766/stake", data=body, headers={"Content-Type": "application/json", "X-Polystake": "1"})
    feed.hot_sports = {"tennis"}
    resp = urllib.request.urlopen(req, timeout=5)
    assert resp.status == 200 and json.loads(resp.read()) == {"sports": ["tennis"], "open": [], "prefill": {}}    # le navigateur apprend les sports à relire
    got = feed.fetch()
    feed.server.shutdown()
    assert len(got) == 1 and got[0].odds["home"] == 1.8 and got[0].start.year == 2026


def test_stale_data_dropped():
    feed = StakeFeed(serve=False, max_age=0.0)
    feed.ingest({"matches": [{"id": "x", "sport": "t", "home": "A", "away": "B", "odds": {"home": 1.8, "away": 2.1}}]})
    import time
    time.sleep(0.01)
    assert feed.fetch() == []


def test_alias_fixes_name_and_report_lists_near_miss():
    from names import set_aliases
    t0 = dt.datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    g = _game(["Manchester United", "Liverpool"], t0)
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [{"id": "1", "sport": "s", "tournament": "PL", "home": "Man Utd", "away": "Liverpool",
                              "start": t0.isoformat(), "odds": {"home": 2.0, "away": 2.0}}]})
    set_aliases({})
    assert scan.match_games([g], feed.fetch()) == []                       # sans alias : pas apparié
    rep = scan.matching_report([g], feed.fetch(), [])
    assert rep["stake_unmatched"] == 1 and rep["near_misses"] and rep["near_misses"][0]["stake"] == "Man Utd vs Liverpool"
    set_aliases({"Man Utd": "Manchester United"})
    m = scan.match_games([g], feed.fetch())
    set_aliases({})
    assert len(m) == 1 and scan.matching_report([g], feed.fetch(), m)["near_misses"] == []


def _scanner(tmp_path, monkeypatch, calls, **over):
    import argparse
    monkeypatch.setattr(scan, "DATA", tmp_path)
    t0 = dt.datetime.now(UTC) + dt.timedelta(hours=5)
    g = pm.PolyGame("g1", "alpha-beta", "Alpha vs. Beta", "x", t0, ["Alpha", "Beta"], False,
                    [pm.PolyToken("ta", "Alpha", frozenset({"Alpha"}), 0.0, 1.0),
                     pm.PolyToken("tb", "Beta", frozenset({"Beta"}), 0.0, 1.0)], stake_sport="tennis")
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [{"id": "s1", "sport": "tennis", "tournament": "T", "home": "Alpha", "away": "Beta",
                              "start": t0.isoformat(), "odds": {"home": 1.7, "away": 1.9}}]})
    args = argparse.Namespace(days=3, min_margin=0.001, bankroll=1000.0, per_match=100.0, min_bet=1.0, lock_hours=12.0,
                              reentry_step=0.001, take_margin=0.003, min_poly_leg=1.0)
    for k, v in over.items():
        setattr(args, k, v)
    sc = scan.Scanner(feed, args, "https://discord.com/api/webhooks/x/y", lambda url, text, ping=False: calls.append((text, ping)) or 204)
    sc.games = [g]
    sc.asks = {"ta": [(0.45, 1000.0)], "tb": [(0.50, 1000.0)]}
    return sc, feed


def test_alert_sent_only_once_and_has_margin_and_max_stake(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    now = dt.datetime.now(UTC)
    for _ in range(3):                                  # 3 ticks de suite : une seule alerte
        sc.process(feed.fetch(), now)
    assert len(calls) == 1
    text, ping = calls[0]
    assert ping is True                                  # @everyone
    assert "SUREBET +2." in text and "Mise conseillée : 100.00 $" in text and "maxi possible Polymarket : 976 $" in text
    assert "polymarket.com/event/alpha-beta" in text
    # nouveau scanner (redémarrage) : toujours pas de renvoi
    sc2, feed2 = _scanner(tmp_path, monkeypatch, calls)
    sc2.process(feed2.fetch(), now)
    assert len(calls) == 1


def test_lifetime_logged_when_arb_disappears(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    now = dt.datetime.now(UTC)
    sc.process(feed.fetch(), now)
    sc.asks = {"ta": [(0.60, 1000.0)], "tb": [(0.60, 1000.0)]}      # le surebet disparaît
    sc.process(feed.fetch(), now)
    life = [json.loads(l) for l in (tmp_path / "lifetimes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(life) == 1 and life[0]["max_margin"] > 0.02


def test_bankroll_rules(tmp_path):
    from bankroll import Bankroll
    now = dt.datetime.now(UTC)
    b = Bankroll(tmp_path / "b.json", 1000, 100, 1)
    assert b.plan_stake("m1", 5000) == (100.0, "")                       # plafond 100 $ par match
    b.open("k1", "m1", "slug1", "T1", now - dt.timedelta(hours=1), 60.0, 0.02, now)
    assert b.plan_stake("m1", 5000) == (40.0, "")                        # il reste 40 $ sur ce match
    b.open("k2", "m1", "slug1", "T1", now - dt.timedelta(hours=1), 40.0, 0.02, now)
    assert b.plan_stake("m1", 5000)[0] == 0 and "déjà engagés" in b.plan_stake("m1", 5000)[1]
    assert b.plan_stake("m2", 30.0) == (30.0, "")                        # limité par la profondeur Polymarket
    assert abs(b.free - 900) < 1e-9 and abs(b.total - 1000) < 1e-9


def test_bankroll_exhausted_and_release(tmp_path):
    from bankroll import Bankroll
    now = dt.datetime.now(UTC)
    b = Bankroll(tmp_path / "b.json", 250, 100, 1)
    for i in range(2):
        b.open(f"k{i}", f"m{i}", f"s{i}", f"T{i}", now - dt.timedelta(hours=1), 100.0, 0.01, now)
    assert b.plan_stake("m9", 500) == (50.0, "")                         # il ne reste que 50 $ libres
    b.open("k9", "m9", "s9", "T9", now + dt.timedelta(hours=2), 50.0, 0.01, now)
    stake, why = b.plan_stake("m10", 500)
    assert stake == 0 and "épuisée" in why
    # m0 fini (Polymarket), m1 pas fini, m9 pas commencé -> seul m0 est libéré, avec son gain
    done = b.release_finished(now, lambda slug: slug == "s0")
    assert [d["key"] for d in done] == ["k0"] and abs(b.free - 101.0) < 1e-9 and abs(b.s["realized"] - 1.0) < 1e-9
    assert b.plan_stake("m10", 500) == (100.0, "")
    # persistance
    b2 = Bankroll(tmp_path / "b.json", 250, 100, 1)
    assert abs(b2.free - b.free) < 1e-9 and len(b2.s["positions"]) == 2


def test_forced_release_after_lock_hours(tmp_path):
    from bankroll import Bankroll
    now = dt.datetime.now(UTC)
    b = Bankroll(tmp_path / "b.json", 1000, 100, 1)
    b.open("k", "m", "s", "T", now - dt.timedelta(hours=13), 100.0, 0.01, now)
    assert b.release_finished(now, lambda slug: None, 12.0)[0]["how"].startswith("libéré d'office")


def test_logger_batches_lines_to_webhook(capsys):
    from logger import Logger
    sent = []
    lg = Logger("https://discord.com/api/webhooks/x/y", send=lambda url, text: sent.append(text) or 204, flush_every=3600)
    lg.log("ligne 1")
    lg.log("ligne 2\nligne 3")
    lg.flush()
    assert len(sent) == 1 and sent[0].startswith("```") and "ligne 1" in sent[0] and "ligne 3" in sent[0]
    assert "ligne 1" in capsys.readouterr().out                  # toujours affiché dans PowerShell
    lg.log("x" * 5000)
    lg.flush()
    assert all(len(m) <= 1900 for m in sent)
    lg.stop.set()


def test_logger_without_webhook_only_prints(capsys):
    from logger import Logger
    lg = Logger(None)
    lg.log("bonjour")
    assert "bonjour" in capsys.readouterr().out and lg.q == []


def test_logger_drops_oldest_when_flooded():
    from logger import Logger
    sent = []
    lg = Logger("https://discord.com/api/webhooks/x/y", send=lambda u, t: sent.append(t) or 204, flush_every=3600, max_queue=5)
    for i in range(20):
        lg.log(f"l{i}")
    lg.flush()
    assert "omises" in sent[0] and "l19" in sent[0] and "l0\n" not in sent[0]
    lg.stop.set()


def _set_stake_away(feed, odds):
    s = list(feed.data.values())[0][1]
    feed.ingest({"matches": [{"id": s.id, "sport": s.sport, "tournament": s.tournament, "home": s.home, "away": s.away,
                              "start": s.start.isoformat(), "odds": {"home": 1.7, "away": odds}}]})


def test_reentry_on_same_match_when_margin_higher_and_liquidity_allows(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls, per_match=300.0)
    sc.asks = {"ta": [(0.45, 40.0)], "tb": [(0.50, 1000.0)]}          # liquidité Polymarket : ~40 $ au meilleur prix
    now = dt.datetime.now(UTC)
    sc.process(feed.fetch(), now)
    first = sc.bank.committed("g1")
    assert len(calls) == 1 and abs(first - 39.05) < 0.01 and "RE-ENTRÉE" not in calls[0][0]
    sc.process(feed.fetch(), now)                                      # même marge : silence, pas de nouvelle mise
    assert len(calls) == 1 and sc.bank.committed("g1") == first
    sc.asks = {"ta": [(0.45, 500.0)], "tb": [(0.50, 1000.0)]}          # plus de liquidité mais même marge : toujours rien
    sc.process(feed.fetch(), now)
    assert len(calls) == 1
    _set_stake_away(feed, 2.0)                                         # marge 2,43 % -> 5,6 % : re-entrée
    sc.process(feed.fetch(), now)
    assert len(calls) == 2 and calls[1][1] is True                     # @everyone
    assert calls[1][0].startswith("**RE-ENTRÉE") and f"Déjà engagé sur ce match : {first:,.2f} $" in calls[1][0]
    assert sc.bank.committed("g1") > first and sc.bank.committed("g1") <= 300.0
    held = sc.bank.best_margin("g1")
    _set_stake_away(feed, 1.95)                                        # marge plus basse que celle prise : rien
    sc.process(feed.fetch(), now)
    assert len(calls) == 2 and sc.bank.best_margin("g1") == held


def test_reentry_blocked_by_cap_or_thin_liquidity(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)                  # plafond 100 $ par match
    now = dt.datetime.now(UTC)
    sc.process(feed.fetch(), now)                                      # prend 100 $ (plafond atteint)
    _set_stake_away(feed, 2.0)
    sc.process(feed.fetch(), now)
    assert len(calls) == 1 and sc.bank.committed("g1") == 100.0        # marge plus haute mais plus de place : silence
    calls2 = []
    (tmp_path / "x").mkdir()
    sc2, feed2 = _scanner(tmp_path / "x", monkeypatch, calls2, per_match=300.0)
    sc2.asks = {"ta": [(0.45, 40.0)], "tb": [(0.50, 1000.0)]}
    sc2.process(feed2.fetch(), now)
    sc2.asks = {"ta": [(0.45, 0.5)], "tb": [(0.50, 0.5)]}               # carnet quasi vide -> < 1 $
    _set_stake_away(feed2, 2.0)
    sc2.process(feed2.fetch(), now)
    assert len(calls2) == 1                                            # pas de re-entrée : liquidité insuffisante


def test_reentry_does_not_double_count_polymarket_liquidity(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls, per_match=300.0)
    sc.asks = {"ta": [(0.45, 200.0)], "tb": [(0.50, 1000.0)]}          # 90 $ de liquidité Polymarket au meilleur prix
    now = dt.datetime.now(UTC)
    sc.process(feed.fetch(), now)
    first = sc.bank.committed("g1")
    assert 190 < first < 200                                           # toute la liquidité est prise
    _set_stake_away(feed, 2.0)                                         # marge plus haute, MAIS carnet pas rafraîchi
    sc.process(feed.fetch(), now)
    assert len(calls) == 1 and sc.bank.committed("g1") == first        # rien de plus à prendre : silence
    sc.spent.clear()                                                   # carnet rafraîchi (liquidité revenue)
    sc.process(feed.fetch(), now)
    assert len(calls) == 2 and sc.bank.committed("g1") > first


def test_low_margin_alert_once_without_ping_or_stake_then_promoted(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    _set_stake_away(feed, 1.825)                                       # marge ≈ +0,20 % : entre 0,1 % et 0,3 %
    now = dt.datetime.now(UTC)
    for _ in range(3):
        sc.process(feed.fetch(), now)
    assert len(calls) == 1 and calls[0][1] is False                    # une seule fois, SANS @everyone
    assert "Pas de mise : sous le seuil de prise (0.30 %)" in calls[0][0]
    assert sc.bank.locked == 0 and sc.bank.free == 1000.0              # aucune prise
    _set_stake_away(feed, 1.9)                                         # monte à +2,4 % : devient prenable
    sc.process(feed.fetch(), now)
    assert len(calls) == 2 and calls[1][1] is True and "Mise conseillée" in calls[1][0]
    assert sc.bank.committed("g1") == 100.0
    sc.process(feed.fetch(), now)
    assert len(calls) == 2                                             # puis silence
    sc2, feed2 = _scanner(tmp_path, monkeypatch, [])                   # redémarrage : pas de renvoi
    sc2.process(feed2.fetch(), now)


def test_below_min_margin_ignored(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    _set_stake_away(feed, 1.78)                                        # marge ≈ -0,2 % : pas un surebet
    sc.process(feed.fetch(), dt.datetime.now(UTC))
    assert calls == []


def test_hot_sports_and_freshness_line(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    sc.process(feed.fetch(), dt.datetime.now(UTC))
    assert feed.hot_sports == {"tennis"}                               # sport du match apparié -> relu à chaque tour
    import time
    sc.asks_ts = {"ta": time.time() - 3.0, "tb": time.time() - 4.0}
    feed.cycle_ms = 850.0
    line = sc.freshness(feed.fetch())
    assert "Polymarket 4." in line and "tour Stake 0.8 s" in line and "⚠" not in line
    sc.asks_ts = {"ta": time.time() - 15.0}
    assert "⚠ carnets Polymarket > 10 s" in sc.freshness(feed.fetch())
    list(feed.data.values())[0][1].ts = time.time() - 30.0              # cotes Stake trop vieilles
    assert "⚠ cotes Stake > 10 s" in sc.freshness(feed.fetch())


def test_stake_odds_older_than_max_age_are_ignored():
    import time
    feed = StakeFeed(serve=False, max_age=20.0)
    feed.ingest({"matches": [{"id": "x", "sport": "t", "home": "A", "away": "B", "odds": {"home": 1.8, "away": 2.1}}]})
    assert len(feed.fetch()) == 1
    feed.data["x"] = (time.time() - 25.0, feed.data["x"][1])
    assert feed.fetch() == []


def test_fetch_asks_depth_parallel_chunks(monkeypatch):
    seen = []

    def fake_http(url, body=None):
        seen.append(len(body))
        return [{"asset_id": b["token_id"], "asks": [{"price": "0.4", "size": "10"}, {"price": "0.3", "size": "5"}]} for b in body]

    monkeypatch.setattr(pm, "_http", fake_http)
    out = pm.fetch_asks_depth([f"t{i}" for i in range(250)])
    assert len(out) == 250 and sorted(seen) == [50, 100, 100]          # 3 requêtes de 100/100/50 tokens
    assert out["t0"][0] == (0.3, 5.0)                                  # trié du moins cher au plus cher


def test_bankroll_topup_keeps_gains_and_positions_and_is_idempotent(tmp_path):
    from bankroll import Bankroll
    now = dt.datetime.now(UTC)
    b = Bankroll(tmp_path / "b.json", 1000, 100, 1)
    b.open("k", "m", "s", "T", now - dt.timedelta(hours=1), 100.0, 0.02, now)
    b.open("k2", "m2", "s2", "T2", now - dt.timedelta(hours=1), 50.0, 0.02, now)
    b.release_finished(now, lambda slug: slug == "s")                  # k fini : +2 $ de gain
    free_before, realized = b.free, b.s["realized"]
    assert abs(realized - 2.0) < 1e-9 and len(b.s["positions"]) == 1
    b2 = Bankroll(tmp_path / "b.json", 5000, 100, 1)                   # on passe à 5000 : +4000 injectés
    assert b2.topped_up == 4000.0 and abs(b2.free - (free_before + 4000)) < 1e-9
    assert b2.s["realized"] == realized and len(b2.s["positions"]) == 1 and b2.s["start"] == 5000
    assert abs(b2.total - (1000 + 4000 + 2.0)) < 1e-9                  # 5000 investis + 2 $ de gains
    assert b2.plan_stake("neuf", 5000) == (100.0, "")                  # plafond par match inchangé : 100 $
    b3 = Bankroll(tmp_path / "b.json", 5000, 100, 1)                   # relance : rien de plus
    assert b3.topped_up == 0.0 and abs(b3.free - b2.free) < 1e-9 and len(b3.s["deposits"]) == 1
    b4 = Bankroll(tmp_path / "b.json", 3000, 100, 1)                   # valeur plus basse : jamais de retrait
    assert b4.topped_up == 0.0 and abs(b4.free - b2.free) < 1e-9


def _devils_games(t1):
    """Deux matchs entre les mêmes équipes (aller/retour) : CBJ à NJ puis NJ à CBJ 2 jours plus tard."""
    g1 = pm.PolyGame("g1", "cbj-nj", "Blue Jackets vs. Devils", "nhl", t1, ["Blue Jackets", "Devils"], False)
    g2 = pm.PolyGame("g2", "nj-cbj", "Devils vs. Blue Jackets", "nhl", t1 + dt.timedelta(days=2), ["Devils", "Blue Jackets"], False)
    return g1, g2


def _stake_ingest(feed, sid, start, home="New Jersey Devils", away="Columbus Blue Jackets"):
    feed.ingest({"matches": [{"id": sid, "sport": "ice-hockey", "tournament": "NHL", "home": home, "away": away,
                              "start": start.isoformat() if start else None, "odds": {"home": 1.5, "away": 2.6}}]})


def test_same_teams_two_games_never_cross_matched():
    t1 = dt.datetime(2026, 11, 24, 0, 0, tzinfo=UTC)
    g1, g2 = _devils_games(t1)
    feed = StakeFeed(serve=False)
    _stake_ingest(feed, "s1", t1)                                      # seul le match du 24 est côté Stake
    m = scan.match_games([g1, g2], feed.fetch())
    assert [(x[0].id, x[1].id) for x in m] == [("g1", "s1")]           # le match du 26 n'est PAS apparié (faux surebet Devils)
    _stake_ingest(feed, "s2", t1 + dt.timedelta(days=2))               # les deux matchs côté Stake : chacun avec le sien
    m = scan.match_games([g1, g2], feed.fetch())
    assert sorted((x[0].id, x[1].id) for x in m) == [("g1", "s1"), ("g2", "s2")]


def test_unknown_stake_start_with_two_candidate_games_is_refused():
    t1 = dt.datetime(2026, 11, 24, 0, 0, tzinfo=UTC)
    g1, g2 = _devils_games(t1)
    feed = StakeFeed(serve=False)
    _stake_ingest(feed, "s1", None)                                    # heure Stake inconnue -> ambigu entre g1 et g2
    assert scan.match_games([g1, g2], feed.fetch()) == []
    assert len(scan.match_games([g1], feed.fetch())) == 1              # un seul candidat possible : apparié


def test_one_stake_match_cannot_feed_two_polymarket_games():
    t1 = dt.datetime(2026, 11, 24, 0, 0, tzinfo=UTC)
    ga = pm.PolyGame("a", "a", "Alpha vs. Beta", "x", t1, ["Alpha", "Beta"], False)
    gb = pm.PolyGame("b", "b", "Alpha vs. Beta", "x", t1 + dt.timedelta(minutes=30), ["Alpha", "Beta"], False)
    feed = StakeFeed(serve=False)
    _stake_ingest(feed, "s1", t1, "Alpha", "Beta")
    assert scan.match_games([ga, gb], feed.fetch()) == []              # deux Polymarket pour un Stake : ambigu, rien


def test_alert_shows_stake_start_or_warning(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    sc.process(feed.fetch(), dt.datetime.now(UTC))
    assert "Stake : Alpha vs Beta, début" in calls[0][0]               # date du match Stake visible dans l'alerte


def test_slow_tab_warning_from_gap(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    sc.process(feed.fetch(), dt.datetime.now(UTC))
    feed.ingest({"gap_ms": 6600, "matches": []})
    assert "ralenti" not in sc.freshness(feed.fetch())                 # relecture toutes les 6,6 s : normal
    feed.ingest({"gap_ms": 60000, "matches": []})                      # Chrome a ralenti l'onglet : 1 relecture / minute
    assert "⚠ onglet Stake ralenti : relecture toutes les 60 s" in sc.freshness(feed.fetch())


def test_stake_start_formats_are_parsed():
    from stake_feed import _parse_iso
    exp = dt.datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
    assert _parse_iso("Sun, 13 Dec 2026 03:00:00 GMT") == exp           # format réel de Stake
    assert _parse_iso("2026-12-13T03:00:00Z") == exp and _parse_iso("2026-12-13T04:00:00+01:00") == exp
    assert _parse_iso("2026-12-13T03:00:00") == exp                     # sans fuseau : UTC
    assert _parse_iso(int(exp.timestamp())) == exp and _parse_iso(int(exp.timestamp() * 1000)) == exp
    assert _parse_iso(None) is None and _parse_iso("") is None and _parse_iso("n'importe quoi") is None


def test_real_stake_start_activates_time_guard_and_report_lists_time_misses():
    t1 = dt.datetime(2026, 11, 24, 0, 0, tzinfo=UTC)
    g1, g2 = _devils_games(t1)
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [{"id": "s1", "sport": "ice-hockey", "tournament": "NHL", "home": "New Jersey Devils",
                              "away": "Columbus Blue Jackets", "start": "Tue, 24 Nov 2026 00:00:00 GMT",
                              "odds": {"home": 1.5, "away": 2.6}}]})
    s = feed.fetch()
    assert s[0].start == t1
    m = scan.match_games([g1, g2], s)
    assert [(x[0].id, x[1].id) for x in m] == [("g1", "s1")]            # heure connue : g1 apparié, g2 (+48 h) refusé
    # Stake annonce le 24/11 mais Polymarket n'a que le match du 26/11 : refus pour écart d'heure, signalé dans le rapport
    assert scan.match_games([g2], s) == []
    rep = scan.matching_report([g2], s, [])
    assert rep["time_misses"] and rep["time_misses"][0]["gap_hours"] == 48.0 and rep["near_misses"] == []


def test_bankroll_poly_leg_minimum_reason(tmp_path):
    from bankroll import Bankroll
    b = Bankroll(tmp_path / "b.json", 5000, 100, 1)
    assert b.plan_stake("m", 5000, 2.0) == (100.0, "")                  # jambe >= 1 $ possible
    stake, why = b.plan_stake("m", 1.66, 2.17)                          # liquidité 1,66 $ < 2,17 $ nécessaires
    assert stake == 0 and why.startswith(Bankroll.POLY_MIN_REASON) and "2.17" in why
    stake, why = b.plan_stake("m", 5000, 909.0)                         # jambe de 0,11 $ pour 100 $ : il faudrait 909 $ > plafond
    assert stake == 0 and why.startswith(Bankroll.POLY_MIN_REASON)


def test_tiny_polymarket_leg_is_signalled_quietly_then_taken_when_liquidity_returns(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    sc.asks = {"ta": [(0.45, 1.7)], "tb": [(0.50, 1000.0)]}             # 1,7 parts : jambe Polymarket ~0,77 $ (< 1 $)
    now = dt.datetime.now(UTC)
    for _ in range(3):
        sc.process(feed.fetch(), now)
    assert len(calls) == 1 and calls[0][1] is False                    # une alerte, SANS @everyone
    assert "Pas de mise : jambe Polymarket < 1 $" in calls[0][0] and sc.bank.locked == 0
    sc.asks = {"ta": [(0.45, 200.0)], "tb": [(0.50, 1000.0)]}           # la liquidité revient : on le prend
    sc.process(feed.fetch(), now)
    assert len(calls) == 2 and calls[1][1] is True and "Mise conseillée" in calls[1][0]
    assert sc.bank.committed("g1") == 100.0
    sc.process(feed.fetch(), now)
    assert len(calls) == 2


def test_dust_polymarket_leg_never_taken(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    sc.asks = {"ta": [(0.001, 35000.0)], "tb": [(0.50, 1000.0)]}        # ask à 0,001 : fraction Polymarket ~0,1 %
    _set_stake_away(feed, 1.01)
    list(feed.data.values())[0][1].odds["home"] = 1.7
    feed.ingest({"matches": [{"id": "s1", "sport": "tennis", "tournament": "T", "home": "Alpha", "away": "Beta",
                              "start": list(feed.data.values())[0][1].start.isoformat(), "odds": {"home": 1.01, "away": 2.0}}]})
    sc.process(feed.fetch(), dt.datetime.now(UTC))
    assert sc.bank.locked == 0 and all(ping is False for _, ping in calls)


def test_per_match_cap_as_percentage_of_current_bankroll(tmp_path):
    from bankroll import Bankroll
    now = dt.datetime.now(UTC)
    b = Bankroll(tmp_path / "b.json", 100, 100, 1, per_match_pct=0.10)    # 100 $ de bankroll, 10 % par match
    assert b.per_match == 10.0 and b.plan_stake("m1", 5000) == (10.0, "")  # 10 $ max au total par pari
    b.open("k1", "m1", "s1", "T1", now - dt.timedelta(hours=1), 10.0, 0.02, now)
    assert b.plan_stake("m1", 5000)[0] == 0                                # plafond du match atteint
    assert b.plan_stake("m2", 5000) == (10.0, "")                          # autre match : 10 $
    assert b.per_match == 10.0                                             # l'argent bloqué compte toujours (libre + bloqué = 100 $)
    b.release_finished(now, lambda slug: True)                             # match fini : +0,20 $ de gain
    assert abs(b.total - 100.2) < 1e-9 and abs(b.per_match - 10.02) < 1e-9  # le plafond suit la bankroll actuelle
    big = Bankroll(tmp_path / "big.json", 5000, 100, 1, per_match_pct=0.10)
    assert big.per_match == 500.0                                          # 5000 $ -> 500 $ par match
    fixed = Bankroll(tmp_path / "fixed.json", 5000, 100, 1)
    assert fixed.per_match == 100.0                                        # sans l'option : plafond fixe inchangé


def test_stake_outcome_ids_are_kept_and_reach_the_stake_leg():
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [{"id": "fx1", "sport": "soccer", "tournament": "UCL", "home": "Alpha", "away": "Beta",
                              "start": "Wed, 25 Nov 2026 21:00:00 GMT", "odds": {"home": 1.9, "away": 2.1},
                              "outcome_ids": {"home": "oid-home", "away": "oid-away", "draw": "inutile"}}]})
    s = feed.fetch()[0]
    assert s.outcome_ids == {"home": "oid-home", "away": "oid-away"}       # l'issue « draw » absente des cotes est écartée
    g = _game(["Alpha", "Beta"], dt.datetime(2026, 11, 25, 21, 0, tzinfo=UTC))
    legs = scan.stake_legs(g, s, {"home": "Alpha", "away": "Beta"})
    assert {l.ref["side"]: l.ref["outcome_id"] for l in legs} == {"home": "oid-home", "away": "oid-away"}
    old = StakeFeed(serve=False)                                           # ancien script sans identifiants : pas d'erreur
    old.ingest({"matches": [{"id": "x", "sport": "t", "home": "A", "away": "B", "odds": {"home": 1.8, "away": 2.1}}]})
    assert old.fetch()[0].outcome_ids == {}



# ------------------------------------------------------------------ simulation de la séquence à +3 s
def _job(**kw):
    j = {"price": 0.45, "shares": 100.0, "fee_rate": 0.0, "fee_exp": 1.0, "odds_detected": 1.9, "margin_detected": 0.0243}
    j.update(kw)
    return j


def test_sim_ok_when_poly_fills_and_stake_odds_hold():
    r = scan.sim_outcome(_job(), [(0.45, 500.0)], [(0.43, 500.0)], 1.9, 1.0)
    assert r["result"] == "ok" and r["loss"] == 0.0
    assert abs(r["margin_real"] - 0.0243) < 0.0005 and abs(r["stake_amount"] - 100 / 1.9) < 0.01
    better = scan.sim_outcome(_job(), [(0.45, 500.0)], [], 2.0, 1.0)       # cote Stake plus haute : on garde, marge meilleure
    assert better["result"] == "ok" and better["margin_real"] > r["margin_real"]


def test_sim_poly_not_filled_costs_nothing():
    r = scan.sim_outcome(_job(), [(0.46, 500.0)], [(0.43, 500.0)], 1.9, 1.0)   # le prix a monté au-dessus de la limite
    assert r["result"] == "poly_non_rempli" and r["loss"] == 0.0
    r = scan.sim_outcome(_job(), [(0.45, 60.0), (0.47, 500.0)], [], 1.9, 1.0)  # pas assez de parts AU PRIX limite (tout ou rien)
    assert r["result"] == "poly_non_rempli" and r["filled_shares"] == 60.0


def test_sim_stake_drop_unwinds_polymarket_with_a_small_loss():
    r = scan.sim_outcome(_job(), [(0.45, 500.0)], [(0.43, 500.0)], 1.5, 1.0)   # Stake a baissé : on revend à 0,43
    assert r["result"] == "stake_baisse_revente" and abs(r["loss"] - 2.0) < 1e-6 and r["unsold_shares"] == 0
    r = scan.sim_outcome(_job(), [(0.45, 500.0)], [(0.43, 40.0)], 1.5, 1.0)    # seulement 40 parts achetables en face
    assert r["result"] == "stake_baisse_revente_partielle" and r["unsold_shares"] == 60.0 and abs(r["loss"] - 0.8) < 1e-6
    r = scan.sim_outcome(_job(), [(0.45, 500.0)], [], 1.5, 1.0)                # aucune offre d'achat : revente impossible
    assert r["unsold_shares"] == 100.0 and r["loss"] == 0.0


def test_sim_unknown_or_stale_stake_odds_is_treated_as_failure():
    assert scan.sim_outcome(_job(), [(0.45, 500.0)], [(0.43, 500.0)], None, None)["result"] == "stake_inconnu_revente"
    assert scan.sim_outcome(_job(), [(0.45, 500.0)], [(0.43, 500.0)], 1.9, 40.0)["result"] == "stake_inconnu_revente"


def test_sim_is_scheduled_after_a_take_and_recorded(tmp_path, monkeypatch):
    import time
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls, sim_delay=0.05)
    monkeypatch.setattr(pm, "fetch_book", lambda token: ([(0.45, 1000.0)], [(0.43, 1000.0)]))
    sc.process(feed.fetch(), dt.datetime.now(UTC))                          # surebet pris (2,43 %) -> simulation planifiée
    _set_stake_away(feed, 1.9)                                              # le navigateur relit la cote APRÈS l'ordre (fictif)
    for _ in range(40):
        if sc.sim_stats["_n"]:
            break
        time.sleep(0.05)
    assert sc.sim_stats["_n"] == 1 and sc.sim_stats["ok"] == 1
    lines = (tmp_path / "sim_sequence.jsonl").read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    assert rec["result"] == "ok" and rec["title"] == "Alpha vs. Beta" and rec["delay"] == 0.05
    assert "OK 1 (100 %)" in sc.sim_line()
    sc2, _ = _scanner(tmp_path, monkeypatch, [], sim_delay=0.05)             # redémarrage : les statistiques sont relues
    assert sc2.sim_stats["_n"] == 1


def test_no_simulation_without_sim_delay(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)                         # args sans sim_delay : désactivée
    monkeypatch.setattr(pm, "fetch_book", lambda token: (_ for _ in ()).throw(AssertionError("ne doit pas être appelé")))
    sc.process(feed.fetch(), dt.datetime.now(UTC))
    assert sc.sim_stats["_n"] == 0 and not (tmp_path / "sim_sequence.jsonl").exists()


def test_scanner_command_line_starts_and_shows_help():
    """Garde-fou : une aide argparse mal formée (ex. « % » non doublé) empêcherait le lancement du scanner."""
    import subprocess
    r = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve().parent.parent / "scan.py"), "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "--live-poly" in r.stdout and "--live-pct" in r.stdout and "--on-stake-drop" in r.stdout


def test_disappearance_cause_tells_which_site_moved(tmp_path, monkeypatch):
    sc, feed = _scanner(tmp_path, monkeypatch, [])
    row = {"legs": [{"platform": "polymarket", "odds": 2.0, "ref": {"token_id": "t1", "ask": 0.50}},
                    {"platform": "stake", "odds": 2.2, "ref": {"stake_id": "s1", "side": "home"}}]}

    def case(stake_now, book):
        sc._stake_now = lambda sid, side: (stake_now, 1.0)
        sc.asks = {"t1": book}
        return sc.disappearance_cause(row)["cause"]
    assert case(2.2, [(0.50, 100.0)]) == "autre"
    assert case(2.1, [(0.50, 100.0)]) == "stake"
    assert case(2.2, [(0.53, 100.0)]) == "polymarket"
    assert case(2.1, [(0.53, 100.0)]) == "les deux"
    assert case(None, [(0.50, 100.0)]) == "stake"          # cote Stake retirée / périmée
    assert case(2.2, []) == "polymarket"                    # carnet vide
