import types
from decimal import Decimal

import live_sequence as ls
import poly_orders as po
import poly_sdk as ps
import real_bankroll as rb

KEY = "0x" + "12" * 32     # clé FICTIVE


class Accepted:
    ok = True

    def __init__(self, order_id="o1", status="matched"):
        self.order_id, self.status = order_id, status


class Rejected:
    ok = False

    def __init__(self, message="not enough balance"):
        self.message, self.code = message, 400


class FakeSDK:
    def __init__(self, post=None, statuses=("matched",), matched="10.67"):
        self.created, self.posted = [], []
        self.post = post or Accepted()
        self.statuses, self.matched = list(statuses), matched

    def create_market_order(self, **kw):
        self.created.append(kw)
        return types.SimpleNamespace(kind="signed", **kw)

    def post_order(self, signed):
        self.posted.append(signed)
        return self.post

    def get_order(self, order_id):
        st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return types.SimpleNamespace(status=st, size_matched=Decimal(self.matched))


def _trader(monkeypatch, tmp_path, live=False, max_usd=50.0, **kw):
    monkeypatch.setattr(po, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    return ps.SDKTrader(env={"POLY_PRIVATE_KEY": KEY, "POLY_FUNDER": "0x1234"}, live=live, max_order_usd=max_usd, client=FakeSDK(**kw))


def test_dry_run_builds_a_signed_fok_buy_and_never_posts(monkeypatch, tmp_path):
    t = _trader(monkeypatch, tmp_path)
    r = t.buy_fok("tok", 0.45, 20)
    assert r["ok"] and r["dry_run"] and r["sent"] is False and r["signed"] is True and r["usd"] == 9.0
    c = t.client()
    assert c.posted == []
    assert c.created == [{"token_id": "tok", "side": "BUY", "amount": "9.0", "max_price": "0.45", "order_type": "FOK"}]


def test_refusals_never_reach_the_sdk(monkeypatch, tmp_path):
    t = _trader(monkeypatch, tmp_path)
    r = t.buy_fok("tok", 0.1, 5)                                            # 0,50 $ < 1 $
    assert r["ok"] is False and r["sent"] is False and "1 $" in r["reason"] and t.client().created == []


def test_live_filled_order_reports_the_real_matched_shares(monkeypatch, tmp_path):
    t = _trader(monkeypatch, tmp_path, live=True, matched="22.5")           # prix meilleur que prévu : plus de parts que demandé
    r = t.buy_fok("tok", 0.45, 20)
    assert r["sent"] and r["filled"] and r["ok"] and r["order_id"] == "o1" and r["shares"] == 22.5
    assert len(t.client().posted) == 1


def test_live_delayed_then_matched_or_canceled(monkeypatch, tmp_path):
    t = _trader(monkeypatch, tmp_path, live=True, post=Accepted("o2", "delayed"), statuses=("live", "matched"))
    r = t.buy_fok("tok", 0.45, 20)
    assert r["filled"] and r["status"] == "MATCHED"
    t2 = _trader(monkeypatch, tmp_path, live=True, post=Accepted("o3", "delayed"), statuses=("canceled",))
    r2 = t2.buy_fok("tok", 0.45, 20)
    assert r2["filled"] is False and r2["ok"] is False and r2["status"] == "CANCELED"   # « tout ou rien » : rien acheté


def test_live_rejected_order_is_reported(monkeypatch, tmp_path):
    t = _trader(monkeypatch, tmp_path, live=True, post=Rejected("not enough balance"))
    r = t.buy_fok("tok", 0.45, 20)
    assert r["sent"] and r["ok"] is False and r["filled"] is False and "not enough balance" in r["error"]


def test_sell_uses_fak_with_a_price_floor(monkeypatch, tmp_path):
    t = _trader(monkeypatch, tmp_path, live=True)
    r = t.sell_fak("tok", 0.43, 20)
    assert r["sent"] and t.client().created == [{"token_id": "tok", "side": "SELL", "shares": "20", "min_price": "0.43", "order_type": "FAK"}]


def test_guards_cap_and_stop_file_still_apply(monkeypatch, tmp_path):
    t = _trader(monkeypatch, tmp_path, live=True, max_usd=5.0)
    r = t.buy_fok("tok", 0.45, 20)                                           # 9 $ > plafond 5 $
    assert not r["sent"] and "plafond" in r["reason"] and t.client().posted == []
    (tmp_path / "STOP").write_text("stop", encoding="utf-8")
    t2 = _trader(monkeypatch, tmp_path, live=True, max_usd=50.0)
    (tmp_path / "STOP").write_text("stop", encoding="utf-8")
    r2 = t2.buy_fok("tok", 0.45, 20)
    assert not r2["sent"] and "STOP" in r2["reason"]


def test_live_sequence_sizes_the_stake_hedge_on_the_shares_really_obtained(monkeypatch, tmp_path):
    f = tmp_path / "real_balances.json"
    rb.set_stake_balance(50.8, f)
    trader = _trader(monkeypatch, tmp_path, live=True, matched="12.0")      # 12 parts obtenues au lieu de ~10,67 demandées
    sent = []
    seq = ls.LiveSequence(trader, lambda sid, side: (1.9, 0.0), lambda tok: ([], [(0.43, 500.0)]),
                          lambda text, ping=True: sent.append((text, ping)), log=lambda *a: None, stake_file=f,
                          sleep=lambda s: None, get_poly_balance=lambda: 53.41)
    job = {"match_id": "g1", "title": "Alpha vs. Beta", "token_id": "tok", "price": 0.45, "poly_odds": 1 / 0.45, "pf": 0.461,
           "max_stake": 976.0, "stake_id": "s1", "side": "away", "stake_label": "Beta", "poly_label": "Alpha",
           "odds_detected": 1.9, "tournament": "T", "margin": 0.0243}
    r = seq.run(job)
    assert r["result"] == "handoff" and abs(r["stake_usd"] - 12.0 / 1.9) < 0.01      # la couverture suit les parts réellement obtenues
    assert "À JOUER SUR STAKE MAINTENANT" in sent[0][0]


# ------------------------------------------------------------------ CLI
def _cli(monkeypatch, tmp_path, argv, answer="OUI", live_client=None, **kw):
    import sys
    monkeypatch.setitem(sys.modules, "polymarket", types.ModuleType("polymarket"))
    monkeypatch.setattr(po, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    client = live_client or FakeSDK()
    made = []

    def factory(live=False, max_order_usd=5.0):
        t = ps.SDKTrader(env={"POLY_PRIVATE_KEY": KEY, "POLY_FUNDER": "0x1234"}, live=live, max_order_usd=max_order_usd, client=client)
        made.append(t)
        return t

    lines, asked = [], []
    cands = lambda: [{"title": "Alpha vs. Beta", "label": "Alpha", "token_id": "tok1", "ask": 0.20, "ask_size": 900.0, "bid": 0.18},
                     {"title": "Gamma vs. Delta", "label": "Gamma", "token_id": "tok2", "ask": 0.60, "ask_size": 50.0, "bid": 0.57}]
    rc = ps.main(["poly_sdk.py"] + argv, factory=factory, ask=lambda q: asked.append(q) or answer,
                 out=lambda *a: lines.append(" ".join(str(i) for i in a)), candidates=cands)
    return rc, lines, client, asked


def test_cli_quote_lists_numbered_tokens(monkeypatch, tmp_path):
    rc, lines, client, asked = _cli(monkeypatch, tmp_path, ["quote"])
    assert rc == 0 and lines[0].startswith("1. Alpha vs. Beta") and "achat possible à 0.2" in lines[0] and lines[1].startswith("2. Gamma")


def test_cli_buy_without_live_only_signs(monkeypatch, tmp_path):
    rc, lines, client, asked = _cli(monkeypatch, tmp_path, ["buy", "1"])
    assert rc == 0 and client.posted == [] and asked == [] and "À blanc BUY" in lines[0] and "dry_run" in lines[1]
    assert client.created[0]["max_price"] == "0.2" and client.created[0]["order_type"] == "FOK"
    assert client.created[0]["amount"] == "1.05"                                        # 5,25 parts à 0,20 $ = 1,05 $ (minimum de l'interface : 1 $)


def test_cli_buy_live_needs_the_typed_confirmation(monkeypatch, tmp_path):
    rc, lines, client, asked = _cli(monkeypatch, tmp_path, ["buy", "1", "--live"], answer="non")
    assert rc == 0 and client.posted == [] and "Annulé." in lines[-1] and asked == ["Tape OUI pour envoyer : "]
    rc, lines, client, asked = _cli(monkeypatch, tmp_path, ["buy", "1", "--live"], answer="OUI")
    assert rc == 0 and len(client.posted) == 1 and "ORDRE RÉEL BUY" in lines[0]


def test_cli_sell_live_uses_the_best_bid_as_floor(monkeypatch, tmp_path):
    rc, lines, client, asked = _cli(monkeypatch, tmp_path, ["sell", "2", "--live"])
    assert rc == 0 and client.created[0]["side"] == "SELL" and client.created[0]["min_price"] == "0.57" and client.created[0]["order_type"] == "FAK"


def test_cli_live_cap_blocks_expensive_orders(monkeypatch, tmp_path):
    rc, lines, client, asked = _cli(monkeypatch, tmp_path, ["buy", "2", "--live"])    # 5 parts min à 0,60 $ = 3 $ : sous le plafond de 5 $ -> envoyé
    assert len(client.posted) == 1
