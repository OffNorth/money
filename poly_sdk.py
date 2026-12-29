"""Ordres Polymarket avec le SDK OFFICIEL « polymarket-client » (comptes à portefeuille de dépôt, signature de type 3, collatéral pUSD).

Même interface que poly_orders.PolyTrader (check_order / buy_fok / sell_fak), donc live_sequence.LiveSequence fonctionne sans changement.
À blanc par défaut : l'ordre est construit et SIGNÉ localement (create_market_order) mais jamais posté. Envoi réel seulement en mode live,
avec les mêmes garde-fous : plafond en $, fichier STOP, minimums de l'interface (5 parts, 1 $).

 - Achat « tout ou rien » : create_market_order(side="BUY", amount=<$>, max_price=<prix détecté>, order_type="FOK")
   -> dépense `amount` seulement si tout peut être rempli à max_price ou moins, sinon rien.
 - Vente « au mieux » : create_market_order(side="SELL", shares=<parts>, min_price=<prix plancher>, order_type="FAK").
Les parts réellement obtenues sont relues (get_order.size_matched) : la mise Stake de couverture se calcule dessus.

Ligne de commande (Python 3.12 + `pip install polymarket-client`) :
    py -3.12 poly_sdk.py sign             # signe un achat minimal sur le dernier surebet logué, SANS l'envoyer
    py -3.12 poly_sdk.py quote            # liste numérotée de jetons récents avec leur prix ACTUEL (lecture publique)
    py -3.12 poly_sdk.py buy 3            # achat minimal du jeton n° 3 de la liste, à blanc (rien n'est envoyé)
    py -3.12 poly_sdk.py buy 3 --live     # même achat en RÉEL (plafond 5 $, te demande de taper OUI)
    py -3.12 poly_sdk.py sell 3 --live    # revend la même quantité au mieux (FAK), en RÉEL, après confirmation OUI
"""
from __future__ import annotations
import math
import sys
import time

from poly_account import normalize_key
from poly_orders import DONE, MIN_SHARES, PolyTrader, ROOT as po_ROOT, _latest_poly_leg


def _num(x):
    try:
        return float(x)
    except Exception:
        return None


class SDKTrader(PolyTrader):
    def client(self):
        if self._client is None:
            from polymarket import SecureClient
            self._client = SecureClient.create(private_key=normalize_key(self.env["POLY_PRIVATE_KEY"]), wallet=self.env["POLY_FUNDER"])
        return self._client

    # -- construction + signature locale (aucun envoi)
    def build_order(self, token_id: str, price: float, shares: float, side: str):
        c = self.client()
        if side == "BUY":
            return c.create_market_order(token_id=token_id, side="BUY", amount=str(round(shares * price, 2)),
                                         max_price=str(price), order_type="FOK")
        return c.create_market_order(token_id=token_id, side="SELL", shares=str(round(shares, 2)),
                                     min_price=str(price), order_type="FAK")

    def _post(self, token_id: str, price: float, shares: float, side: str, order_type_name: str) -> dict:
        ok, reason = self.check_order(price, shares)
        if not ok:
            return {"ok": False, "sent": False, "reason": reason}
        signed = self.build_order(token_id, price, shares, side)
        base = {"side": side, "price": price, "shares": round(shares, 2), "usd": round(shares * price, 2), "type": order_type_name}
        if not self.live:
            return {**base, "ok": True, "sent": False, "dry_run": True, "signed": signed is not None,
                    "signed_type": type(signed).__name__}
        return self._send(lambda: self.client().post_order(signed), base)

    # -- lecture de la réponse (AcceptedOrder | RejectedOrder) et du résultat final
    def _interpret(self, resp, base: dict) -> dict:
        ok = getattr(resp, "ok", None)
        if ok is None:
            ok = type(resp).__name__.lower().startswith("accepted")
        order_id = getattr(resp, "order_id", None)
        status = str(getattr(resp, "status", "") or "").upper()
        out = {**base, "sent": True, "order_id": order_id, "status": status,
               "error": None if ok else (getattr(resp, "message", None) or getattr(resp, "code", None) or "refusé")}
        if ok and order_id and status not in DONE:                # « delayed » : délai des marchés sportifs, on attend le résultat
            out["status"] = self.wait_fill(order_id)
        out["filled"] = bool(ok) and out["status"] == "MATCHED"
        if out["filled"]:                                         # parts RÉELLEMENT obtenues (peuvent dépasser la demande si le prix est meilleur)
            got = self._matched_shares(order_id)
            if got:
                out["shares"] = round(got, 2)
        out["ok"] = out["filled"]
        out["uncertain"] = bool(ok) and out["status"] not in DONE  # accepté mais sort inconnu : peut encore être rempli
        return out

    def _matched_shares(self, order_id):
        try:
            return _num(getattr(self.client().get_order(order_id=order_id), "size_matched", None))
        except Exception:
            return None

    def wait_fill(self, order_id: str, timeout: float = 8.0, every: float = 0.5) -> str:
        end = time.time() + timeout
        status = "UNKNOWN"
        while time.time() < end:
            try:
                o = self.client().get_order(order_id=order_id)
                status = str(getattr(o, "status", "UNKNOWN") or "UNKNOWN").upper()
            except Exception:
                status = "UNKNOWN"
            if status in DONE:
                return status
            time.sleep(every)
        return status


