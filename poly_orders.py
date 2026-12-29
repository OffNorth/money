"""Ordres Polymarket : construction + signature « à blanc » par défaut ; envoi réel seulement en mode live, protégé.

Garde-fous (mode live) : plafond en $ par ordre, fichier STOP (s'il existe, plus aucun envoi), minimum de l'interface
(5 parts et 1 $), un seul ordre « tout ou rien » (FOK) à la fois côté achat, vente « au mieux » (FAK) pour défaire une jambe.
Rien ici ne tourne tout seul : c'est le scanner (avec --live-poly) ou toi (ligne de commande) qui appelle ces fonctions.

Ligne de commande (Python 3.12, avec la bibliothèque py-clob-client) :
    py -3.12 poly_orders.py sign                              # signe un ordre minimal sur le dernier surebet logué, SANS l'envoyer
    py -3.12 poly_orders.py buy  <token_id> <prix> <parts> --live    # envoi réel (te demande de taper OUI)
    py -3.12 poly_orders.py sell <token_id> <prix_min> <parts> --live
"""
from __future__ import annotations
import glob
import json
import math
import pathlib
import sys
import time

from poly_account import CHAIN_ID, HOST, load_env, normalize_key

ROOT = pathlib.Path(__file__).parent
STOP_FILE = ROOT / "STOP"
MIN_SHARES = 5.0          # minimum de l'API Polymarket
MIN_USD = 1.0             # minimum de l'interface pour un ordre « marchable »
DONE = {"MATCHED", "CANCELED", "CANCELLED", "EXPIRED", "UNMATCHED", "FAILED"}


class PolyTrader:
    def __init__(self, env: dict | None = None, live: bool = False, max_order_usd: float = 5.0, client=None):
        self.env = load_env() if env is None else env
        self.live = live
        self.max_order_usd = max_order_usd
        self._client = client

    # -- client
    def client(self):
        if self._client is None:
            from py_clob_client.client import ClobClient
            key = normalize_key(self.env["POLY_PRIVATE_KEY"])
            st = int(self.env.get("POLY_SIGNATURE_TYPE", "1") or 1)
            c = ClobClient(HOST, key=key, chain_id=CHAIN_ID, signature_type=st, funder=self.env["POLY_FUNDER"])
            c.set_api_creds(c.create_or_derive_api_creds())
            self._client = c
        return self._client

    # -- contrôles avant tout envoi
    def check_order(self, price: float, shares: float) -> tuple[bool, str]:
        if not (0 < price < 1):
            return False, f"prix invalide ({price})"
        if shares < MIN_SHARES:
            return False, f"moins de {MIN_SHARES:g} parts ({shares:.2f}) : minimum de Polymarket"
        usd = shares * price
        if usd < MIN_USD:
            return False, f"jambe Polymarket < {MIN_USD:g} $ ({usd:.2f} $)"
        if self.live:
            if STOP_FILE.exists():
                return False, "fichier STOP présent : aucun ordre envoyé"
            if usd > self.max_order_usd + 1e-9:
                return False, f"ordre de {usd:.2f} $ > plafond {self.max_order_usd:.2f} $"
        return True, ""

    # -- construction / signature (aucun envoi)
    def build_order(self, token_id: str, price: float, shares: float, side: str):
        from py_clob_client.clob_types import OrderArgs
        from py_clob_client.order_builder.constants import BUY, SELL
        args = OrderArgs(price=float(f"{price:.4f}"), size=round(shares, 2), side=BUY if side == "BUY" else SELL, token_id=token_id)
        return self.client().create_order(args)

    def _post(self, token_id: str, price: float, shares: float, side: str, order_type_name: str) -> dict:
        ok, reason = self.check_order(price, shares)
        if not ok:
            return {"ok": False, "sent": False, "reason": reason}
        signed = self.build_order(token_id, price, shares, side)
        base = {"side": side, "price": price, "shares": round(shares, 2), "usd": round(shares * price, 2), "type": order_type_name}
        if not self.live:
            return {**base, "ok": True, "sent": False, "dry_run": True, "signed": signed is not None}
        from py_clob_client.clob_types import OrderType
        return self._send(lambda: self.client().post_order(signed, getattr(OrderType, order_type_name)), base)

    def _send(self, post, base: dict) -> dict:
        """Envoie l'ordre (post) et lit la réponse. Une exception PENDANT l'envoi ne prouve pas que l'ordre est refusé : la requête a pu
        arriver. Seul un refus explicite (HTTP 4xx, limite de débit) est définitif ; tout le reste (coupure, 5xx…) est `uncertain`."""
        try:
            resp = post()
        except Exception as e:
            code = getattr(e, "status", None) or getattr(e, "status_code", None)
            refused = type(e).__name__ == "RateLimitError" or (isinstance(code, int) and 400 <= code < 500 and code != 408)
            return {**base, "sent": True, "order_id": None, "status": "REJECTED" if refused else "UNKNOWN", "filled": False, "ok": False,
                    "uncertain": not refused, "error": type(e).__name__ + (f" (HTTP {code})" if code else "")}
        return self._interpret(resp, base)

    def _interpret(self, resp, base: dict) -> dict:
        resp = resp if isinstance(resp, dict) else {}
        status = str(resp.get("status", "")).upper()
        order_id = resp.get("orderID") or resp.get("orderId")
        out = {**base, "sent": True, "order_id": order_id, "status": status, "error": resp.get("errorMsg") or None}
        if order_id and status not in DONE:                       # « delayed » : délai de 3 s des marchés sportifs, on attend le résultat
            out["status"] = self.wait_fill(order_id)
        out["filled"] = out["status"] == "MATCHED"
        out["ok"] = bool(resp.get("success", False)) and out["filled"]
        # ni rempli ni refusé : l'ordre peut encore passer -> surtout ne pas conclure « rien joué »
        out["uncertain"] = out["status"] not in DONE and not (resp.get("success") is False or resp.get("errorMsg"))
        return out

    def recheck(self, res: dict, timeout: float = 30.0) -> dict:
        """Relit plus longtemps le sort d'un ordre `uncertain`. Sans numéro d'ordre, rien à relire : il reste incertain."""
        if not res.get("order_id"):
            return res
        status = self.wait_fill(res["order_id"], timeout)
        out = {**res, "status": status, "filled": status == "MATCHED", "uncertain": status not in DONE}
        got = self._matched_shares(res["order_id"]) if out["filled"] else None
        if got:
            out["shares"] = round(got, 2)
        out["ok"] = out["filled"]
        return out

    def _matched_shares(self, order_id):
        """Parts réellement obtenues (None si inconnu : on garde la quantité demandée)."""
        return None

    def wait_fill(self, order_id: str, timeout: float = 8.0, every: float = 0.5) -> str:
        end = time.time() + timeout
        status = "UNKNOWN"
        while time.time() < end:
            try:
                o = self.client().get_order(order_id)
                status = str((o or {}).get("status", "UNKNOWN")).upper()
            except Exception:
                status = "UNKNOWN"
            if status in DONE:
                return status
            time.sleep(every)
        return status

    # -- API utilisée par le scanner
    def buy_fok(self, token_id: str, price: float, shares: float) -> dict:
        """Achat « tout ou rien » au prix limite : entièrement rempli ou rien."""
        return self._post(token_id, price, shares, "BUY", "FOK")

    def sell_fak(self, token_id: str, floor_price: float, shares: float) -> dict:
        """Vente « au mieux » (remplie autant que possible au prix plancher) : pour défaire une jambe."""
        return self._post(token_id, floor_price, shares, "SELL", "FAK")


