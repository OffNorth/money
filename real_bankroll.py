"""Bankroll RÉELLE (Polymarket + Stake) pour la règle « 10 % de la bankroll actuelle par pari ».

 - Solde Polymarket : lu en direct par l'API (poly_account).
 - Solde Stake : lu dans data/real_balances.json (Stake ne se lit pas sans ton navigateur) ; tu le mets à jour avec
       py -3.12 real_bankroll.py --stake 50
   et le bot le diminue / l'augmente quand il t'envoie un pari à placer ou qu'un pari se règle (à confirmer par toi).
 - Plafond d'un pari = 10 % de (Polymarket + Stake), arrondi au cent inférieur, recalculé à CHAQUE pari.
"""
from __future__ import annotations
import datetime as dt
import json
import math
import pathlib
import sys

DATA = pathlib.Path(__file__).parent / "data"
FILE = DATA / "real_balances.json"
PCT = 0.10


def _read(path: pathlib.Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def stake_balance(path: pathlib.Path = FILE):
    """Solde Stake en $ (None s'il n'a jamais été renseigné)."""
    v = _read(path).get("stake_usd")
    return float(v) if v is not None else None


def set_stake_balance(usd: float, path: pathlib.Path = FILE, why: str = "mise à jour manuelle") -> None:
    path.parent.mkdir(exist_ok=True)
    d = _read(path)
    hist = d.get("history", [])
    hist.append({"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "stake_usd": round(usd, 2), "why": why})
    path.write_text(json.dumps({"stake_usd": round(usd, 2), "history": hist[-200:]}, indent=1, ensure_ascii=False), encoding="utf-8")


def adjust_stake_balance(delta_usd: float, why: str, path: pathlib.Path = FILE):
    """Ajoute delta (négatif = pari Stake placé) au solde Stake enregistré. Renvoie le nouveau solde (None si inconnu)."""
    cur = stake_balance(path)
    if cur is None:
        return None
    set_stake_balance(max(0.0, cur + delta_usd), path, why)
    return stake_balance(path)


def total(poly_usd: float | None, stake_usd: float | None) -> float | None:
    if poly_usd is None or stake_usd is None:
        return None
    return round(poly_usd + stake_usd, 2)


def max_bet(bankroll: float | None, pct: float = PCT) -> float:
    """Mise totale maximale d'un pari (les deux jambes) : pct de la bankroll actuelle, arrondi au cent inférieur."""
    if not bankroll or bankroll <= 0:
        return 0.0
    return math.floor(bankroll * pct * 100) / 100


def status(poly_usd: float | None, stake_usd: float | None, pct: float = PCT) -> str:
    b = total(poly_usd, stake_usd)
    if b is None:
        return "bankroll réelle inconnue (renseigne le solde Stake : py -3.12 real_bankroll.py --stake <montant>)"
    return (f"bankroll réelle {b:,.2f} $ (Polymarket {poly_usd:,.2f} + Stake {stake_usd:,.2f}) → mise max par pari "
            f"{max_bet(b, pct):,.2f} $ ({pct * 100:.0f} %)")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--stake":
        set_stake_balance(float(sys.argv[2].replace(",", ".")))
        print(f"Solde Stake enregistré : {stake_balance():.2f} $")
    else:
        print("Solde Stake enregistré :", stake_balance(), "$ — usage : py -3.12 real_bankroll.py --stake 50")
