"""Un test par défaut corrigé avant l'argent réel (ordre incertain, plafond, cote relue trop tôt, frais, solde, récepteur, sport, papier, devise)."""
import datetime as dt
import http.client
import json
import pathlib
import shutil
import subprocess
import threading
import time
import types

import pytest

import live_sequence as ls
import pm_prematch as pm
import poly_orders as po
import poly_sdk as ps
import scan
from arb import poly_effective_odds
from bankroll import Bankroll
from stake_feed import StakeFeed
from test_live import _job, _live
from test_poly_sdk import Accepted, _trader as _sdk
from test_prematch import _scanner

UTC = dt.timezone.utc
ROOT = pathlib.Path(__file__).resolve().parent.parent


# ------------------------------------------------------------ 1. ordre au sort inconnu
def test_order_still_pending_is_uncertain_not_unfilled(monkeypatch, tmp_path):
    t = _sdk(monkeypatch, tmp_path, live=True, post=Accepted("o1", "delayed"), statuses=("live",))
    wait = t.wait_fill
    monkeypatch.setattr(t, "wait_fill", lambda oid, timeout=0.01: wait(oid, 0.01))
    r = t.buy_fok("tok", 0.45, 20)
    assert r["filled"] is False and r["uncertain"] is True
    t.client().statuses = ["matched"]                                         # finalement rempli
    r = t.recheck(r)
    assert r["filled"] and not r["uncertain"] and r["shares"] == 10.67


@pytest.mark.parametrize("error, uncertain", [
    (ConnectionError("coupure"), True),
    (type("Api", (Exception,), {"status": 503})(), True),
    (type("Api", (Exception,), {"status_code": None})(), True),
    (type("Api", (Exception,), {"status_code": 400})(), False),              # refus explicite
    (type("RateLimitError", (Exception,), {})(), False),
])
def test_exception_while_sending(monkeypatch, tmp_path, error, uncertain):
    t = _sdk(monkeypatch, tmp_path, live=True)

    def boom(signed):
        raise error
    t.client().post_order = boom
    r = t.buy_fok("tok", 0.45, 20)
    assert r["sent"] and not r["filled"] and r["uncertain"] is uncertain


def test_uncertain_order_alerts_and_halts_real_orders(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path)

    def boom(*a):
        raise ConnectionError("coupure")
    trader.client().post_order = boom
    assert seq.run(_job())["result"] == "inconnu"
    assert len(sent) == 1 and sent[0][1] is True and "RÉSULTAT INCONNU" in sent[0][0]
    trader.client().post_order = lambda *a: pytest.fail("aucun nouvel ordre avant redémarrage")
    assert seq.run(_job(match_id="autre"))["result"] == "refuse"


