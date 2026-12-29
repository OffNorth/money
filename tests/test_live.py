import threading
import time

import pytest

import live_sequence as ls
import real_bankroll as rb
from test_poly_orders import FakeClient, _trader
from test_prematch import _scanner


def _job(**kw):
    j = {"match_id": "g1", "title": "Alpha vs. Beta", "token_id": "tok", "price": 0.45, "poly_odds": 1 / 0.45, "pf": 0.461,
         "max_stake": 976.0, "stake_id": "s1", "side": "away", "stake_label": "Beta", "poly_label": "Alpha",
         "odds_detected": 1.9, "tournament": "T", "margin": 0.0243}
    j.update(kw)
    return j


def _live(monkeypatch, tmp_path, stake_odds=(1.9, 0.0), poly_balance=53.41, stake_balance=50.8, on_drop="hedge", **client_kw):
    f = tmp_path / "real_balances.json"
    if stake_balance is not None:
        rb.set_stake_balance(stake_balance, f)
    trader = _trader(monkeypatch, live=True, tmp_path=tmp_path, max_order_usd=100, **client_kw)
    sent = []
    seq = ls.LiveSequence(trader, lambda sid, side: stake_odds, lambda tok: ([(0.45, 500.0)], [(0.43, 500.0)]),
                          lambda text, ping=True: sent.append((text, ping)), log=lambda *a: None, stake_file=f,
                          sleep=lambda s: None, get_poly_balance=lambda: poly_balance, on_drop=on_drop)
    return seq, trader, sent, f


