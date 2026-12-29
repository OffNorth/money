import sys
import types

import poly_chain as pc
import sdk_probe as sp

FAKE_KEY = "0x" + "ef" * 32


def test_pusd_balance_parses_hex_and_handles_failures():
    assert pc.pusd_balance("0x1234123412341234123412341234123412341234", call=lambda to, data: hex(12_345_678)) == 12.345678
    seen = {}
    pc.pusd_balance("0xABCDEF", call=lambda to, data: seen.update(to=to, data=data) or "0x0")
    assert seen["to"] == pc.PUSD and seen["data"] == "0x70a08231" + "abcdef".rjust(64, "0")
    assert pc.pusd_balance("0x1", call=lambda to, data: "0x") is None
    def boom(to, data):
        raise OSError("réseau")
    assert pc.pusd_balance("0x1", call=boom) is None


def test_live_balance_prefers_the_blockchain_and_falls_back(monkeypatch):
    import live_sequence as ls
    trader = types.SimpleNamespace(env={"POLY_FUNDER": "0x1234"}, client=lambda: (_ for _ in ()).throw(RuntimeError("pas de SDK")))
    monkeypatch.setattr(pc, "pusd_balance", lambda a, **k: 53.38)
    assert ls.poly_balance_usd(trader) == 53.38
    monkeypatch.setattr(pc, "pusd_balance", lambda a, **k: None)              # blockchain illisible et SDK absent : None, pas d'exception
    assert ls.poly_balance_usd(trader) is None


def test_sdk_probe_without_sdk_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "polymarket", None)                     # simule un paquet absent
    lines = []
    assert sp.main(out=lines.append) == 1 and "pip install polymarket-client" in lines[0]


def test_sdk_probe_lists_methods_and_never_prints_the_key(monkeypatch):
    mod = types.ModuleType("polymarket")
    mod.__version__ = "0.20.1"

    class Client:
        wallet, wallet_type = "0x12340000", "DEPOSIT_WALLET"

        @staticmethod
        def create(private_key=None, wallet=None):
            return Client()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def place_limit_order(self, asset_id, side, price, size):
            pass

        def get_balance(self):
            pass

    mod.SecureClient = Client
    monkeypatch.setitem(sys.modules, "polymarket", mod)
    monkeypatch.setattr(sp, "load_env", lambda *a, **k: {"POLY_PRIVATE_KEY": FAKE_KEY, "POLY_FUNDER": "0x12340000"})
    lines = []
    assert sp.main(out=lines.append) == 0
    printed = "\n".join(lines)
    assert "DEPOSIT_WALLET" in printed and "place_limit_order(asset_id, side, price, size)" in printed
    assert "place_market_order : ABSENTE" in printed and "get_balance" in printed and FAKE_KEY not in printed


def test_sdk_probe_scrubs_the_key_from_error_messages(monkeypatch):
    mod = types.ModuleType("polymarket")

    class Client:
        @staticmethod
        def create(private_key=None, wallet=None):
            raise ValueError("clé invalide : " + private_key)

    mod.SecureClient = Client
    monkeypatch.setitem(sys.modules, "polymarket", mod)
    monkeypatch.setattr(sp, "load_env", lambda *a, **k: {"POLY_PRIVATE_KEY": FAKE_KEY, "POLY_FUNDER": "0x12340000"})
    lines = []
    assert sp.main(out=lines.append) == 1
    assert FAKE_KEY not in "\n".join(lines) and "<clé>" in "\n".join(lines)