def _latest_poly_leg():
    rows = []
    for f in sorted(glob.glob(str(ROOT / "data" / "arbs_*.jsonl"))):
        rows += [json.loads(l) for l in open(f, encoding="utf-8")]
    for a in reversed(rows):
        for l in a["legs"]:
            if l["platform"] == "polymarket" and l["ref"].get("token_id"):
                return a, l
    return None, None


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("sign", "buy", "sell"):
        print(__doc__)
        return 1
    live = "--live" in argv
    t = PolyTrader(live=live)
    if argv[1] == "sign":
        a, leg = _latest_poly_leg()
        if not leg:
            print("Aucun surebet logué dans data/arbs_*.jsonl : lance d'abord le scanner.")
            return 1
        price = leg["ref"]["ask"]
        shares = max(MIN_SHARES, math.ceil(1.05 / price * 100) / 100)
        r = t.buy_fok(leg["ref"]["token_id"], price, shares)
        print(f"Match : {a['title']} | jambe {leg['label']} | prix {price} | {shares} parts")
        print("Résultat (RIEN n'est envoyé en mode à blanc) :", {k: v for k, v in r.items()})
        return 0
    token, price, shares = argv[2], float(argv[3]), float(argv[4])
    usd = price * shares
    if live:
        print(f"ORDRE RÉEL {argv[1].upper()} : {shares} parts à {price} (≈ {usd:.2f} $) sur le jeton …{token[-8:]}")
        if input("Tape OUI pour envoyer : ").strip() != "OUI":
            print("Annulé.")
            return 0
    r = t.buy_fok(token, price, shares) if argv[1] == "buy" else t.sell_fak(token, price, shares)
    print({k: v for k, v in r.items()})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