def test_order_filled_late_continues_the_sequence(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    first = {"sent": True, "filled": False, "uncertain": True, "order_id": "o1", "status": "LIVE", "shares": 10.67, "usd": 4.8}
    trader.buy_fok = lambda *a: first
    assert seq.run(_job())["result"] == "handoff" and seq.halted is None


def test_crash_in_the_real_sequence_is_reported(tmp_path, monkeypatch):
    sc, _ = _scanner(tmp_path, monkeypatch, [])
    told = []

    class Seq:
        notify = staticmethod(lambda text, ping: told.append((text, ping)))

        def run(self, job):
            raise RuntimeError("secret-dans-le-message")
    sc.live_seq, sc.live_lock = Seq(), threading.Lock()
    sc._run_live({"title": "A vs. B"})
    assert told[0][1] is True and "INTERROMPUE" in told[0][0] and "secret" not in told[0][0]
    assert not sc.live_lock.locked()


# ------------------------------------------------------------ 2. --live-pct est un maximum
def test_live_pct_is_a_hard_maximum_by_default(monkeypatch, tmp_path):
    seq, *_ = _live(monkeypatch, tmp_path)
    seq.pct = 0.06
    assert seq.pct_for(_job(start_ts=time.time() + 1800)) == 0.06
    seq.time_tiers = True
    assert seq.pct_for(_job(start_ts=time.time() + 1800)) == 0.30


# ------------------------------------------------------------ 3. cote Stake lue après l'ordre
def test_only_odds_read_after_the_order_count():
    clock = types.SimpleNamespace(t=100.0)
    # lecture à t=99 (avant l'ordre envoyé à t=100), puis nouvelle lecture à t=104 où la cote a baissé
    get = lambda: (1.9, clock.t - 99) if clock.t < 104 else (1.7, clock.t - 104)

    def sleep(s):
        clock.t += s
    assert ls.wait_fresh_odds(get, 100.0, now=lambda: clock.t, sleep=sleep)[0] == 1.7
    clock.t = 100.0
    assert ls.wait_fresh_odds(lambda: (1.9, clock.t - 99), 100.0, now=lambda: clock.t, sleep=sleep) == (None, None)


def test_age_counts_from_the_start_of_the_browser_read():
    feed = StakeFeed(serve=False)
    feed.ingest({"age_ms": 4000, "matches": [{"id": "x", "sport": "t", "home": "A", "away": "B", "odds": {"home": 1.8, "away": 2.1}}]})
    assert 3.9 < time.time() - feed.fetch()[0].ts < 4.5


# ------------------------------------------------------------ 4 et 5. résultat annoncé
def test_announced_result_includes_polymarket_fees(monkeypatch, tmp_path):
    seq, trader, sent, f = _live(monkeypatch, tmp_path, stake_odds=(2.1, 0.0))
    r = seq.run(_job(price=0.5, poly_odds=poly_effective_odds(0.5, 0.05), odds_detected=2.1, pf=0.518))
    res = {"shares": round(r["stake_usd"] * 2.1, 2)}
    n = res["shares"]
    assert r["guaranteed"] == pytest.approx(n - n * 0.5 - n * 0.0125 - r["stake_usd"], abs=0.03)
    assert "frais compris" in sent[0][0]


def test_announced_result_is_the_worst_case_when_the_stake_balance_is_too_low():
    job = _job(price=0.5, poly_odds=2.0)
    res = {"shares": 10.0, "usd": 5.0}
    assert ls.guaranteed_result(job, res, 5.0, 2.0) == pytest.approx(0.0)
    assert ls.guaranteed_result(job, res, 2.0, 2.0) == pytest.approx(-3.0)     # Stake gagne : 4 $ reçus pour 7 $ misés
    assert "COUVERTURE INCOMPLÈTE" in ls.result_line(-3.0, 5.0, 2.0)
    assert "INCOMPLÈTE" not in ls.result_line(0.1, 5.0, 5.0)


# ------------------------------------------------------------ 6. récepteur local
def _post(port, headers, method="POST"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, "/stake", body=json.dumps({"matches": []}), headers=headers)
    r = c.getresponse()
    r.read()
    return r


def test_receiver_refuses_web_pages():
    feed = StakeFeed(port=18768)
    try:
        assert _post(18768, {"Origin": "https://evil.example", "Content-Type": "text/plain"}).status == 403       # requête « simple »
        assert _post(18768, {"Origin": "https://evil.example", "X-Polystake": "1"}).status == 403
        assert _post(18768, {"Host": "evil.example:18768", "X-Polystake": "1"}).status == 403                     # DNS rebinding
        pre = _post(18768, {"Origin": "https://evil.example"}, "OPTIONS")                                         # pré-contrôle CORS
        assert pre.status == 403 and pre.getheader("Access-Control-Allow-Origin") is None
        assert feed.last_post == 0.0 and feed.refused == 4
        assert _post(18768, {"X-Polystake": "1"}).status == 200
        assert _post(18768, {"X-Polystake": "1", "Origin": "chrome-extension://abc"}).status == 200
    finally:
        feed.server.shutdown()


# ------------------------------------------------------------ 7. même sport des deux côtés
def _tags(*slugs):
    return {"tags": [{"slug": s} for s in slugs]}


def test_sport_from_polymarket_tags():
    assert pm.sport_of(_tags("sports", "games", "hockey", "nhl")) == "ice-hockey"
    assert pm.sport_of(_tags("cfb", "games")) == "american-football"
    assert pm.sport_of(_tags("counter-strike-2", "esports")) == "counter-strike"
    assert pm.sport_of(_tags("honor-of-kings", "esports")) == "esports"
    assert pm.sport_of(_tags("sports")) == "" and pm.sport_of(_tags("soccer", "nfl")) == ""


def test_same_teams_in_another_game_are_not_matched():
    t0 = dt.datetime.now(UTC) + dt.timedelta(hours=5)
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [{"id": "cs", "sport": "counter-strike", "home": "Team Spirit", "away": "Team Falcons", "start": t0.isoformat(),
                              "odds": {"home": 2.2, "away": 1.7}}]})
    g = pm.PolyGame("1", "s", "Team Spirit vs Team Falcons", "x", t0, ["Team Spirit", "Team Falcons"], False, stake_sport="dota-2")
    assert scan.match_games([g], feed.fetch()) == []
    g.stake_sport = "counter-strike"
    assert len(scan.match_games([g], feed.fetch())) == 1
    g.stake_sport = ""                                                        # inconnu : suivi sur le papier, jamais en argent réel
    m = scan.match_games([g], feed.fetch())
    assert len(m) == 1 and "sport non confirmé" in scan.live_guard(g, m[0][1], 0.02)