def _candidates(n: int = 8) -> list[dict]:
    """Jetons Polymarket des derniers surebets logués (les plus récents d'abord), avec leur carnet ACTUEL (lecture publique)."""
    import glob
    import json

    import pm_prematch as pm
    rows = []
    for fp in sorted(glob.glob(str(po_ROOT / "data" / "arbs_*.jsonl"))):
        rows += [json.loads(line) for line in open(fp, encoding="utf-8")]
    seen, out = set(), []
    for a in reversed(rows):
        for leg in a["legs"]:
            tok = leg["ref"].get("token_id") if leg["platform"] == "polymarket" else None
            if tok and tok not in seen:
                seen.add(tok)
                try:
                    asks, bids = pm.fetch_book(tok)
                except Exception:
                    continue
                if asks:
                    out.append({"title": a["title"], "label": leg["label"], "token_id": tok, "ask": asks[0][0], "ask_size": asks[0][1],
                                "bid": bids[0][0] if bids else None})
        if len(out) >= n:
            break
    return out[:n]


def _min_shares(price: float) -> float:
    return max(MIN_SHARES, math.ceil(1.05 / price * 100) / 100)


def main(argv: list[str], factory=None, ask=input, out=print, candidates=None) -> int:
    factory = factory or SDKTrader
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd not in ("sign", "quote", "buy", "sell"):
        out(__doc__)
        return 1
    try:
        import polymarket  # noqa: F401
    except ImportError:
        out("SDK absent : exécute  py -3.12 -m pip install polymarket-client")
        return 1
    if cmd == "quote":
        cands = (candidates or _candidates)()
        for i, c in enumerate(cands, 1):
            out(f"{i}. {c['title'][:50]} | {c['label'][:25]} | achat possible à {c['ask']} ({c['ask_size']:.0f} parts) | "
                f"offre d'achat {c['bid']} | 5 parts ≈ {5 * c['ask']:.2f} $")
        out("→ pour un test minimal, choisis un jeton bon marché et liquide, puis :  py -3.12 poly_sdk.py buy <numéro>")
        return 0 if cands else 1
    if cmd == "sign":
        a, leg = _latest_poly_leg()
        if not leg:
            out("Aucun surebet logué dans data/arbs_*.jsonl : lance d'abord le scanner.")
            return 1
        token, label, title, price = leg["ref"]["token_id"], leg["label"], a["title"], leg["ref"]["ask"]
        live, side = False, "BUY"
    else:
        try:
            idx = int(argv[2])
        except (IndexError, ValueError):
            out(f"Usage : py -3.12 poly_sdk.py {cmd} <numéro de la liste « quote »> [--live]")
            return 1
        cands = (candidates or _candidates)()
        if not 1 <= idx <= len(cands):
            out("Numéro hors liste : relance  quote.")
            return 1
        c = cands[idx - 1]
        token, label, title = c["token_id"], c["label"], c["title"]
        side, live = cmd.upper(), "--live" in argv
        price = c["ask"] if side == "BUY" else c["bid"]
        if not price:
            out("Pas de prix disponible pour cet ordre (carnet vide de ce côté).")
            return 1
    shares = _min_shares(price)
    t = factory(live=live, max_order_usd=5.0)
    out(f"{'ORDRE RÉEL' if live else 'À blanc'} {side} : {title[:50]} | {label} | {shares} parts à {price} (≈ {shares * price:.2f} $)")
    if live and ask("Tape OUI pour envoyer : ").strip() != "OUI":
        out("Annulé.")
        return 0
    try:
        r = t.buy_fok(token, price, shares) if side == "BUY" else t.sell_fak(token, price, shares)
    except Exception as e:
        from poly_account import load_env
        from sdk_probe import scrub
        out(f"Échec ({type(e).__name__}) : {scrub(str(e)[:300], load_env().get('POLY_PRIVATE_KEY', ''))}")
        return 1
    out("Résultat :", r)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
