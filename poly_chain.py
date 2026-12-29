"""Solde Polymarket lu DIRECTEMENT sur la blockchain (Polygon), sans SDK ni clé : appel public en lecture seule.
Les comptes récents (portefeuille de dépôt, signature de type 3) détiennent leur argent en pUSD ; le solde de l'adresse « API »
(POLY_FUNDER) est lisible par n'importe qui. Fonctionne avec n'importe quelle version de Python."""
from __future__ import annotations
import json
import urllib.request

RPC = "https://polygon-bor-rpc.publicnode.com"
PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"          # collatéral pUSD de Polymarket (6 décimales)


def _rpc_call(to: str, data: str, rpc: str = RPC):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]}).encode()
    req = urllib.request.Request(rpc, data=body, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r).get("result")


def pusd_balance(address: str, call=_rpc_call) -> float | None:
    """Solde pUSD de l'adresse, en $ (None si la lecture échoue)."""
    try:
        res = call(PUSD, "0x70a08231" + address.lower().replace("0x", "").rjust(64, "0"))
        if not res or res == "0x":
            return None
        return int(res, 16) / 1e6
    except Exception:
        return None