# ------------------------------------------------------------ 8. bankroll papier
@pytest.mark.parametrize("res, free, realized, still_open", [
    ({"result": "poly_non_rempli", "loss": 0.0}, 1000.0, 0.0, 0),
    ({"result": "stake_baisse_revente", "loss": 3.0, "unsold_shares": 0.0, "poly_avg_cost": 0.5}, 997.0, -3.0, 0),
    ({"result": "stake_inconnu_revente_partielle", "loss": 3.0, "unsold_shares": 4.0, "poly_avg_cost": 0.5}, 995.0, -5.0, 0),
    ({"result": "ok", "margin_real": 0.01}, 900.0, 0.0, 1),
])
def test_paper_bankroll_follows_the_simulated_result(tmp_path, res, free, realized, still_open):
    b = Bankroll(tmp_path / "b.json", 1000, 100, 1)
    now = dt.datetime.now(UTC)
    pid = b.open("k", "m", "s", "T", now, 100.0, 0.05, now)
    b.settle_sim(pid, res)
    assert (b.free, b.s["realized"], len(b.s["positions"])) == (free, realized, still_open)
    if still_open:
        assert b.s["positions"][0]["margin"] == 0.01
    b.settle_sim("inconnu", res)                                              # position déjà soldée : sans effet
    assert b.free == free


def test_book_missing_from_the_response_is_not_kept_as_fresh(tmp_path, monkeypatch):
    sc, feed = _scanner(tmp_path, monkeypatch, [])
    sc.rematch(feed.fetch(), dt.datetime.now(UTC))
    monkeypatch.setattr(pm, "fetch_asks_depth", lambda tokens: {"ta": [(0.4, 10.0)]})
    sc.refresh_books(dt.datetime.now(UTC))
    assert sc.asks == {"ta": [(0.4, 10.0)]} and "tb" not in sc.asks_ts


# ------------------------------------------------------------ 9. userscript
@pytest.mark.skipif(not shutil.which("node"), reason="node absent")
def test_userscript_currency_and_header():
    r = subprocess.run(["node", str(ROOT / "tests" / "userscript_check.js"), str(ROOT / "stake_prematch.user.js")],
                       capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
