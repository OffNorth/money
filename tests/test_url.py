import datetime as dt
import json
import urllib.request

import live_sequence as ls
import real_bankroll as rb
import scan
from stake_feed import StakeFeed
from test_live import _job, _live
from test_prematch import _scanner

URL = "https://stake.bet/fr/sports/soccer/international-clubs/uefa-champions-league/46867532-lille-bayern-munich/markets/all"


def test_feed_keeps_the_match_url():
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [{"id": "a", "sport": "soccer", "home": "Lille OSC", "away": "Bayern Munich", "odds": {"home": 5.0, "away": 1.6},
                              "url": URL},
                             {"id": "b", "sport": "tennis", "home": "A", "away": "B", "odds": {"home": 1.8, "away": 2.1}}]})
    got = {m.id: m for m in feed.fetch()}
    assert got["a"].url == URL and got["b"].url == ""                      # ancien script sans adresse : vide, pas d'erreur


def test_open_queue_only_accepts_stake_addresses_and_empties_once():
    feed = StakeFeed(serve=False)
    feed.queue_open(URL)
    feed.queue_open(URL)                                                    # pas de doublon en attente
    feed.queue_open("https://evil.example/phishing")                        # refusé
    feed.queue_open("http://stake.bet/x")                                   # refusé (pas https)
    feed.queue_open(None)
    assert feed.pop_open() == [URL] and feed.pop_open() == []


def test_post_response_carries_the_pages_to_open_once():
    feed = StakeFeed(port=18767)
    feed.hot_sports = {"soccer"}
    feed.queue_open(URL)
    req = urllib.request.Request("http://127.0.0.1:18767/stake", data=json.dumps({"matches": []}).encode(),
                                 headers={"Content-Type": "application/json", "X-Polystake": "1"})
    first = json.loads(urllib.request.urlopen(req, timeout=5).read())
    second = json.loads(urllib.request.urlopen(req, timeout=5).read())
    feed.server.shutdown()
    assert first == {"sports": ["soccer"], "open": [URL], "prefill": {}} and second["open"] == []


def test_surebet_alert_and_arbs_row_contain_the_stake_link(tmp_path, monkeypatch):
    calls = []
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    list(feed.data.values())[0][1].url = URL
    sc.process(feed.fetch(), dt.datetime.now(dt.timezone.utc))
    assert f"Stake : {URL}" in calls[0][0]
    row = json.loads((tmp_path / f"arbs_{dt.datetime.now(dt.timezone.utc):%Y-%m-%d}.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["stake_url"] == URL


def test_live_sequence_opens_the_match_page_when_a_stake_bet_is_to_be_placed(monkeypatch, tmp_path):
    opened = []
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    seq.open_url = lambda url, prefill=None: opened.append(url)
    r = seq.run(_job(stake_url=URL))
    assert r["result"] == "handoff" and opened == [URL] and f"Ouvrir : {URL}" in sent[0][0]
    # cote baissée, mode couverture : on ouvre aussi la page (la couverture est à placer)
    opened.clear()
    seq2, trader2, sent2, f2 = _live(monkeypatch, tmp_path / "b", stake_odds=(1.6, 0.0)) if (tmp_path / "b").mkdir() is None else (None,) * 4
    seq2.open_url = lambda url, prefill=None: opened.append(url)
    r2 = seq2.run(_job(stake_url=URL))
    assert r2["result"] == "handoff_baisse" and opened == [URL] and f"Ouvrir : {URL}" in sent2[0][0]
    # mode « alerte seulement » ou cote inconnue : aucune page ouverte (rien à jouer)
    opened.clear()
    (tmp_path / "c").mkdir()
    seq3, trader3, sent3, f3 = _live(monkeypatch, tmp_path / "c", stake_odds=(None, None))
    seq3.open_url = lambda url, prefill=None: opened.append(url)
    assert seq3.run(_job(stake_url=URL))["result"] == "stake_baisse_alerte" and opened == []


def test_live_job_built_by_the_scanner_carries_the_url(tmp_path, monkeypatch):
    import threading
    calls, got, done = [], [], threading.Event()
    sc, feed = _scanner(tmp_path, monkeypatch, calls)
    list(feed.data.values())[0][1].url = URL

    class FakeLive:
        def run(self, job):
            got.append(job)
            done.set()

    sc.live_seq, sc.live_lock = FakeLive(), threading.Lock()
    sc.process(feed.fetch(), dt.datetime.now(dt.timezone.utc))
    assert done.wait(3) and got[0]["stake_url"] == URL


def test_prefill_instruction_travels_with_the_open_order_once():
    feed = StakeFeed(serve=False)
    pf = {"outcome": "Bayern Munich", "odds": 1.6, "amount_usd": 5.61}
    feed.queue_open(URL, pf)
    urls, prefill = feed.take_open()
    assert urls == [URL] and prefill == {URL: pf}
    assert feed.take_open() == ([], {})                                              # une seule fois
    feed.queue_open("https://evil.example/x", pf)
    assert feed.take_open() == ([], {})                                              # adresse refusée : instruction jetée aussi


def test_outcome_names_are_kept_from_the_browser():
    feed = StakeFeed(serve=False)
    feed.ingest({"matches": [{"id": "a", "sport": "soccer", "home": "Lille OSC", "away": "Bayern Munich",
                              "odds": {"home": 5.0, "draw": 4.0, "away": 1.6},
                              "outcome_names": {"home": "Lille OSC", "draw": "Match nul", "away": "Bayern Munich", "zzz": "inutile"}}]})
    assert feed.fetch()[0].outcome_names == {"home": "Lille OSC", "draw": "Match nul", "away": "Bayern Munich"}


def test_live_sequence_sends_the_prefill_instruction_with_the_open_order(monkeypatch, tmp_path):
    got = []
    seq, trader, sent, f = _live(monkeypatch, tmp_path)
    seq.open_url = lambda url, prefill=None: got.append((url, prefill))
    r = seq.run(_job(stake_url=URL, stake_outcome="Beta"))
    assert got == [(URL, {"outcome": "Beta", "odds": 1.9, "amount_usd": round(r["stake_usd"], 2)})]
