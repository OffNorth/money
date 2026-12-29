import sys
import types

import pytest

import poly_account as pa
import poly_chain

FAKE_KEY = "0x" + "ab" * 32           # clé FICTIVE de test : aucune valeur réelle dans ces tests
FAKE_ADDR = "0x1111111111111111111111111111111111111111"


def _fake_eth_account(monkeypatch, address=FAKE_ADDR):
    mod = types.ModuleType("eth_account")

    class Account:
        @staticmethod
        def from_key(k):
            assert k.startswith("0x")
            return types.SimpleNamespace(address=address)

    mod.Account = Account
    monkeypatch.setitem(sys.modules, "eth_account", mod)


def test_load_env_parses_comments_quotes_and_missing_file(tmp_path):
    f = tmp_path / ".env"
    f.write_text('# commentaire\nPOLY_PRIVATE_KEY="abc"\n\nPOLY_FUNDER=0x1234\nPOLY_SIGNATURE_TYPE = 1\nlignesansegal\n', encoding="utf-8")
    env = pa.load_env(f)
    assert env == {"POLY_PRIVATE_KEY": "abc", "POLY_FUNDER": "0x1234", "POLY_SIGNATURE_TYPE": "1"}
    assert pa.load_env(tmp_path / "absent.env") == {}


def test_mask_never_shows_the_key():
    assert FAKE_KEY not in pa.mask(FAKE_KEY) and "66 caractères" in pa.mask(FAKE_KEY)
    assert "ABSENTE" in pa.mask("")


def test_normalize_key_adds_prefix():
    assert pa.normalize_key("ab" * 32) == "0x" + "ab" * 32 and pa.normalize_key(FAKE_KEY) == FAKE_KEY and pa.normalize_key("") == ""


def test_check_without_key_gives_instructions_and_never_prints_secrets():
    lines = []
    res = pa.check({}, out=lines.append)
    assert res["key_present"] is False and any(".env" in l for l in lines)


def test_check_compares_signer_address_without_printing_the_key(monkeypatch):
    _fake_eth_account(monkeypatch)
    lines = []
    ok = pa.check({"POLY_PRIVATE_KEY": FAKE_KEY, "POLY_SIGNER": FAKE_ADDR.upper().replace("0X", "0x")}, out=lines.append)
    assert ok["signer_matches"] is True and ok["signer_address"] == FAKE_ADDR
    bad = pa.check({"POLY_PRIVATE_KEY": FAKE_KEY, "POLY_SIGNER": "0x" + "2" * 40}, out=lines.append)
    assert bad["signer_matches"] is False and any("mauvaise clé" in l for l in lines)
    printed = "\n".join(lines)
    assert FAKE_KEY not in printed and "ab" * 32 not in printed             # la clé n'apparaît jamais dans la sortie


def test_check_stops_cleanly_when_funder_missing(monkeypatch):
    _fake_eth_account(monkeypatch)
    lines = []
    res = pa.check({"POLY_PRIVATE_KEY": FAKE_KEY}, out=lines.append)
    assert "signer_address" in res and any("POLY_FUNDER manquant" in l for l in lines)



def _fake_clob(monkeypatch, balances_by_type):
    """Faux py_clob_client : renvoie le solde configuré pour chaque type de signature (aucun réseau)."""
    pkg = types.ModuleType("py_clob_client")
    client_mod = types.ModuleType("py_clob_client.client")
    types_mod = types.ModuleType("py_clob_client.clob_types")

    class ClobClient:
        def __init__(self, host, key=None, chain_id=None, signature_type=None, funder=None):
            self.st = signature_type
            assert key.startswith("0x")

        def create_or_derive_api_creds(self):
            return object()

        def set_api_creds(self, creds):
            pass

        def get_balance_allowance(self, params):
            if self.st not in balances_by_type:
                raise ValueError("type non géré")
            return {"balance": str(balances_by_type[self.st]), "allowances": {"0xabc": "115792089237316195423570985008687907853269984665640564039457584007913129639935"}}

    class AssetType:
        COLLATERAL = "COLLATERAL"

    class BalanceAllowanceParams:
        def __init__(self, asset_type=None, signature_type=None):
            pass

    client_mod.ClobClient = ClobClient
    types_mod.AssetType = AssetType
    types_mod.BalanceAllowanceParams = BalanceAllowanceParams
    monkeypatch.setitem(sys.modules, "py_clob_client", pkg)
    monkeypatch.setitem(sys.modules, "py_clob_client.client", client_mod)
    monkeypatch.setitem(sys.modules, "py_clob_client.clob_types", types_mod)


def test_balance_usd_converts_micro_dollars():
    assert pa.balance_usd({"balance": "53000000"}) == 53.0 and pa.balance_usd({"balance": "0"}) == 0.0
    assert pa.balance_usd({}) == 0.0 and pa.balance_usd(None) is None


def test_check_shows_balance_in_dollars_and_does_not_probe_when_positive(monkeypatch):
    _fake_eth_account(monkeypatch)
    _fake_clob(monkeypatch, {1: 53_000_000})
    lines = []
    res = pa.check({"POLY_PRIVATE_KEY": FAKE_KEY, "POLY_FUNDER": "0x12340000", "POLY_SIGNATURE_TYPE": "1"}, out=lines.append)
    printed = "\n".join(lines)
    assert res["balance_usd"] == 53.0 and "53.00 $" in printed and "Autorisations de trading actives : 1/1" in printed
    assert "essai des autres types" not in printed and FAKE_KEY not in printed


def test_check_probes_other_signature_types_when_balance_is_zero(monkeypatch):
    _fake_eth_account(monkeypatch)
    _fake_clob(monkeypatch, {0: 0, 1: 0, 2: 53_000_000})                      # le solde n'est visible qu'avec le type 2 ; le 3 n'existe pas
    lines = []
    res = pa.check({"POLY_PRIVATE_KEY": FAKE_KEY, "POLY_FUNDER": "0x12340000", "POLY_SIGNATURE_TYPE": "1"}, out=lines.append)
    printed = "\n".join(lines)
    assert res["probe"] == {2: 53.0} and "POLY_SIGNATURE_TYPE=2" in printed and "type 3 : non utilisable" in printed
    assert FAKE_KEY not in printed


def test_check_says_so_when_no_type_sees_any_balance(monkeypatch):
    _fake_eth_account(monkeypatch)
    _fake_clob(monkeypatch, {0: 0, 1: 0, 2: 0})
    lines = []
    res = pa.check({"POLY_PRIVATE_KEY": FAKE_KEY, "POLY_FUNDER": "0x12340000"}, out=lines.append)
    assert res["probe"] == {} and any("aucun solde visible" in l for l in lines)



@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Aucune requête réseau dans ces tests : le solde pUSD est simulé."""
    monkeypatch.setattr(poly_chain, "pusd_balance", lambda address, **k: 53.38)
