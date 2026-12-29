"""SONDE en lecture seule du nouveau SDK officiel de Polymarket (paquet « polymarket-client »).
Elle n'envoie AUCUN ordre : elle affiche la version, les méthodes disponibles et leurs paramètres, le type de portefeuille détecté.
Sert à écrire le code d'ordres d'après l'API réelle plutôt que d'après des suppositions.

    py -3.12 -m pip install polymarket-client
    py -3.12 sdk_probe.py

Lit POLY_PRIVATE_KEY et POLY_FUNDER dans .env ; n'affiche jamais la clé (les messages d'erreur sont nettoyés).
"""
from __future__ import annotations
import inspect
import sys

from poly_account import load_env, normalize_key

METHODS = ("place_limit_order", "place_market_order", "create_limit_order", "create_market_order", "post_order",
           "estimate_market_price", "get_order", "cancel_order", "list_open_orders", "list_account_trades",
           "list_positions", "get_market", "setup_trading_approvals")


def scrub(text: str, secret: str) -> str:
    return str(text).replace(secret, "<clé>").replace(normalize_key(secret), "<clé>") if secret else str(text)


def main(out=print) -> int:
    try:
        import polymarket
    except ImportError:
        out("SDK absent : exécute  py -3.12 -m pip install polymarket-client")
        return 1
    out(f"polymarket-client version : {getattr(polymarket, '__version__', 'inconnue')}")
    out("Exports : " + ", ".join(n for n in dir(polymarket) if not n.startswith('_')))
    env = load_env()
    key, wallet = env.get("POLY_PRIVATE_KEY", ""), env.get("POLY_FUNDER", "")
    if not key or not wallet:
        out("Renseigne POLY_PRIVATE_KEY et POLY_FUNDER dans .env.")
        return 1
    try:
        from polymarket import SecureClient
        out(f"SecureClient.create{inspect.signature(SecureClient.create)}")
        with SecureClient.create(private_key=normalize_key(key), wallet=wallet) as client:
            out(f"wallet détectée : {client.wallet} | type : {client.wallet_type}")
            for m in METHODS:
                f = getattr(client, m, None)
                out(f"  {m}{inspect.signature(f) if f else ' : ABSENTE'}")
            extra = [n for n in dir(client) if not n.startswith('_') and any(w in n.lower() for w in ("balance", "collateral", "allowance"))]
            out("Méthodes de solde/autorisations : " + (", ".join(extra) if extra else "aucune"))
    except Exception as e:
        out(f"Erreur ({type(e).__name__}) : {scrub(str(e)[:400], key)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
