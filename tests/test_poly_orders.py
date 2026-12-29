import sys
import types

import poly_orders as po
import real_bankroll as rb

FAKE_KEY = "0x" + "cd" * 32          # clé FICTIVE


def _fake_modules(monkeypatch):
    ct = types.ModuleType("py_clob_client.clob_types")

    class OrderArgs:
        def __init__(self, price, size, side, token_id):
            self.price, self.size, self.side, self.token_id = price, size, side, token_id

    class OrderType:
        FOK, FAK, GTC = "FOK", "FAK", "GTC"

    ct.OrderArgs, ct.OrderType = OrderArgs, OrderType
    oc = types.ModuleType("py_clob_client.order_builder.constants")
    oc.BUY, oc.SELL = "BUY", "SELL"
    monkeypatch.setitem(sys.modules, "py_clob_client", types.ModuleType("py_clob_client"))
    monkeypatch.setitem(sys.modules, "py_clob_client.clob_types", ct)
    monkeypatch.setitem(sys.modules, "py_clob_client.order_builder", types.ModuleType("py_clob_client.order_builder"))
    monkeypatch.setitem(sys.modules, "py_clob_client.order_builder.constants", oc)


class FakeClient:
    def __init__(self, post_response=None, order_statuses=("MATCHED",)):
        self.posted, self.created = [], []
        self.post_response = post_response or {"success": True, "orderID": "o1", "status": "matched"}
        self.statuses = list(order_statuses)

    def create_order(self, args):
        self.created.append(args)
        return {"signed": True, "args": args}

    def post_order(self, signed, order_type):
        self.posted.append((signed, order_type))
        return self.post_response

    def get_order(self, order_id):
        return {"status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]}


def _trader(monkeypatch, live=False, tmp_path=None, max_order_usd=5.0, **kw):
    _fake_modules(monkeypatch)
    if tmp_path is not None:
        monkeypatch.setattr(po, "STOP_FILE", tmp_path / "STOP")
    return po.PolyTrader(env={"POLY_PRIVATE_KEY": FAKE_KEY, "POLY_FUNDER": "0x1234"}, live=live, max_order_usd=max_order_usd, client=FakeClient(**kw))


def test_check_order_rules(monkeypatch):
    t = _trader(monkeypatch)
    assert t.check_order(0.5, 10)[0] is True
    assert "moins de 5 parts" in t.check_order(0.5, 4.9)[1]
    assert "jambe Polymarket < 1 $" in t.check_order(0.1, 5)[1]            # 5 parts à 0,10 $ = 0,50 $
    assert not t.check_order(1.2, 10)[0] and not t.check_order(0, 10)[0]


def test_dry_run_signs_but_never_posts(monkeypatch):
    t = _trader(monkeypatch, live=False)
    r = t.buy_fok("tok", 0.45, 20)
    assert r["ok"] and r["dry_run"] and r["sent"] is False and r["signed"] is True and r["usd"] == 9.0
    assert t.client().posted == [] and len(t.client().created) == 1
    assert t.client().created[0].side == "BUY" and t.client().created[0].size == 20.0


def test_refused_orders_are_not_even_signed(monkeypatch):
    t = _trader(monkeypatch)
    r = t.buy_fok("tok", 0.1, 5)
    assert r == {"ok": False, "sent": False, "reason": "jambe Polymarket < 1 $ (0.50 $)"} and t.client().created == []


def test_live_buy_posts_fok_and_reports_filled(monkeypatch, tmp_path):
    t = _trader(monkeypatch, live=True, tmp_path=tmp_path, max_order_usd=10)
    r = t.buy_fok("tok", 0.45, 20)
    assert r["sent"] and r["ok"] and r["filled"] and r["status"] == "MATCHED" and r["order_id"] == "o1"
    assert t.client().posted[0][1] == "FOK"


def test_live_delayed_order_waits_for_the_final_status(monkeypatch, tmp_path):
    monkeypatch.setattr(po.time, "sleep", lambda s: None)
    t = _trader(monkeypatch, live=True, tmp_path=tmp_path, max_order_usd=10,
                post_response={"success": True, "orderID": "o2", "status": "delayed"}, order_statuses=("LIVE", "LIVE", "MATCHED"))
    r = t.buy_fok("tok", 0.45, 20)
    assert r["filled"] and r["status"] == "MATCHED"
    t2 = _trader(monkeypatch, live=True, tmp_path=tmp_path, max_order_usd=10,
                 post_response={"success": True, "orderID": "o3", "status": "delayed"}, order_statuses=("CANCELED",))
    r2 = t2.buy_fok("tok", 0.45, 20)
    assert r2["filled"] is False and r2["ok"] is False and r2["status"] == "CANCELED"   # « tout ou rien » non rempli : rien acheté


def test_live_guards_cap_and_stop_file(monkeypatch, tmp_path):
    t = _trader(monkeypatch, live=True, tmp_path=tmp_path, max_order_usd=5)
    r = t.buy_fok("tok", 0.45, 20)                                         # 9 $ > plafond 5 $
    assert not r["sent"] and "plafond" in r["reason"] and t.client().posted == []
    (tmp_path / "STOP").write_text("stop", encoding="utf-8")
    t2 = _trader(monkeypatch, live=True, tmp_path=tmp_path, max_order_usd=50)
    (tmp_path / "STOP").write_text("stop", encoding="utf-8")
    r2 = t2.buy_fok("tok", 0.45, 20)
    assert not r2["sent"] and "STOP" in r2["reason"] and t2.client().posted == []


def test_sell_uses_fak(monkeypatch, tmp_path):
    t = _trader(monkeypatch, live=True, tmp_path=tmp_path, max_order_usd=50)
    r = t.sell_fak("tok", 0.43, 20)
    assert r["sent"] and t.client().posted[0][1] == "FAK" and t.client().created[0].side == "SELL"


# ------------------------------------------------------------------ bankroll réelle
def test_real_bankroll_cap_is_ten_percent_of_current_total():
    assert rb.total(53.41, 50.8) == 104.21
    assert rb.max_bet(104.21) == 10.42                                     # 10 % arrondi au cent inférieur
    assert rb.max_bet(100) == 10.0 and rb.max_bet(0) == 0.0 and rb.max_bet(None) == 0.0
    assert rb.total(None, 50.8) is None and "inconnue" in rb.status(None, 50.8)
    assert "104.21" in rb.status(53.41, 50.8) and "10.42" in rb.status(53.41, 50.8)


def test_stake_balance_file_and_adjustments(tmp_path):
    f = tmp_path / "real_balances.json"
    assert rb.stake_balance(f) is None and rb.adjust_stake_balance(-5, "x", f) is None
    rb.set_stake_balance(50.8, f)
    assert rb.stake_balance(f) == 50.8
    assert rb.adjust_stake_balance(-10.42, "pari Stake placé", f) == 40.38
    assert rb.adjust_stake_balance(-500, "trop", f) == 0.0                 # jamais négatif