def test_filled_and_stake_holds_hands_off_to_the_user(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    r = seq.run(_job())
    assert r["result"] == "handoff"
    assert trader.client().posted[0][1] == "FOK" and len(trader.client().posted) == 1       # un seul ordre : l'achat Polymarket
    text, ping = sent[0]
    assert ping is True and "À JOUER SUR STAKE MAINTENANT" in text and "**Beta**" in text and "cote minimale **1.9**" in text
    assert abs(rb.stake_balance(f) - (50.8 - r["stake_usd"])) < 0.01                       # solde Stake actualisé


def test_total_bet_is_ten_percent_of_the_current_bankroll(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    plan, why = seq.plan(_job())
    assert why is None and plan["bankroll"] == 104.21 and plan["cap"] == 10.42 and plan["total"] == 10.42
    assert abs(plan["poly_usd"] + plan["stake_usd"] - 10.42) < 1e-9
    small, _ = seq.plan(_job(max_stake=8.0))                                                 # limité par la liquidité Polymarket
    assert small["total"] == 8.0
    none, why = seq.plan(_job(max_stake=4.0))                                                # 4 $ -> jambe Polymarket < 5 parts : refusé
    assert none is None and "moins de 5 parts" in why


def test_alert_mode_stake_odds_dropped_means_alert_only_and_no_automatic_sale(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path, stake_odds=(1.6, 0.0), on_drop="alert")
    r = seq.run(_job())
    assert r["result"] == "stake_baisse_alerte"
    assert [p[1] for p in trader.client().posted] == ["FOK"]                                # AUCUNE vente automatique
    text, ping = sent[0]
    assert ping is True and "COTE STAKE BAISSÉE" in text and "aucune revente automatique" in text and "revendre" in text
    assert rb.stake_balance(f) == 50.8                                                       # aucun pari Stake préparé


def test_unknown_or_stale_stake_odds_also_means_alert_only(monkeypatch, tmp_path):
    for odds in ((None, None), (1.9, 30.0)):
        seq, trader, sent, f = _live(monkeypatch, tmp_path, stake_odds=odds)
        assert seq.run(_job(match_id=f"m{odds[1]}"))["result"] == "stake_baisse_alerte"
        assert [p[1] for p in trader.client().posted] == ["FOK"]


def test_polymarket_not_filled_plays_nothing(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path, post_response={"success": True, "orderID": "o9", "status": "unmatched"})
    r = seq.run(_job())
    assert r["result"] == "poly_non_rempli" and sent == [] and rb.stake_balance(f) == 50.8


def test_refusals_post_nothing(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path, stake_balance=None)                   # solde Stake inconnu
    assert seq.run(_job())["result"] == "refuse" and trader.client().posted == []
    seq, trader, sent, f = _live(monkeypatch, tmp_path, poly_balance=0)                       # solde Polymarket illisible/nul
    assert seq.run(_job())["result"] == "refuse" and trader.client().posted == []
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    r = seq.run(_job(pf=0.001, poly_odds=952.0, price=0.001))                                # jambe « poussière » : < 5 parts / < 1 $
    assert r["result"] == "refuse" and trader.client().posted == []
    (tmp_path / "STOP").write_text("stop", encoding="utf-8")                                  # fichier STOP : plus aucun envoi
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    (tmp_path / "STOP").write_text("stop", encoding="utf-8")
    r = seq.run(_job())
    assert r["result"] == "refuse" and "STOP" in r["reason"] and trader.client().posted == []


def test_per_match_exposure_is_capped_at_ten_percent(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    assert seq.run(_job())["result"] == "handoff"
    again = seq.run(_job())                                                                    # même match : plafond déjà atteint
    assert again["result"] == "refuse" and len(trader.client().posted) == 1


def test_scanner_launches_the_live_sequence_after_a_take(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    got = []
    done = threading.Event()

    class FakeLive:
        def run(self, job):
            got.append(job)
            done.set()

    sc.live_seq, sc.live_lock = FakeLive(), threading.Lock()
    import datetime as dt
    sc.process(feed.fetch(), dt.datetime.now(dt.timezone.utc))
    assert done.wait(3)
    j = got[0]
    assert j["title"] == "Alpha vs. Beta" and j["side"] == "away" and j["stake_label"] == "Beta" and j["poly_label"] == "Alpha"
    assert j["odds_detected"] == 1.9 and j["token_id"] == "ta" and abs(j["pf"] - 0.461) < 0.01


def test_live_mode_is_refused_without_the_double_confirmation(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    import poly_account
    monkeypatch.setattr(poly_account, "load_env", lambda *a, **k: {"POLY_PRIVATE_KEY": "x"})   # pas de POLY_LIVE=YES
    with pytest.raises(SystemExit):
        sc.enable_live("https://discord.com/api/webhooks/x/y")


def test_hedge_mode_default_covers_anyway_when_stake_odds_dropped(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path, stake_odds=(1.6, 0.0))               # règle en test : on couvre quand même
    r = seq.run(_job())
    assert r["result"] == "handoff_baisse" and r["odds_now"] == 1.6
    assert [p[1] for p in trader.client().posted] == ["FOK"]                                  # toujours AUCUNE vente automatique
    text, ping = sent[0]
    assert ping is True and "COUVRE TA JAMBE" in text and "cote actuelle **1.6**" in text and "détectée 1.9" in text
    assert "perte de" in text and "revente possible" in text                                  # chiffres : résultat garanti ET alternative de revente
    shares = 10.67                                                                           # 4,80 $ à 0,45
    assert abs(r["stake_usd"] - shares / 1.6) < 0.05 and r["stake_usd"] > 4.0                 # mise de couverture plus grosse (cote plus basse)
    assert r["guaranteed"] < 0                                                                # cote de 1,6 au lieu de 1,9 : on limite la casse
    assert abs(rb.stake_balance(f) - (50.8 - r["stake_usd"])) < 0.01                          # solde Stake actualisé


def test_hedge_mode_is_capped_by_the_stake_balance(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path, stake_odds=(1.2, 0.0), stake_balance=5.0)   # cote très basse : mise > solde
    r = seq.run(_job())
    assert r["result"] == "handoff_baisse" and r["stake_usd"] <= 5.0 + 1e-9 and rb.stake_balance(f) >= 0.0


def test_hedge_mode_never_acts_on_unknown_stake_odds(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path, stake_odds=(None, None))             # sans cote, pas de mise de couverture calculable
    r = seq.run(_job())
    assert r["result"] == "stake_baisse_alerte" and "COTE STAKE INCONNUE" in sent[0][0] and rb.stake_balance(f) == 50.8


def test_live_mode_for_deposit_wallets_needs_the_official_sdk(tmp_path, monkeypatch):
    import sys
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    import poly_account
    monkeypatch.setattr(poly_account, "load_env", lambda *a, **k: {"POLY_LIVE": "YES", "POLY_SIGNATURE_TYPE": "3", "POLY_PRIVATE_KEY": "x"})
    monkeypatch.setitem(sys.modules, "polymarket", None)                     # SDK absent : refus propre
    with pytest.raises(SystemExit):
        sc.enable_live("https://discord.com/api/webhooks/x/y")
    assert getattr(sc, "live_seq", None) is None


def test_live_pct_for_the_first_orders_must_still_reach_polymarket_minimums(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    seq.pct = 0.03                                                                         # 3 % de 104,21 $ = 3,12 $ : jambe Polymarket ~1,44 $ = 3,2 parts
    none, why = seq.plan(_job())
    assert none is None and "moins de 5 parts" in why                                      # trop petit : minimum de Polymarket (5 parts)
    seq.pct = 0.06                                                                         # 6 % = 6,25 $ : jambe ~2,88 $ = 6,4 parts -> OK
    plan, why = seq.plan(_job())
    assert why is None and plan["cap"] == 6.25 and plan["shares"] >= 5


def test_real_money_messages_go_to_the_dedicated_webhook(tmp_path, monkeypatch):
    import notify
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    sent = []
    sc.notify_fn = lambda url, text, ping=False: sent.append((url, text, ping)) or 204
    sc.live_notifier("https://discord.com/api/webhooks/1/live")("À JOUER", True)
    assert sent == [("https://discord.com/api/webhooks/1/live", "À JOUER", True)]            # webhook dédié, avec @everyone
    sent.clear()
    sc.live_notifier(None)("rien", True)
    assert sent == []                                                                          # pas de webhook : aucun envoi, pas d'erreur
    f = tmp_path / "hook.txt"
    f.write_text("https://discord.com/api/webhooks/9/xyz\n", encoding="utf-8")
    assert notify.load_webhook(str(f), "DISCORD_LIVE_WEBHOOK_INEXISTANTE") == "https://discord.com/api/webhooks/9/xyz"
    f.write_text("pas un webhook", encoding="utf-8")
    assert notify.load_webhook(str(f), "DISCORD_LIVE_WEBHOOK_INEXISTANTE") is None


def _g(title):
    import datetime as dt
    import pm_prematch as pm
    return pm.PolyGame("g", "slug", title, "x", dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), ["A", "B"], False, stake_sport="soccer")


def _s(tournament):
    from stake_feed import StakeMatch
    return StakeMatch("s", "soccer", tournament, "A", "B", None, {"home": 2.0, "away": 2.0})


def test_live_guard_blocks_youth_reserve_and_amateur():
    import scan
    assert "jeunes" in scan.live_guard(_g("Club Brugge KV vs. Liverpool FC"), _s("UEFA Youth League"), 0.02)      # le cas Liverpool
    assert "jeunes" in scan.live_guard(_g("Real Madrid vs. Barcelona"), _s("Liga U19"), 0.02)
    assert "jeunes" in scan.live_guard(_g("Real Madrid Castilla vs. Foo Reserves"), _s("Primera"), 0.02)
    assert scan.live_guard(_g("Club Brugge KV vs. Liverpool FC"), _s("Ligue des Champions UEFA"), 0.02) is None


def test_live_guard_blocks_women_men_mismatch_only():
    import scan
    assert scan.live_guard(_g("South Carolina Gamecocks vs. Connecticut Huskies (W)"), _s("NCAA Femmes, Saison régulière"), 0.02) is None
    assert "féminin/masculin" in scan.live_guard(_g("Wichita State Shockers vs. Oklahoma State Cowboys (W)"), _s("NCAA, Saison régulière"), 0.02)
    assert "féminin/masculin" in scan.live_guard(_g("Duke Blue Devils vs. UNC Tar Heels"), _s("NCAA Femmes"), 0.02)
    assert scan.live_guard(_g("Duke Blue Devils vs. UNC Tar Heels"), _s("NCAA, Saison régulière"), 0.02) is None


def test_live_guard_margin_cap_and_scanner_skips_real_order(tmp_path, monkeypatch):
    import scan
    import threading
    assert "trop belle" in scan.live_guard(_g("A vs. B"), _s("NBA"), 0.33)                  # +33 % : probable faux appariement
    assert scan.live_guard(_g("A vs. B"), _s("NBA"), 0.14) is None
    calls, got = [], []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    list(feed.data.values())[0][1].tournament = "UEFA Youth League"

    class FakeLive:
        def run(self, job):
            got.append(job)

    sc.live_seq, sc.live_lock = FakeLive(), threading.Lock()
    import datetime as dt
    sc.process(feed.fetch(), dt.datetime.now(dt.timezone.utc))
    import time
    time.sleep(0.3)
    assert got == []                                                                       # tournoi « Youth » : aucun ordre réel envoyé


def test_two_log_channels_are_different_paper_vs_real():
    from logger import Logger
    a, b = [], []
    lg = Logger("https://discord.com/api/webhooks/1/all", live_url="https://discord.com/api/webhooks/2/live",
                send=lambda url, text: (b if url.endswith("/live") else a).append(text) or 204, flush_every=3600)
    lg.log("[15:00:00] poly 806 | stake 700 | appariés 40 | surebets en cours 0")            # commun
    lg.log("  fraîcheur max : Stake 3.0 s · Polymarket 1.0 s")                                 # commun
    lg.log("  bankroll 5,072.80 $ sur 5,000 investis (libre 3,893.08 · bloqué 1,179.72 sur 21 positions)")   # papier
    lg.log("[sim +3 s] Match : OK")                                                          # papier
    lg.log("  [réel] bankroll réelle 102.78 $ (Polymarket 53.38 + Stake 49.40) → mise max par pari 10.27 $ (10 %)")   # réel
    lg.log("[réel] Match : ordre FOK envoyé")                                                # réel
    lg.flush()
    A, B = a[0], b[0]
    assert "appariés 40" in A and "fraîcheur" in A and "investis" in A and "[sim" in A          # logs : commun + papier
    assert "[réel]" not in A and "bankroll réelle" not in A
    assert "appariés 40" in B and "fraîcheur" in B and "bankroll réelle 102.78" in B and "ordre FOK" in B   # réel : commun + réel
    assert "investis" not in B and "[sim" not in B
    only = []
    l2 = Logger("https://discord.com/api/webhooks/1/all", send=lambda u, t: only.append(t) or 204, flush_every=3600)
    l2.log("[réel] x"); l2.log("papier investis (libre"); l2.flush()
    assert "[réel] x" in only[0] and "investis" in only[0]                                   # sans salon réel : logs reçoit tout


def test_real_money_channel_never_gets_paper_bankroll_lines():
    from logger import Logger
    a, b = [], []
    lg = Logger("https://discord.com/api/webhooks/1/all", live_url="https://discord.com/api/webhooks/2/live",
                send=lambda url, text: (b if url.endswith("/live") else a).append(text) or 204, flush_every=3600)
    lg.log("  bankroll 5,072.80 $ sur 5,000 investis (libre 3,893.08 · bloqué 1,179.72 sur 21 positions)")
    lg.log("  séquence +3 s (papier) : 8 simulées")
    lg.log("[sim +3 s] Match : OK")
    lg.log("  -> mise 12.00 $ | bankroll 5,000 $ sur 5,000 investis (libre 1 · bloqué 2)")
    lg.log("  [réel] bankroll réelle 102.78 $ (Polymarket 53.38 + Stake 49.40) → mise max par pari 10.27 $ (10 %)")
    lg.log("[15:00:00] poly 806 | stake 700 | appariés 40 | surebets en cours 0")
    lg.flush()
    assert "investis" in a[0] and "[sim" in a[0]                                                  # « logs » garde tout
    assert "investis" not in b[0] and "[sim" not in b[0] and "séquence +3" not in b[0] and "-> mise" not in b[0]
    assert "bankroll réelle 102.78" in b[0] and "appariés 40" in b[0]


def test_summary_real_status_uses_real_balances(tmp_path, monkeypatch):
    import real_bankroll as rb
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    assert sc.real_status() is None                                      # pas de mode réel : pas de ligne réelle
    class FakeSeq:
        pct = 0.10
        def get_poly_balance(self): return 53.38
    f = tmp_path / "rb.json"
    monkeypatch.setattr(rb, "FILE", f)
    rb.set_stake_balance(49.40, f)
    sc.live_seq = FakeSeq()
    monkeypatch.setattr(rb, "stake_balance", lambda path=f: 49.40)
    s = sc.real_status()
    assert "102.78" in s and "10.27" in s


def test_default_5_dollar_manual_cap_does_not_block_a_10_percent_order(monkeypatch, tmp_path):
    """Régression : plan() refusait « ordre de 6.44 $ > plafond 5.00 $ » alors que la règle réelle autorise 10 % de la bankroll (10.27 $)."""
    f = tmp_path / "real_balances.json"
    rb.set_stake_balance(49.40, f)
    trader = _trader(monkeypatch, live=True, tmp_path=tmp_path, max_order_usd=5.0)           # plafond par défaut
    seq = ls.LiveSequence(trader, lambda sid, side: (2.8, 0.0), lambda tok: ([(0.62, 500.0)], [(0.60, 500.0)]),
                          lambda text, ping=True: None, log=lambda *a: None, stake_file=f, sleep=lambda s: None,
                          get_poly_balance=lambda: 53.38)
    plan, why = seq.plan(_job(price=0.62, poly_odds=1 / 0.62, pf=0.6389, max_stake=100.0, odds_detected=2.8))
    assert why is None and plan["poly_usd"] > 5.0 and plan["total"] <= 10.27 + 1e-9
    r = seq.run(_job(price=0.62, poly_odds=1 / 0.62, pf=0.6389, max_stake=100.0, odds_detected=2.8))
    assert r["result"] != "refuse"


def test_cap_depends_on_time_to_match_start(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path)                                       # bankroll 104.21 $
    seq.now, seq.time_tiers = (lambda: 1_000_000.0), True                                    # option --live-time-tiers
    at = lambda hours: _job(start_ts=1_000_000.0 + hours * 3600)
    assert seq.plan(at(5))[0]["cap"] == 10.42                                                  # >= 3 h : 10 %
    assert seq.plan(at(2.5))[0]["cap"] == 20.84                                                # < 3 h : 20 %
    assert seq.plan(at(0.5))[0]["cap"] == 31.26                                                # < 1 h : 30 %
    assert seq.plan(at(-0.2))[0]["cap"] == 10.42                                               # déjà commencé : 10 %
    assert seq.plan(_job())[0]["cap"] == 10.42                                                 # heure inconnue : 10 %
